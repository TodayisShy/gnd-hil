import json
import os
import re
from pathlib import Path, PurePosixPath
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationError, field_validator, model_validator

ROOT = Path(__file__).resolve().parents[2]
BOARD_ID = r"[a-z0-9][a-z0-9-]*"
RecipeId = Literal["generic-elf-uart", "mcu-cortex-m", "linux-soc-ssh", "linux-soc-uart", "jtag-generic"]


EXPECTED_SCHEMA_SNIPPET = """schema_version: 1
board: linux-board-01
runtime:
  python_executable: <PATH_TO_PYTHON>
  http_port: 18765
  mirror_port: 7777
  event_port: 18766
serial:
  port: COM6
  baudrate: 115200
  timeout_s: 0.02
"""


class ConfigError(ValueError):
    def __init__(self, message: str, *, path: Path | None = None):
        self.path = path
        self.expected_schema_snippet = EXPECTED_SCHEMA_SNIPPET
        detail = {"error": message, "expected_schema_snippet": EXPECTED_SCHEMA_SNIPPET}
        if path is not None:
            detail["config_path"] = str(path)
        super().__init__(json.dumps(detail, ensure_ascii=False))


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SerialConfig(Model):
    port: str = Field(min_length=1)
    baudrate: int = Field(gt=0)
    timeout_s: float = Field(gt=0, le=0.25)


class RuntimeConfig(Model):
    python_executable: Path
    http_port: int = Field(ge=1, le=65535)
    mirror_port: int = Field(ge=1, le=65535)
    event_port: int = Field(default=18766, ge=1, le=65535)
    ipc_margin_s: float = Field(default=10, gt=0, le=120)
    max_operation_timeout_s: float = Field(default=600, gt=0, le=3600)


class Toolchain(Model):
    arm_none_eabi_gcc: Path
    cmake: Path
    ninja: Path


class ProbeConfig(Model):
    backend: Literal["pyocd", "stm32-cli"]
    uid: str
    target: str
    frequency_hz: int = Field(gt=0)
    reset_type: Literal["hw", "sysresetreq"]
    chip_erase: Literal["sector", "auto", "chip"] = "sector"
    pack_version: str
    pack_path: Path | None = None
    cli_path: Path | None = None


class SSHConfig(Model):
    alias: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_][a-zA-Z0-9_-]{0,63}$")
    host: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_:][a-zA-Z0-9_.:%-]*$")
    user: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$")
    port: int | None = Field(default=None, ge=1, le=65535)
    known_hosts: Path | None = None
    cross_compiler: Path | None = None
    remote_root: str = "/tmp/gnd-hil"
    multiplex: bool | None = None
    connect_timeout_s: float = Field(default=1, gt=0, le=2)
    transfer_mode: Literal["scp", "nfs"] = "scp"
    nfs_root: Path | None = None

    @model_validator(mode="after")
    def validate_target(self):
        if not self.host and not self.alias:
            raise ValueError("SSH requires host or alias")
        if self.transfer_mode == "nfs" and not self.nfs_root:
            raise ValueError("NFS requires nfs_root")
        return self

    @field_validator("alias")
    @classmethod
    def validate_ssh_alias(cls, value: str) -> str:
        if value and value.isdecimal():
            raise ValueError("expected an SSH config alias")
        return value

    @field_validator("remote_root")
    @classmethod
    def absolute_remote_root(cls, value: str) -> str:
        path = PurePosixPath(value)
        if not path.is_absolute() or ".." in path.parts or len(path.parts) < 2:
            raise ValueError("expected an absolute POSIX directory below /")
        return value


class BoardBinding(Model):
    probe_uid: str | None = Field(default=None, min_length=1)
    usb_serial: str | None = Field(default=None, min_length=1)
    usb_location: str | None = Field(default=None, min_length=1)
    usb_fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{16}$")
    usb_vid: int | None = Field(default=None, ge=0, le=0xFFFF)
    usb_pid: int | None = Field(default=None, ge=0, le=0xFFFF)
    serial_number: str | None = Field(default=None, min_length=1)
    location: str | None = Field(default=None, min_length=1)


class DiscoveryToolConfig(Model):
    openocd: Path | None = None
    stm32_programmer: Path | None = None
    probe_rs: Path | None = None
    ssh: Path | None = None


class BoardConfig(Model):
    recipe: RecipeId = "generic-elf-uart"
    profile: str | None = None
    policy: str | None = Field(default=None, pattern=r"^[a-z0-9_-]+$")
    nrst_wired: bool | None = Field(default=None, strict=True)
    clock_hz: int | None = Field(default=None, gt=0, strict=True)
    boot_regex: str | None = Field(default=None, min_length=1)

    serial: SerialConfig | None = None
    toolchain: Toolchain | None = None
    probe: ProbeConfig | None = None
    ssh: SSHConfig | None = None
    binding: BoardBinding = Field(default_factory=BoardBinding)
    shell_prompt: str | None = None
    uart_echo: bool | None = None
    uart_init_cols: int | None = Field(default=None, ge=40, le=1000)

    @model_validator(mode="before")
    @classmethod
    def legacy_profile(cls, data):
        if isinstance(data, dict) and "recipe" not in data and data.get("profile"):
            return {**data, "recipe": "mcu-cortex-m"}
        return data

    @field_validator("boot_regex")
    @classmethod
    def check_regex(cls, value):
        if value:
            try:
                re.compile(value.encode())
            except re.error as exc:
                raise ValueError("invalid boot_regex") from exc
        return value

    @model_validator(mode="after")
    def validate_probe_binding(self):
        if self.probe and self.binding.probe_uid and self.probe.uid.casefold() != self.binding.probe_uid.casefold():
            raise ValueError("board binding and transport probe UID must match")
        return self


class Config(BoardConfig):
    schema_version: int = Field(default=1, ge=1, le=1)
    board: str = Field(pattern=rf"^{BOARD_ID}$")
    runtime: RuntimeConfig
    boards: dict[str, BoardConfig] = Field(default_factory=dict)
    tools: DiscoveryToolConfig = Field(default_factory=DiscoveryToolConfig)
    _root: Path = PrivateAttr(default=ROOT)
    _config_path: Path = PrivateAttr(default=ROOT / "config.yaml")
    _primary: tuple[str, BoardConfig] | None = PrivateAttr(default=None)

    @property
    def root(self) -> Path:
        return self._root

    @property
    def config_path(self) -> Path:
        return self._config_path

    @property
    def state_dir(self) -> Path:
        return self.root / ".gnd"

    @property
    def board_ids(self) -> tuple[str, ...]:
        primary_id = self._primary[0] if self._primary else self.board
        return tuple(dict.fromkeys((self.board, primary_id, *self.boards)))

    @model_validator(mode="after")
    def validate_bindings(self):
        if any(not re.fullmatch(BOARD_ID, board) for board in self.boards):
            raise ValueError("invalid board name")
        if len({self.runtime.http_port, self.runtime.mirror_port, self.runtime.event_port}) != 3:
            raise ValueError("IPC, mirror and event ports must be distinct")
        return self

    def for_board(self, board_id: str | None = None) -> "Config":
        board_id = self.board if board_id is None else board_id
        if self._primary is not None and board_id == self.board:
            return self
        primary = self._primary
        if primary is None:
            fields = self.model_dump(include=set(BoardConfig.model_fields))
            if self.board in self.boards:
                fields.update(self.boards[self.board].model_dump(exclude_unset=True))
            primary = (self.board, BoardConfig.model_validate(fields))
        if board_id == primary[0]:
            selected = primary[1]
        elif board_id in self.boards:
            selected = self.boards[board_id]
        else:
            raise ValueError(f"unknown configured board: {board_id}")
        fields = {name: getattr(selected, name) for name in BoardConfig.model_fields}
        view = self.model_copy(update={**fields, "board": board_id})
        view._primary = primary
        return view


def load_config(path: Path | None = None) -> Config:
    requested = path or (Path(os.environ["GND_CONFIG"]) if os.environ.get("GND_CONFIG") else None)
    if requested is None:
        candidate = Path.cwd() / "config.yaml"
        requested = candidate if candidate.is_file() else ROOT / "config.yaml"
    path = requested.expanduser().resolve()
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        config = Config.model_validate(raw)
    except FileNotFoundError as exc:
        raise ConfigError(f"configuration file does not exist: {path}", path=path) from exc
    except (OSError, yaml.YAMLError, ValidationError) as exc:
        raise ConfigError(f"invalid configuration: {exc}", path=path) from exc
    config._root = path.parent
    config._config_path = path
    return config.for_board()
