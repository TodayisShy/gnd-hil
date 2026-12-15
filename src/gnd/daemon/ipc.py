import asyncio
import hmac
import json
import math
import os
import socket
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from gnd.timing import Operation

HOST = "127.0.0.1"
LOCAL_HTTP = build_opener(ProxyHandler({}))
DAEMON_READY_TIMEOUT_S = 3.0
_ensure_lock: asyncio.Lock | None = None


def token_path(cfg):
    return cfg.root / ".gnd" / f"ipc-{cfg.runtime.http_port}.token"


def _daemon_ready(cfg) -> bool:
    token = token_path(cfg)
    if not token.is_file():
        return False
    try:
        value = token.read_text(encoding="ascii").strip()
        if not value:
            return False
        call = Request(f"http://{HOST}:{cfg.runtime.http_port}/status", data=b"{}", method="POST",
                       headers={"Content-Type": "application/json", "Authorization": f"Bearer {value}"})
        with LOCAL_HTTP.open(call, timeout=0.2) as response:
            result = json.load(response)
        return isinstance(result.get("data"), dict) and "operation" in result
    except (OSError, UnicodeError):
        return False


def _spawn_daemon(cfg):
    environment = os.environ.copy()
    environment["GND_CONFIG"] = str(cfg.config_path)
    command = [sys.executable, "-m", "gnd.cli", "--config", str(cfg.config_path), "daemon", "start"]
    creation_flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    if os.name == "nt":
        creation_flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.Popen(command, cwd=cfg.root, env=environment,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, close_fds=True,
                            creationflags=creation_flags)


def _startup_lock_path(cfg):
    return cfg.state_dir / f"daemon-start-{cfg.runtime.http_port}.lock"


def _process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except (OSError, ValueError):
        return False
    return True


def _acquire_startup_lock(cfg) -> bool:
    path = _startup_lock_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        try:
            pid = int(path.read_text(encoding="ascii"))
        except (OSError, ValueError):
            pid = 0
        age_s = max(0.0, time.time() - path.stat().st_mtime)
        if pid and _process_alive(pid) and age_s < DAEMON_READY_TIMEOUT_S + 2:
            return False
        path.unlink(missing_ok=True)
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    with os.fdopen(descriptor, "w", encoding="ascii") as handle:
        handle.write(str(os.getpid()))
    return True


def _release_startup_lock(cfg):
    _startup_lock_path(cfg).unlink(missing_ok=True)


async def _ensure_daemon(cfg):
    global _ensure_lock
    if _ensure_lock is None:
        _ensure_lock = asyncio.Lock()
    async with _ensure_lock:
        if _daemon_ready(cfg):
            return
        owns_lock = await asyncio.to_thread(_acquire_startup_lock, cfg)
        if owns_lock:
            await asyncio.to_thread(_spawn_daemon, cfg)
        deadline = asyncio.get_running_loop().time() + DAEMON_READY_TIMEOUT_S
        try:
            while asyncio.get_running_loop().time() < deadline:
                if await asyncio.to_thread(_daemon_ready, cfg):
                    return
                await asyncio.sleep(0.05)
            raise TimeoutError(f"gnd daemon did not become ready within {DAEMON_READY_TIMEOUT_S:.0f}s")
        finally:
            if owns_lock:
                await asyncio.to_thread(_release_startup_lock, cfg)


def operation_budget(cfg, route, data):
    maximum = cfg.runtime.max_operation_timeout_s
    if route in {"status", "stop"}:
        return min(5, maximum)
    duration = data.get("timeout_s")
    if route == "interact_and_watch" and data.get("steps"):
        duration = sum(step.get("timeout_s") or 1 for step in data["steps"])
    if duration is None:
        return maximum
    if type(duration) not in (int, float) or not math.isfinite(duration) or duration <= 0:
        raise ValueError("operation timeout must be finite and positive")
    if duration > maximum:
        raise ValueError(f"operation timeout exceeds configured maximum of {maximum:g}s")
    # Allow an interaction to report a normal wait-pattern timeout before cancellation.
    return min(maximum, duration + 2) if route == "interact_and_watch" else duration


def ipc_timeout(cfg, route, data):
    return operation_budget(cfg, route, data) + cfg.runtime.ipc_margin_s


def request(cfg, route: str, **data):
    token = token_path(cfg).read_text(encoding="ascii").strip()
    call = Request(f"http://{HOST}:{cfg.runtime.http_port}/{route}",
                   data=json.dumps(data).encode(), method="POST",
                   headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    timeout = ipc_timeout(cfg, route, data)
    try:
        with LOCAL_HTTP.open(call, timeout=timeout) as response:
            result = json.load(response)
    except HTTPError as exc:
        with exc:
            raise RuntimeError(json.load(exc)["error"]) from exc
    except (TimeoutError, URLError) as exc:
        if isinstance(exc, URLError) and not isinstance(exc.reason, TimeoutError):
            raise
        raise TimeoutError(f"IPC response timeout after {timeout:g}s for {route}") from exc
    Operation.model_validate(result["operation"])
    return result


async def async_request(cfg, route: str, **data):
    import httpx

    timeout = ipc_timeout(cfg, route, data)
    await _ensure_daemon(cfg)
    token = await asyncio.to_thread(token_path(cfg).read_text, encoding="ascii")
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=timeout) as client:
            response = await client.post(f"http://{HOST}:{cfg.runtime.http_port}/{route}", json=data,
                                         headers={"Authorization": f"Bearer {token.strip()}"})
    except httpx.TimeoutException as exc:
        raise TimeoutError(f"IPC response timeout after {timeout:g}s for {route}") from exc
    result = response.json()
    if response.is_error:
        raise RuntimeError(result["error"])
    Operation.model_validate(result["operation"])
    return result


def authorized_bearer(value: str, token: str) -> bool:
    scheme, separator, presented = value.strip().partition(" ")
    return bool(separator and scheme.casefold() == "bearer"
                and hmac.compare_digest(presented, token))
