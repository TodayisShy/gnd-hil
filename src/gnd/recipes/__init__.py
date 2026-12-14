from dataclasses import dataclass
from types import MappingProxyType

from gnd.config import Config, RecipeId


@dataclass(frozen=True)
class Recipe:
    id: RecipeId
    transport: str
    required_facts: tuple[str, ...]


MCU_RECIPES = {"mcu-cortex-m", "generic-elf-uart"}

RECIPES = MappingProxyType({
    "generic-elf-uart": Recipe("generic-elf-uart", "swd+uart", ("mcu", "clock_hz", "safety")),
    "mcu-cortex-m": Recipe(
        "mcu-cortex-m", "swd+uart",
        ("mcu", "clock_hz", "memory.flash", "registers", "profiles", "protected_pins",
         "forbidden_writes", "timing", "tools", "safety"),
    ),
    "linux-soc-ssh": Recipe(
        "linux-soc-ssh", "ssh+uart",
        ("target", "architecture", "serial_console", "deploy", "timing", "tools", "safety"),
    ),
    "linux-soc-uart": Recipe(
        "linux-soc-uart", "uart",
        ("target", "architecture", "serial_console", "timing", "tools", "safety"),
    ),
    "jtag-generic": Recipe(
        "jtag-generic", "jtag",
        ("target", "probe_interface", "tools", "safety"),
    ),
})


def get_recipe(name: str) -> Recipe:
    try:
        return RECIPES[name]
    except KeyError:
        raise ValueError(f"unknown recipe: {name}") from None


def validate_recipe(config: Config, recipe: str | None = None, *, discovery: dict | None = None) -> dict:
    from gnd.board.fact_gate import fact_gate

    return fact_gate(config, recipe, discovery=discovery)
