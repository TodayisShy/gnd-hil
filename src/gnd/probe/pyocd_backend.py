from pathlib import Path

from elftools.elf.elffile import ELFFile

from gnd.board.fact_gate import load_facts
from gnd.config import Config
from gnd.timing import Recorder


class PyOcdBackend:
    def __init__(self, config: Config, recorder: Recorder):
        self.config = config
        self.recorder = recorder
        self.session = None
        self.open_count = 0
        self._ap = None
        facts = load_facts(config)
        self.mass_allowed = bool(facts.safety and facts.safety.mass_erase_allowed)
        wiring = (facts.nrst_wired, config.nrst_wired)
        self.nrst = True in wiring and False not in wiring
        self.h7 = any((name or "").lower().startswith("stm32h7")
                      for name in (facts.mcu, config.probe.target))

    @property
    def target(self):
        if self.session is None:
            raise RuntimeError("probe is disconnected")
        if self._ap is not None:
            # Only operations needing a core (flash, halt, registers) upgrade the lease.
            self.close()
            self.open(core=True)
        return self.session.board.target

    @property
    def memory(self):
        return self._ap if self._ap is not None else self.target

    def open(self, connect_mode="attach", *, core=False):
        if self.session is not None:
            return
        from pyocd.core.helpers import ConnectHelper

        cfg = self.config.probe
        if not cfg.uid or sum(probe.unique_id.casefold() == cfg.uid.casefold() for probe in
                              ConnectHelper.get_all_connected_probes(blocking=False)) != 1:
            raise RuntimeError("configured probe UID did not match a unique connected probe")
        if not self.nrst:
            connect_mode = "attach"
        options = {"connect_mode": connect_mode, "auto_unlock": False,
                   "reset_type": cfg.reset_type if self.nrst else "sysresetreq",
                   "resume_on_disconnect": False}
        if cfg.pack_path:
            options["pack"] = str(cfg.pack_path)
        session = ConnectHelper.session_with_chosen_probe(
            unique_id=cfg.uid, target_override=cfg.target, frequency=cfg.frequency_hz,
            options=options, blocking=False, return_first=True, auto_open=False,
        )
        if session is None:
            raise RuntimeError("configured probe is unavailable")
        if session.probe.unique_id.casefold() != cfg.uid.casefold():
            raise RuntimeError("pyOCD selected an unexpected debug probe")
        try:
            if core or connect_mode != "attach":
                session.open()
            else:
                # Skip board.init(), DWT initialisation and CortexM.disconnect().
                from pyocd.coresight.ap import APv1Address, AccessPort
                from pyocd.probe.debug_probe import DebugProbe

                session.open(init_board=False)
                dp = session.board.target.dp
                dp.connect(DebugProbe.Protocol.SWD)
                address = APv1Address(0)
                self._ap = session.probe.get_memory_interface_for_ap(address)
                if self._ap is None:
                    self._ap = AccessPort.create(dp, address)
        except Exception:
            session.close()
            raise
        self.session = session
        self.open_count += 1

    def close(self):
        if self.session is not None:
            self._ap = None
            session, self.session = self.session, None
            session.close()

    def read32(self, address: int) -> int:
        return int(self.memory.read32(address))

    def write32(self, address: int, value: int) -> None:
        self.memory.write32(address, value)

    def flush(self) -> None:
        self.session.probe.flush()

    def read_core_register(self, register: str) -> int:
        return int(self.target.read_core_register(register))

    def read_memory_block8(self, address: int, length: int):
        return self.memory.read_memory_block8(address, length)

    def is_halted(self) -> bool:
        from pyocd.core.target import Target

        return self.target.get_state() == Target.State.HALTED

    def halt(self):
        self.target.halt()

    def resume(self):
        self.target.resume()

    def sysresetreq(self):
        if self._ap is not None:
            aircr = 0xE000ED0C
            priority_group = self._ap.read32(aircr) & 0x700
            self._ap.write32(aircr, 0x05FA0004 | priority_group)
            self.flush()
        else:
            from pyocd.core.target import Target
            self.target.reset(Target.ResetType.SYSRESETREQ)

    def connect_under_reset(self):
        if not self.nrst:
            self.sysresetreq()
            return
        self.close()
        self.open("under-reset")
        if self.is_halted():
            self.resume()

    def reset(self, mode="auto"):
        if mode == "auto":
            mode = "nrst" if self.nrst else "sysresetreq"
        if mode == "sysresetreq":
            self.sysresetreq()
        elif mode == "nrst" and self.nrst:
            self.session.probe.reset()
        else:
            raise ValueError("invalid reset mode or nRST is not wired")
        return mode

    def _reset_halted(self):
        from pyocd.core.target import Target

        hardware = self.nrst and self.config.probe.reset_type == "hw"
        self.target.reset_and_halt(Target.ResetType.HARDWARE if hardware else Target.ResetType.SYSRESETREQ)
        if not self.is_halted():
            raise RuntimeError("flash refused: target is not HALTED")

    def _prepare_flash(self):
        self._reset_halted()
        if self.h7:
            # Bank 1 W1C flags, then mask SysTick before the vector sector disappears.
            self.target.write32(0x52002014, 0x0FEF0000)
            self.target.write_core_register("primask", 1)
            self.target.flush()

    def _erase(self, sector_erase):
        return self.config.probe.chip_erase if self.mass_allowed and not sector_erase else "sector"

    def flash(self, elf: Path, *, verify=True, sector_erase=False) -> str:
        from pyocd.flash.file_programmer import FileProgrammer

        self._prepare_flash()
        try:
            FileProgrammer(self.session, chip_erase=self._erase(sector_erase)).program(str(elf))
        except Exception as exc:
            if not any(word in str(exc).lower() for word in ("erase", "flash", "timeout")):
                raise
            self._commander_load(elf, sector_erase=sector_erase)
            method = "guarded_retry"
        else:
            method = "file_programmer"
        if verify:
            self._reset_halted()
            self._verify_flash(elf)
        else:
            self.reset("nrst" if self.nrst and self.config.probe.reset_type == "hw" else "sysresetreq")
        self.target.resume()
        return method

    def _commander_load(self, elf: Path, *, sector_erase=False):
        """Retry in-process so a new CLI connection cannot undo PRIMASK or change erase mode."""
        from pyocd.flash.file_programmer import FileProgrammer

        self._prepare_flash()
        FileProgrammer(self.session, chip_erase=self._erase(sector_erase)).program(str(elf))

    def _verify_flash(self, elf: Path):
        with elf.open("rb") as stream:
            for segment in ELFFile(stream).iter_segments(type="PT_LOAD"):
                expected = segment.data()
                if expected:
                    address = segment["p_paddr"]
                    actual = bytes(self.memory.read_memory_block8(address, len(expected)))
                    if actual != expected:
                        raise RuntimeError(f"SWD read-back differs from ELF at 0x{address:08x}")
