import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from importlib.metadata import version
from pathlib import Path

import serial
from pyocd.core.helpers import ConnectHelper
from pyocd.target.pack.pack_target import ManagedPacks

from gnd.hygiene import probe_alias


TOOL_VERSION_REFRESH_SEC = 60


def _file_identity(path):
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


@lru_cache(maxsize=32)
def _tool_version(path, _identity, _directory, _time_window, environment, recorder):
    result = recorder.run([str(path), "--version"], "env_setup", env=dict(environment), timeout=5)
    return result.stdout.splitlines()[0]


@lru_cache(maxsize=4)
def _indexed_packs(index_path, _identity):
    from cmsis_pack_manager import Cache

    cache = Cache(True, True, json_path=index_path.parent)
    return frozenset(cache.packs_for_devices(cache.index.values()))


def tool_env(cfg):
    tools = cfg.toolchain
    dirs = [cfg.runtime.python_executable.parent / "Library/bin", tools.cmake.parent,
            tools.ninja.parent, tools.arm_none_eabi_gcc.parent]
    return {**os.environ, "PATH": os.pathsep.join([*map(str, dirs), os.environ.get("PATH", "")])}


def doctor(cfg, recorder, *, uart_status=None, probe_status=None):
    def check(name, action):
        try:
            with recorder.span(f"doctor.{name}", "env_setup"):
                return name, {"ok": True, "detail": action()}
        except Exception as exc:
            return name, {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}

    def require(condition, detail):
        if not condition:
            raise RuntimeError(detail)
        return detail

    def tool(path):
        if probe_status is not None and path.is_absolute():
            # Directory changes catch replaced DLLs. Refresh periodically for in-place writes.
            time_window = int(time.monotonic() // TOOL_VERSION_REFRESH_SEC)
            return _tool_version(path, _file_identity(path), _file_identity(path.parent),
                                 time_window, tuple(tool_env(cfg).items()), recorder)
        return recorder.run([str(path), "--version"], "env_setup", env=tool_env(cfg),
                            timeout=5).stdout.splitlines()[0]

    def pack():
        cfg_pack = cfg.probe
        if not cfg_pack.pack_path and cfg_pack.pack_version == "builtin":
            from pyocd.target.builtin import BUILTIN_TARGETS
            return require(cfg_pack.target.lower() in BUILTIN_TARGETS, cfg_pack.target)
        if cfg_pack.pack_path:
            from pyocd.target.pack.cmsis_pack import CmsisPack

            with cfg_pack.pack_path.open("rb") as handle:
                devices = CmsisPack(handle).devices
                return require(
                    any(d.part_number.casefold() == cfg_pack.target.casefold() for d in devices),
                    f"{cfg_pack.pack_path.name} / {cfg_pack.target}",
                )
        detail = f"Keil.STM32H7xx_DFP {cfg_pack.pack_version}"
        if probe_status is None:
            return require(any(p.vendor == "Keil" and p.pack == "STM32H7xx_DFP"
                               and p.version == cfg_pack.pack_version
                               for p in ManagedPacks.get_installed_packs()), detail)

        from cmsis_pack_manager import Cache, CmsisPackRef

        expected = CmsisPackRef("Keil", "STM32H7xx_DFP", cfg_pack.pack_version)
        cache = Cache(True, True)
        path = Path(cache.data_path) / expected.get_pack_name()
        index = Path(cache.index_path)
        return require(index.is_file() and expected in _indexed_packs(index, _file_identity(index))
                       and path.is_file(), detail)

    def probe():
        if probe_status is not None:
            return require(probe_status, f"{probe_alias(cfg.probe.uid)} daemon SWD read")
        probes = ConnectHelper.get_all_connected_probes(blocking=False)
        return require(
            any(p.unique_id.casefold() == cfg.probe.uid.casefold() for p in probes),
            f"{probe_alias(cfg.probe.uid)} (detected {len(probes)} probe(s))",
        )

    def uart():
        if uart_status is not None:
            return require(uart_status, f"{cfg.serial.port} daemon handle")
        with serial.Serial(cfg.serial.port, cfg.serial.baudrate, timeout=cfg.serial.timeout_s):
            return f"{cfg.serial.port} opened at {cfg.serial.baudrate}"

    def pyocd_version():
        installed = version("pyocd")
        return require(installed.startswith("0.46."), installed)

    actions = {
        "python": lambda: require(sys.version_info[:2] >= (3, 11), sys.version.split()[0]),
        "pyocd": pyocd_version,
        "pack": pack, "st_link": probe, "uart": uart,
    }
    if cfg.toolchain:
        actions.update(gcc=lambda: tool(cfg.toolchain.arm_none_eabi_gcc),
                       cmake=lambda: tool(cfg.toolchain.cmake),
                       ninja=lambda: tool(cfg.toolchain.ninja))
    start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=len(actions)) as pool:
        pending = [pool.submit(check, name, action) for name, action in actions.items()]
        checks = dict(result.result() for result in pending)
    elapsed = time.perf_counter() - start
    return {"ok": elapsed < 10 and all(x["ok"] for x in checks.values()),
            "elapsed_sec": elapsed, "checks": checks}
