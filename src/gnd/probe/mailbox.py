import time
from pathlib import Path

from elftools.elf.elffile import ELFFile

ADDRESS = 0x24000000
MAGIC = 0x474E4431


def prove_mailbox_symbol(path: Path | None) -> None:
    if path is None:
        raise ValueError("deploy a mailbox-capable image with GND first")
    with path.open("rb") as stream:
        elf = ELFFile(stream)
        table = elf.get_section_by_name(".symtab")
        matches = table.get_symbol_by_name("g_hil_ctrl") if table is not None else None
        if not matches or not any(
            symbol["st_value"] == ADDRESS and symbol["st_size"] == 28
            and symbol["st_info"]["type"] == "STT_OBJECT"
            and isinstance(symbol["st_shndx"], int)
            and elf.get_section(symbol["st_shndx"]).name == ".hil_ctrl"
            for symbol in matches
        ):
            raise ValueError("deployed ELF lacks the expected g_hil_ctrl mailbox")


def swd_mailbox_write(probe, hz: int, *, timeout_s: float = 0.1) -> dict:
    """Publish one frequency request. The caller owns the exclusive probe lease."""
    if type(hz) is not int or not 1 <= hz <= 20:
        raise ValueError("mailbox frequency must be an integer in 1..20 Hz")
    if not 0 < timeout_s <= 1:
        raise ValueError("mailbox timeout must be in (0, 1] seconds")
    start = time.perf_counter()
    if probe.read32(ADDRESS) != MAGIC:
        raise RuntimeError("mailbox magic mismatch")
    old = probe.read32(ADDRESS + 4)
    if old != probe.read32(ADDRESS + 20):
        raise RuntimeError("mailbox has a pending request")
    sequence = (old + 1) & 0xFFFFFFFF or 1
    for offset, value in ((8, 1), (12, hz), (16, 0)):
        probe.write32(ADDRESS + offset, value)
    probe.flush()
    probe.write32(ADDRESS + 4, sequence)
    probe.flush()
    while time.perf_counter() - start < timeout_s:
        ack = probe.read32(ADDRESS + 20)
        if ack == sequence:
            status = probe.read32(ADDRESS + 24)
            return {"ok": status == 0, "hz": hz, "seq": sequence,
                    "ack_seq": ack, "status": status,
                    "elapsed_ms": round((time.perf_counter() - start) * 1000, 3)}
        time.sleep(0.0005)
    raise TimeoutError(f"no mailbox acknowledgement for sequence {sequence}")
