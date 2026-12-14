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

    async def verify_gate(self, bench, cfg, device, spec, *, compact=False):
        from gnd.diagnostics.memory import read_memory_crc, region_for_span

        if spec.get("kind") != "memory-crc32":
            raise ValueError("a custom verification kind requires an installed policy")
        address, length, expected = (spec.get(k) for k in ("address", "length", "expected_crc32"))
        if (any(type(x) is not int for x in (address, length, expected))
                or not 1 <= length <= 65536 or not 0 <= expected <= 0xFFFFFFFF
                or region_for_span(device.board.memory, address, length) is None):
            raise ValueError("expected an in-range memory span and CRC32")
        async with device.lease.read(), device.bus:
            reading = await device._probe_call(lambda: read_memory_crc(
                device.probe, address, length, device.board.memory, expected_crc32=expected))
        return {"passed": reading["pass"], "reading": reading}

    async def measure(self, board, hz):
        raise ValueError("frequency measurement requires a configured policy")

    async def verify(self, board, path):
        raise ValueError("artifact acceptance requires a configured policy")


def policy_for(cfg) -> McuPolicy:
    if cfg.policy:
        matches = list(entry_points(group="gnd.policies", name=cfg.policy))
        if len(matches) != 1:
            raise ValueError("expected exactly one installed policy: " + cfg.policy)
        return matches[0].load()()
    return ExternalElfPolicy()
