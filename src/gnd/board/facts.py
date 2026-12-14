from pathlib import Path
from typing import Literal

import yaml
from pydantic import Field, model_validator

from gnd.config import Config, Model


class MemoryRange(Model):
    base: int = Field(ge=0, strict=True)
    size: int = Field(gt=0, strict=True)


class Profile(Model):
    pin: str
    bit: int = Field(ge=0, le=15)
    input_register: str
    irq: int = Field(ge=0)
    uart: str
    uart_tx: str
    uart_rx: str
    frequencies: tuple[int, ...] = Field(min_length=1)
    error_limit_pct: float = Field(gt=0, le=100)
    settle_s: float = Field(ge=0)
    min_sample_rate_hz: float = Field(gt=0)


class TimingFacts(Model):
    boot_timeout_s: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    uart_read_timeout_s: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    settle_s: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    min_sample_rate_hz: float | None = Field(default=None, gt=0, allow_inf_nan=False)


class SafetyFacts(Model):
    mass_erase_allowed: bool = Field(default=False, strict=True)
    option_bytes_write_allowed: bool = Field(default=False, strict=True)
    fuse_programming_allowed: bool = Field(default=False, strict=True)
    notes: tuple[str, ...] = ()


class BoardFactRecord(Model):
    schema_version: Literal[2] = 2
    nrst_wired: bool | None = Field(default=None, strict=True)
    mcu: str | None = Field(default=None, min_length=1)
    clock_hz: int | None = Field(default=None, gt=0, strict=True)
    target: str | None = Field(default=None, min_length=1)
    architecture: str | None = Field(default=None, min_length=1)
    probe_interface: Literal["swd", "jtag"] | None = None
    protected_pins: tuple[str, ...] | None = None
    forbidden_writes: tuple[str, ...] | None = None
    memory: dict[str, MemoryRange] = Field(default_factory=dict)
    registers: dict[str, int] = Field(default_factory=dict)
    profiles: dict[str, Profile] = Field(default_factory=dict)
    serial_console: str | None = Field(default=None, min_length=1)
    deploy: str | None = Field(default=None, min_length=1)
    timing: TimingFacts | None = None
    tools: dict[str, str] = Field(default_factory=dict)
    safety: SafetyFacts | None = None

    @model_validator(mode="after")
    def validate_profiles(self):
        for name, address in self.registers.items():
            if not 0 <= address <= 0xFFFFFFFC or address % 4:
                raise ValueError(f"invalid 32-bit register address: {name}")
        if len(set(self.registers.values())) != len(self.registers):
            raise ValueError("duplicate register addresses")
        for profile in self.profiles.values():
            if self.registers and profile.input_register not in self.registers:
                raise ValueError("profile input register missing")
            if {profile.pin, profile.uart_tx, profile.uart_rx} & set(self.protected_pins or ()):
                raise ValueError("profile overlaps protected pins")
            if tuple(sorted(set(profile.frequencies))) != profile.frequencies or any(
                not 1 <= hz <= 20 for hz in profile.frequencies
            ):
                raise ValueError("invalid PC13 frequency list")
        return self


class BoardFacts(BoardFactRecord):
    mcu: str = Field(min_length=1)
    clock_hz: int = Field(gt=0, strict=True)
    protected_pins: tuple[str, ...]
    forbidden_writes: tuple[str, ...]
    memory: dict[str, MemoryRange]
    registers: dict[str, int]
    profiles: dict[str, Profile]

    @model_validator(mode="after")
    def require_profile_registers(self):
        if self.profiles and not self.registers:
            raise ValueError("profile input register missing")
        return self


def load_board(config: Config) -> tuple[BoardFacts, Profile | None]:
    path = Path(config.root, "boards", config.board, "board_facts.yaml")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if config.clock_hz is not None and isinstance(data, dict):
        data["clock_hz"] = config.clock_hz
    facts = BoardFacts.model_validate(data)
    if config.recipe == "generic-elf-uart" and config.profile is None:
        return facts, None
    if config.profile not in facts.profiles:
        raise ValueError(f"unknown profile: {config.profile}")
    return facts, facts.profiles[config.profile]
