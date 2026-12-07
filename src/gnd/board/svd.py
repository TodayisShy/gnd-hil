from gnd.board.facts import BoardFacts


CFSR_FIELDS = (
    ("IACCVIOL", 0, 1), ("DACCVIOL", 1, 1), ("MUNSTKERR", 3, 1),
    ("MSTKERR", 4, 1), ("MLSPERR", 5, 1), ("MMARVALID", 7, 1),
    ("IBUSERR", 8, 1), ("PRECISERR", 9, 1), ("IMPRECISERR", 10, 1),
    ("UNSTKERR", 11, 1), ("STKERR", 12, 1), ("LSPERR", 13, 1),
    ("BFARVALID", 15, 1), ("UNDEFINSTR", 16, 1), ("INVSTATE", 17, 1),
    ("INVPC", 18, 1), ("NOCP", 19, 1), ("UNALIGNED", 24, 1), ("DIVBYZERO", 25, 1),
)
HFSR_FIELDS = (("VECTTBL", 1, 1), ("FORCED", 30, 1), ("DEBUGEVT", 31, 1))

# STM32H743 and Cortex-M7 fields used by the board's read-only diagnostics.
_REGISTER_FIELDS = {
    "RCC_AHB4ENR": (0x580244E0, (
        *((f"GPIO{letter}EN", n, 1) for n, letter in enumerate("ABCDEFGHIJK")),
        ("CRCEN", 19, 1), ("BDMAEN", 21, 1), ("ADC3EN", 24, 1),
        ("HSEMEN", 25, 1), ("BKPRAMEN", 28, 1),
    )),
    "GPIOC_MODER": (0x58020800, tuple((f"MODE{n}", 2 * n, 2) for n in range(16))),
    "GPIOC_IDR": (0x58020810, tuple((f"ID{n}", n, 1) for n in range(16))),
    "TIM6_CR1": (0x40001000, (
        ("CEN", 0, 1), ("UDIS", 1, 1), ("URS", 2, 1), ("OPM", 3, 1), ("ARPE", 7, 1),
    )),
    "TIM6_PSC": (0x40001028, (("PSC", 0, 16),)),
    "TIM6_ARR": (0x4000102C, (("ARR", 0, 16),)),
    "SCB_CCR": (0xE000ED14, (
        ("NONBASETHRDENA", 0, 1), ("USERSETMPEND", 1, 1), ("UNALIGN_TRP", 3, 1),
        ("DIV_0_TRP", 4, 1), ("BFHFNMIGN", 8, 1), ("STKALIGN", 9, 1),
        ("DC", 16, 1), ("IC", 17, 1), ("BP", 18, 1),
    )),
    "SCB_CFSR": (0xE000ED28, CFSR_FIELDS),
    "SCB_HFSR": (0xE000ED2C, HFSR_FIELDS),
    "SCB_MMFAR": (0xE000ED34, (("ADDRESS", 0, 32),)),
    "SCB_BFAR": (0xE000ED38, (("ADDRESS", 0, 32),)),
}


def lookup(board: BoardFacts, register: str | int) -> tuple[str, int]:
    """Resolve an exact board register without guessing addresses."""
    if isinstance(register, str):
        return register, board.registers[register]
    for name, address in board.registers.items():
        if address == register:
            return name, address
    raise KeyError(register)


def decode_register(board: BoardFacts, register: str | int, value: int) -> dict:
    """Decode a captured value for an exact register in the board allowlist."""
    name, address = lookup(board, register)
    if not 0 <= value <= 0xFFFFFFFF:
        raise ValueError("register value must be an unsigned 32-bit integer")
    definition = _REGISTER_FIELDS.get(name)
    fields = {}
    if definition is not None and definition[0] == address:
        fields = {field: (value >> bit) & ((1 << width) - 1)
                  for field, bit, width in definition[1]}
    return {"name": name, "address": address, "value": value, "fields": fields}
