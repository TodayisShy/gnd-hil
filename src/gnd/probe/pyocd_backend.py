import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from elftools.elf.elffile import ELFFile

from gnd.config import Config
from gnd.harbor.timing import Recorder


class PyOcdBackend:
    def __init__(self, config: Config, recorder: Recorder):
        self.config = config
        self.recorder = recorder
        self.session = None
        self.open_count = 0

    @property
    def target(self):
        if self.session is None:
            raise RuntimeError("probe is disconnected")
        return self.session.board.target

    def open(self, connect_mode="attach"):
        if self.session is not None:
            return
        from pyocd.core.helpers import ConnectHelper

        cfg = self.config.probe
        if not cfg.uid or sum(probe.unique_id.casefold() == cfg.uid.casefold() for probe in
                              ConnectHelper.get_all_connected_probes(blocking=False)) != 1:
            raise RuntimeError("configured ST-Link UID did not match a unique connected probe")
        options = {"connect_mode": connect_mode, "reset_type": cfg.reset_type, "auto_unlock": False}
        if cfg.pack_path:
            options["pack"] = str(cfg.pack_path)
        session = ConnectHelper.session_with_chosen_probe(
            unique_id=cfg.uid, target_override=cfg.target, frequency=cfg.frequency_hz,
            options=options, blocking=False, return_first=True, auto_open=False,
        )
        if session is None:
            raise RuntimeError("configured ST-Link is unavailable")
        if session.probe.unique_id.casefold() != cfg.uid.casefold():
            raise RuntimeError("pyOCD selected an unexpected debug probe")
        try:
            session.open()
        except Exception:
            session.close()
            raise
        self.session = session
        self.open_count += 1

    def close(self):
        if self.session is not None:
            session, self.session = self.session, None
            session.close()

    def read32(self, address: int) -> int:
        return int(self.target.read32(address))

    def write32(self, address: int, value: int) -> None:
        self.target.write32(address, value)

    def flush(self) -> None:
        self.target.flush()

    def read_core_register(self, register: str) -> int:
        return int(self.target.read_core_register(register))

    def read_memory_block8(self, address: int, length: int):
        return self.target.read_memory_block8(address, length)

    def is_halted(self) -> bool:
        from pyocd.core.target import Target

        return self.target.get_state() == Target.State.HALTED

    def halt(self):
        self.target.halt()

    def resume(self):
        self.target.resume()

    def sysresetreq(self):
        from pyocd.core.target import Target

        self.target.reset(Target.ResetType.SYSRESETREQ)

    def connect_under_reset(self):
        self.close()
        try:
            self.open("under-reset")
        except RuntimeError:
            if self.config.probe.cli_path is None:
                raise
            self._programmer_cli(reset=True)
            self.open()
        if self.is_halted():
            self.resume()

    def reset(self):
        self.target.reset()

    def flash(self, elf: Path) -> str:
        from pyocd.flash.file_programmer import FileProgrammer

        self.target.reset_and_halt()
        try:
            FileProgrammer(self.session).program(str(elf))
        except Exception as exc:
            if not any(word in str(exc).lower() for word in ("erase", "flash", "timeout")):
                raise
            self.close()
            try:
                try:
                    self._commander_load(elf)
                    method = "commander"
                except RuntimeError:
                    if self.config.probe.cli_path is None:
                        raise
                    self._programmer_cli(elf)
                    method = "stm32_programmer_cli"
            finally:
                self.open()
        else:
            method = "file_programmer"
        self._verify_flash(elf)
        self.reset()
        self.target.resume()
        return method

    def _programmer_cli(self, elf: Path | None = None, *, reset=False):
        cfg = self.config.probe
        argv = [str(cfg.cli_path), "-c", "port=SWD", "mode=UR", "reset=HWrst", f"sn={cfg.uid}"]
        if elf is not None:
            argv.extend(("-d", str(elf), "-v"))
        if reset:
            argv.append("-rst")
        self.recorder.run(argv, "flash", timeout=60)

    def _verify_flash(self, elf: Path):
        with elf.open("rb") as stream:
            for segment in ELFFile(stream).iter_segments(type="PT_LOAD"):
                expected = segment.data()
                if expected:
                    address = segment["p_paddr"]
                    actual = bytes(self.target.read_memory_block8(address, len(expected)))
                    if actual != expected:
                        raise RuntimeError(f"SWD read-back differs from ELF at 0x{address:08x}")

    def _commander_load(self, elf: Path):
        cfg = self.config.probe
        # A fixed basename avoids command-language quoting and path splitting.
        with TemporaryDirectory(prefix="gnd-flash-", dir=self.config.root / ".gnd") as directory:
            cwd = Path(directory)
            shutil.copyfile(elf, cwd / "app.elf")
            commands = cwd / "flash.txt"
            commands.write_text("load app.elf\n", encoding="ascii")
            argv = [str(self.config.runtime.python_executable), "-m", "pyocd", "commander",
                    "-t", cfg.target, "-u", cfg.uid, "-W", "-M", "halt",
                    "-f", str(cfg.frequency_hz), "-O", "auto_unlock=false",
                    "-O", f"reset_type={cfg.reset_type}", "-x", str(commands)]
            if cfg.pack_path:
                argv.extend(["--pack", str(cfg.pack_path)])
            self.recorder.run(argv, "flash", cwd=cwd, timeout=60)
