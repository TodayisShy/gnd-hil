"""Trusted policy factories are selected by the bench, never by IPC clients."""
import re
from importlib.metadata import entry_points
from pathlib import Path
from typing import Protocol

from elftools.elf.elffile import ELFFile


class McuPolicy(Protocol):
    require_readback: bool

    def protocol(self, cfg): ...
    def validate(self, cfg, elf: Path, route: str) -> None: ...
    def build(self, cfg, source, recorder, *, clean_dir=None) -> Path: ...
    async def deploy(self, bench, cfg, device, data) -> dict: ...
    async def measure(self, board, hz: int) -> dict: ...
    async def verify(self, board, path: Path) -> dict: ...
    async def verify_gate(self, bench, cfg, device, spec, *, compact=False) -> dict: ...


class TransparentUART:
    def __init__(self, cfg):
        self.boot = re.compile(cfg.boot_regex.encode()) if cfg.boot_regex else None

    @staticmethod
    def text(events):
        return bytes(byte for _, _, byte in events)

    @staticmethod
    def pulses(events):
        return []


class ExternalElfPolicy:
    require_readback = False
    protocol = TransparentUART

    def validate(self, cfg, elf, route):
        if elf.suffix.lower() != ".elf" or not elf.is_file():
            raise ValueError("expected an external .elf file")
        with elf.open("rb") as stream:
            image = ELFFile(stream)
            if image.header["e_machine"] != "EM_ARM" or image.elfclass != 32:
                raise ValueError("expected a 32-bit ARM ELF")
            if image.header["e_type"] != "ET_EXEC" or not any(
                segment["p_filesz"] for segment in image.iter_segments(type="PT_LOAD")
            ):
                raise ValueError("expected an executable ELF with loadable bytes")

    def build(self, cfg, source, recorder, *, clean_dir=None):
        path = Path(source).resolve(strict=True)
        self.validate(cfg, path, "flash")
        return path

    async def deploy(self, bench, cfg, device, data):
        from gnd.daemon.locks import finish_in_thread
        elf = await finish_in_thread(self.build, cfg, data["source_dir"], device.recorder)
        return {"elf": str(elf), **await device.flash(elf)}

    async def unsupported(self, *args, **kwargs):
        raise ValueError("this policy has no benchmark verifier")

    measure = verify = verify_gate = unsupported


def policy_for(cfg) -> McuPolicy:
    if cfg.policy:
        matches = list(entry_points(group="gnd.policies", name=cfg.policy))
        if len(matches) != 1:
            raise ValueError("expected exactly one installed policy: " + cfg.policy)
        return matches[0].load()()
    if cfg.recipe == "mcu-cortex-m":
        from gnd.recipes.bench import BenchPolicy
        return BenchPolicy()
    return ExternalElfPolicy()
