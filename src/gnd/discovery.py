import hashlib
import os
import re
import shutil
import socket
from collections.abc import Collection
from concurrent.futures import ThreadPoolExecutor, wait
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from serial.tools import list_ports

from gnd.config import Config, SSHConfig
from gnd.transport.target import effective_target
import subprocess


def _fingerprint(kind: str, *parts: object) -> str:
    source = "\0".join((kind, *(str(part or "").casefold() for part in parts)))
    return hashlib.sha256(source.encode("utf-8", errors="replace")).hexdigest()[:16]


def _without_identifiers(value: str | None, *identifiers: str | None) -> str | None:
    for identifier in identifiers:
        if value and identifier:
            value = re.sub(re.escape(identifier), "[redacted]", value, flags=re.IGNORECASE)
    return value


def _connected_probes():
    from pyocd.core.helpers import ConnectHelper

    return ConnectHelper.get_all_connected_probes(blocking=False)


def _ports():
    return sorted(list_ports.comports(), key=lambda item: item.device.casefold())


def _serial_fingerprint(port) -> str | None:
    identity = port.serial_number or port.location
    return _fingerprint("uart", port.vid, port.pid, identity) if identity else None


def _serial_match(cfg: Config, ports) -> tuple[str, str | None]:
    serial = cfg.binding.serial_number or cfg.binding.usb_serial
    location = cfg.binding.location or cfg.binding.usb_location
    fingerprint = cfg.binding.usb_fingerprint
    vid, pid = cfg.binding.usb_vid, cfg.binding.usb_pid
    if serial or location or fingerprint or vid is not None or pid is not None:
        matches = [item.device for item in ports
                   if (vid is None or item.vid == vid)
                   and (pid is None or item.pid == pid)
                   and (not serial or (item.serial_number or "").casefold() == serial.casefold())
                   and (not location or (item.location or "").casefold() == location.casefold())
                   and (not fingerprint or _serial_fingerprint(item) == fingerprint)]
    elif cfg.serial:
        matches = [item.device for item in ports if item.device.casefold() == cfg.serial.port.casefold()]
    else:
        return "not_configured", None
    if len(matches) > 1:
        return "ambiguous", None
    return ("matched", matches[0]) if matches else ("missing", None)


def resolve_serial_port(config: Config, board_id: str | None = None) -> str | None:
    cfg = config.for_board(board_id)
    if (cfg.binding.serial_number or cfg.binding.usb_serial or cfg.binding.location
            or cfg.binding.usb_location or cfg.binding.usb_fingerprint
            or cfg.binding.usb_vid is not None or cfg.binding.usb_pid is not None):
        return _serial_match(cfg, _ports())[1]
    return cfg.serial.port if cfg.serial else None


def _tool(path: Path | None, command: str, root: Path) -> dict:
    if path is not None:
        candidate = root / path
        available = candidate.is_file() and os.access(candidate, os.X_OK)
        return {"available": available, "source": "config"}
    return {"available": shutil.which(command) is not None, "source": "PATH"}


def discover_tools(cfg: Config, *, names: Collection[str] | None = None) -> dict:
    tools = {}
    if names is None or "pyocd" in names:
        try:
            pyocd_version = version("pyocd")
        except PackageNotFoundError:
            pyocd_version = None
        tools["pyocd"] = {"available": pyocd_version is not None, "version": pyocd_version}

    programmer = cfg.tools.stm32_programmer
    if names is None or "stm32_programmer" in names:
        if programmer is None and cfg.probe and cfg.probe.backend == "stm32-cli":
            programmer = cfg.probe.cli_path
        if programmer is None and os.environ.get("ProgramFiles"):
            known = Path(os.environ["ProgramFiles"], "STMicroelectronics", "STM32Cube",
                         "STM32CubeProgrammer", "bin", "STM32_Programmer_CLI.exe")
            if known.is_file():
                programmer = known
    commands = {
        "openocd": (cfg.tools.openocd, "openocd"),
        "stm32_programmer": (programmer, "STM32_Programmer_CLI"),
        "probe_rs": (cfg.tools.probe_rs, "probe-rs"),
        "ssh": (cfg.tools.ssh, "ssh"),
    }
    if cfg.toolchain:
        commands.update({
            "arm_none_eabi_gcc": (cfg.toolchain.arm_none_eabi_gcc, "arm-none-eabi-gcc"),
            "cmake": (cfg.toolchain.cmake, "cmake"),
            "ninja": (cfg.toolchain.ninja, "ninja"),
        })
    for name, (path, command) in commands.items():
        if names is None or name in names:
            tools[name] = _tool(path, command, cfg.root)
    return tools


def _reachable(endpoint: SSHConfig) -> bool:
    try:
        connection = socket.create_connection((endpoint.host, endpoint.port), timeout=endpoint.connect_timeout_s)
    except OSError:
        return False
    connection.close()
    return True


def _ssh_bindings(boards: dict[str, Config], check_ssh: bool) -> dict:
    endpoints = {name: cfg.ssh for name, cfg in boards.items() if cfg.ssh}
    rows = {}
    for name, cfg in list(endpoints.items()):
        try:
            target = effective_target(cfg)
        except (OSError, ValueError, subprocess.SubprocessError):
            rows[name] = {"alias": cfg.alias, "effective_target": None,
                          "reachable": None, "status": "resolution_error"}
            del endpoints[name]
            continue
        endpoints[name] = cfg.model_copy(update={"host": target["host"], "port": target["port"]})
        rows[name] = {"alias": cfg.alias, "host": target["host"], "port": target["port"],
                      "effective_target": target, "reachable": None, "status": "unchecked"}
    if check_ssh and any(value.host for value in endpoints.values()):
        pool = ThreadPoolExecutor(max_workers=8)
        try:
            futures = {pool.submit(_reachable, value): name for name, value in endpoints.items() if value.host}
            done, pending = wait(futures, timeout=2)
            for future in done:
                result = future.result()
                rows[futures[future]].update(reachable=result, status="reachable" if result else "unreachable")
            for future in pending:
                rows[futures[future]].update(status="timeout")
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
    return rows


def scan(config: Config, *, probe: bool = False, check_ssh: bool = False,
         occupied_serial_ports: Collection[str] = (), leased_probe_uids: Collection[str] = (),
         swd_verified_probe_uids: Collection[str] = ()) -> dict:
    """Enumerate devices. Optional probe metadata comes from an unleased probe, with no target attach."""
    errors = {}
    boards = {name: config.for_board(name) for name in config.board_ids}
    occupied = {item.casefold() for item in occupied_serial_ports}
    leased = {item.casefold() for item in leased_probe_uids}
    swd_verified = {item.casefold() for item in swd_verified_probe_uids} & leased
    try:
        ports = _ports()
    except OSError as exc:
        ports = []
        errors["serial"] = type(exc).__name__
    serial_rows = [
        {"port": item.device, "description": _without_identifiers(item.description, item.serial_number, item.location),
         "vid": item.vid, "pid": item.pid, "occupancy": "daemon" if item.device.casefold() in occupied else "unknown",
         "fingerprint": _serial_fingerprint(item)}
        for item in ports
    ]

    probe_rows = []
    physical_probes = {}
    try:
        detected_probes = _connected_probes()
    except Exception as exc:
        detected_probes = []
        errors["probe"] = type(exc).__name__
    for device in detected_probes:
        uid = str(device.unique_id)
        owned = uid.casefold() in leased
        row = {"fingerprint": _fingerprint("probe", uid), "description": _without_identifiers(device.description, uid),
               "occupancy": "daemon" if owned else "unknown", "target": None,
               "target_source": None, "metadata_status": "leased" if owned else "unchecked"}
        if probe and not owned:
            try:
                info = device.associated_board_info
                row["target"] = info.target if info else None
                row["target_source"] = "probe_board_metadata" if row["target"] else None
                row["metadata_status"] = "found" if row["target"] else "unavailable"
            except Exception as exc:
                row["metadata_status"] = type(exc).__name__
        probe_rows.append(row)
        physical_probes.setdefault(uid.casefold(), []).append(row)

    for uid in sorted(swd_verified):
        if uid not in physical_probes:
            row = {"fingerprint": _fingerprint("probe", uid), "description": "STM32 STLink",
                   "occupancy": "daemon", "target": None, "target_source": None,
                   "metadata_status": "live_swd"}
            probe_rows.append(row)
            physical_probes[uid] = [row]

    ssh = _ssh_bindings(boards, check_ssh)
    bindings = {}
    for name, cfg in boards.items():
        status, port = _serial_match(cfg, ports)
        uid = cfg.binding.probe_uid or (cfg.probe.uid if cfg.probe else None)
        candidates = physical_probes.get(uid.casefold(), []) if uid else []
        matched = candidates[0] if len(candidates) == 1 else None
        serial_row = next((row for row in serial_rows if row["port"] == port), None)
        target_hint = cfg.probe.target if cfg.probe else None
        probe_status = ("matched" if matched else "ambiguous" if candidates else "missing" if uid else "not_configured")
        bindings[name] = {"serial_port": port, "serial_status": status,
                          "serial_configured_port": cfg.serial.port if cfg.serial else None,
                          "serial_fingerprint": serial_row["fingerprint"] if serial_row else None,
                          "probe_fingerprint": matched["fingerprint"] if matched else None,
                          "swd_verified": bool(matched and uid and uid.casefold() in swd_verified),
                          "probe_status": probe_status, "target": (matched and matched["target"]) or target_hint,
                          "target_source": (matched and matched["target_source"]) or ("config" if target_hint else None),
                          "ssh": ssh.get(name), "recipe": cfg.recipe, "tools": discover_tools(cfg)}
    return {"serial_ports": serial_rows, "probes": probe_rows, "tools": discover_tools(config),
            "ssh": ssh, "boards": bindings, "errors": errors}
