import os
import re
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

import yaml
from pydantic import ValidationError

from gnd.board.facts import BoardFactRecord
from gnd.config import BOARD_ID, Config
from gnd.discovery import discover_tools
from gnd.recipes import Recipe, get_recipe


QUESTIONS = {
    "mcu": ("Selects the MCU, startup and linker definitions.", "Read the package marking and confirm the full part number with the board BOM."),
    "clock_hz": ("Clock frequency determines UART baud and timer periods.", "Check the reset clock tree or measure a timer driven by the selected clock."),
    "target": ("Identifies the target hardware or Linux board.", "Check the board model, BOM or printed board revision."),
    "architecture": ("Deployment depends on target ABI and architecture.", "On the configured device, compare `uname -m` with the deployed ELF architecture."),
    "probe_interface": ("The selected recipe requires a compatible debug interface.", "Check the debug header and the probe wiring against the board schematic."),
    "memory.flash": ("Constrains which addresses can be programmed.", "Read the flash base and size in the exact part datasheet and linker script."),
    "registers": ("Verification needs named, read-safe register addresses.", "Cross-check the reference manual or vendor SVD for each register."),
    "profiles": ("Verification depends on the selected pin, UART and measurement limits.", "Check board wiring and measure a known-good firmware image."),
    "protected_pins": ("Protects SWD and other reserved board pins.", "Identify reserved debug, boot and power pins in the schematic."),
    "forbidden_writes": ("Protects registers whose writes could break recovery or power.", "Review the reference manual and the board recovery procedure."),
    "serial_console": ("Serial output supplies boot and runtime evidence.", "Check the connector, baud and framing with a read-only console capture."),
    "deploy": ("Defines where an artifact may be staged and executed.", "Confirm the intended target user and writable staging directory."),
    "timing": ("Defines measured timeouts and sampling limits.", "Capture times from reset and known-good operations before setting thresholds."),
    "tools": ("Records compatible tool names and versions for reproducibility.", "Check each tool's version against the tested board setup."),
    "safety": ("States the allowed hardware actions and board-specific redlines.", "Confirm the board recovery procedure and prohibited write operations."),
    "runtime.serial": ("A board needs its own UART settings and serial connection.", "Set the baud and port in local config, then confirm the binding with `gnd scan`."),
    "runtime.probe": ("Debug verification needs the configured board's own probe.", "Check the configured probe and compare its fingerprint with `gnd scan`."),
    "runtime.ssh": ("Deployment requires the configured target SSH endpoint.", "Set the SSH alias and verify connectivity and host key for that board."),
    "runtime.toolchain": ("The MCU build needs a configured compiler, CMake and Ninja.", "Configure the local ARM compiler, CMake and Ninja paths."),
    "tools.jtag": ("JTAG needs a usable OpenOCD or probe-rs tool.", "Check OpenOCD or probe-rs availability and support for the exact adapter and target."),
}


def facts_path(config: Config, board_id: str | None = None) -> Path:
    name = config.board if board_id is None else board_id
    if not re.fullmatch(BOARD_ID, name):
        raise ValueError("invalid board name")
    root = config.root.resolve()
    path = root / "boards" / name / "board_facts.yaml"
    if not path.resolve().is_relative_to(root):
        raise ValueError("board facts path must stay within the workspace")
    return path


def load_facts(config: Config, board_id: str | None = None) -> BoardFactRecord:
    path = facts_path(config, board_id)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return BoardFactRecord.model_validate({} if data is None else data)


@contextmanager
def _facts_lock(config: Config, path: Path):
    directory = config.root / ".gnd"
    directory.mkdir(parents=True, exist_ok=True)
    lock_path = directory / f"facts-{path.parent.name}.lock"
    with lock_path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _atomic_write(path: Path, record: BoardFactRecord) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            yaml.safe_dump(record.model_dump(mode="json", exclude_unset=True), stream, sort_keys=False)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return path


def write_facts(config: Config, record: BoardFactRecord | dict, *, board_id: str | None = None) -> Path:
    facts = BoardFactRecord.model_validate(record)
    path = facts_path(config, board_id)
    with _facts_lock(config, path):
        return _atomic_write(path, facts)


def set_fact(config: Config, board_id: str, key: str, value: object) -> Path:
    """Set a schema-validated fact using a dotted path and atomically replace the document."""
    path = facts_path(config, board_id)
    parts = key.split(".")
    if not all(re.fullmatch(r"[A-Za-z0-9_-]+", part) for part in parts):
        raise ValueError("invalid fact key")
    with _facts_lock(config, path):
        try:
            data = load_facts(config, board_id).model_dump(mode="json", exclude_unset=True)
        except FileNotFoundError:
            data = {"schema_version": 2}
        current = data
        for part in parts[:-1]:
            child = current.setdefault(part, {})
            if not isinstance(child, dict):
                raise ValueError(f"fact key {part!r} does not contain nested facts")
            current = child
        current[parts[-1]] = value
        return _atomic_write(path, BoardFactRecord.model_validate(data))


def _fact_value(data: dict, field: str):
    value = data
    for part in field.split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def _runtime_missing(cfg: Config, recipe: Recipe, discovery: dict | None, mode: str) -> list[str]:
    board = {} if discovery is None else discovery.get("boards", {}).get(cfg.board, {})
    tools = None if discovery is None else board.get("tools", discovery.get("tools", {}))
    missing = []

    def available(tool: str) -> bool:
        results = discover_tools(cfg, names=(tool,)) if tools is None else tools
        return bool(results.get(tool, {}).get("available"))

    if mode not in {"readonly", "runtime", "build"}:
        raise ValueError("fact gate mode must be readonly, runtime or build")
    if recipe.id != "jtag-generic":
        if not cfg.serial or board.get("serial_status") in {"missing", "ambiguous"}:
            missing.append("runtime.serial")
    if mode == "readonly" and recipe.id.startswith("linux-soc"):
        return missing
    if recipe.transport == "swd+uart":
        if not cfg.probe or board.get("probe_status") in {"missing", "ambiguous"}:
            missing.append("runtime.probe")
        if cfg.probe:
            tool = "pyocd" if cfg.probe.backend == "pyocd" else "stm32_programmer"
            if not available(tool):
                missing.append(f"tools.{tool}")
        if recipe.id == "generic-elf-uart":
            return missing
        if not cfg.toolchain:
            missing.append("runtime.toolchain")
        else:
            for tool in ("arm_none_eabi_gcc", "cmake", "ninja"):
                if not available(tool):
                    missing.append(f"tools.{tool}")
    elif recipe.id == "linux-soc-ssh":
        ssh_unreachable = ((board.get("ssh") or {}).get("status") in {"unreachable", "timeout"}
                           or (mode == "runtime" and cfg.serial is not None))
        if not cfg.ssh and not (mode == "runtime" and cfg.serial):
            missing.append("runtime.ssh")
        if mode == "build" or not ssh_unreachable:
            if not available("ssh"):
                missing.append("tools.ssh")
        if mode == "build" and (not cfg.ssh or not cfg.ssh.cross_compiler or not cfg.ssh.cross_compiler.is_file()):
            missing.append("runtime.ssh.cross_compiler")
    elif recipe.id == "linux-soc-uart":
        pass
    else:
        if not (cfg.binding.probe_uid or cfg.probe) or board.get("probe_status") in {"missing", "ambiguous"}:
            missing.append("runtime.probe")
        if not any(available(tool) for tool in ("openocd", "probe_rs")):
            missing.append("tools.jtag")
    return missing


def _question(field: str) -> dict:
    reason, how = QUESTIONS.get(field, (
        "The recipe needs this board fact or local tool.",
        "Confirm the value using board documentation or check local tool availability with `gnd scan`.",
    ))
    return {"field": field, "reason": reason, "how_to_check": how}


def fact_gate(config: Config, recipe: str | None = None, *, discovery: dict | None = None,
              mode: str = "runtime") -> dict:
    cfg = config.for_board()
    selected = get_recipe(recipe or cfg.recipe)
    path = facts_path(cfg)
    errors = []
    try:
        facts = load_facts(cfg)
    except FileNotFoundError:
        facts = BoardFactRecord()
    except ValidationError as exc:
        errors = [{"field": ".".join(map(str, item["loc"])) or "board_facts.yaml", "type": item["type"]}
                  for item in exc.errors(include_input=False, include_url=False, include_context=False)]
        facts = BoardFactRecord()
    except (OSError, yaml.YAMLError) as exc:
        errors = [{"field": "board_facts.yaml", "type": type(exc).__name__}]
        facts = BoardFactRecord()
    data = facts.model_dump(mode="json", exclude_unset=True, exclude_none=True)
    if cfg.clock_hz is not None:
        data["clock_hz"] = cfg.clock_hz
    missing = [field for field in selected.required_facts
               if _fact_value(data, field) is None or _fact_value(data, field) == {}]
    if mode == "readonly" and selected.id.startswith("linux-soc"):
        missing = []
    if selected.id == "mcu-cortex-m" and (not cfg.profile or cfg.profile not in facts.profiles):
        if "profiles" not in missing:
            missing.append("profiles")
    if selected.id == "jtag-generic" and facts.probe_interface not in {None, "jtag"}:
        missing.append("probe_interface")
    missing = list(dict.fromkeys([*missing, *(error["field"] for error in errors),
                                  *_runtime_missing(cfg, selected, discovery, mode)]))
    safety = facts.safety.model_dump(mode="json") if facts.safety else {}
    safety.update(protected_pins=list(facts.protected_pins or ()), forbidden_writes=list(facts.forbidden_writes or ()))
    return {"ok": not missing, "status": "READY" if not missing else "NEEDS_DEVELOPER_INPUT",
            "board": cfg.board, "recipe": selected.id, "path": path.as_posix(), "verified_facts": data,
            "missing_facts": missing, "developer_questions": [_question(field) for field in missing],
            "safety_redlines": safety, "validation_errors": errors}
