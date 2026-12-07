from gnd.board.facts import MemoryRange


def swd_reg_assert(value: int, mask: int, expected: int) -> bool:
    return (value & mask) == expected


def in_range(value: float | None, minimum: float, maximum: float) -> bool:
    return value is not None and minimum <= value <= maximum


def in_memory_domain(address: int, length: int, region: MemoryRange) -> bool:
    return length > 0 and region.base <= address and address + length <= region.base + region.size
