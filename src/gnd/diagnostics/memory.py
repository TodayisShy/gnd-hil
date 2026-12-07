import zlib
from collections.abc import Mapping

from gnd.board.facts import MemoryRange
from gnd.probe.base import ProbeBackend
from gnd.verify.assertions import in_memory_domain

MAX_CRC_LENGTH = 64 * 1024
CRC_CHUNK_SIZE = 1024
Memory = Mapping[str, MemoryRange]


def region_for_span(memory: Memory, address: int, length: int) -> str | None:
    if address < 0 or address + length > 1 << 32:
        return None
    return next((name for name, region in memory.items()
                 if in_memory_domain(address, length, region)), None)


def memory_kind(base: int) -> str | None:
    if 0x08000000 <= base < 0x08200000:
        return "flash"
    if 0x20000000 <= base < 0x20020000:
        return "dtcm"
    if 0x24000000 <= base < 0x24080000:
        return "axi_sram"
    if 0x30000000 <= base < 0x30048000:
        return "d2_sram"
    if 0x38000000 <= base < 0x38010000:
        return "d3_sram"
    return None


def read_memory_crc(
    probe: ProbeBackend, address: int, length: int, memory: Memory, *,
    expected_crc32: int | None = None,
) -> dict:
    """Read one board memory range through SWD and calculate the IEEE CRC-32."""
    if not 1 <= length <= MAX_CRC_LENGTH:
        raise ValueError(f"memory CRC length must be 1..{MAX_CRC_LENGTH} bytes")
    if expected_crc32 is not None and not 0 <= expected_crc32 <= 0xFFFFFFFF:
        raise ValueError("expected CRC must be an unsigned 32-bit integer")
    region = region_for_span(memory, address, length)
    if region is None:
        raise ValueError("memory CRC span must lie inside one board memory region")
    crc32 = 0
    for offset in range(0, length, CRC_CHUNK_SIZE):
        chunk_length = min(length - offset, CRC_CHUNK_SIZE)
        chunk = bytes(probe.read_memory_block8(address + offset, chunk_length))
        if len(chunk) != chunk_length:
            raise RuntimeError(f"short SWD read at 0x{address + offset:08x}")
        crc32 = zlib.crc32(chunk, crc32)
    return {
        "address": address, "length": length, "region": region, "crc32": crc32,
        "expected_crc32": expected_crc32,
        "pass": None if expected_crc32 is None else crc32 == expected_crc32,
    }
