from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import math
import os
import re
import shlex
import subprocess
import time
from datetime import datetime, timezone
from gnd.transport.target import effective_target, options
from gnd.daemon.locks import finish_in_thread
from collections.abc import Sequence
from contextlib import suppress
from enum import StrEnum
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory, TemporaryFile
from typing import Protocol
from uuid import uuid4

from gnd.config import SSHConfig
from gnd.transport.files import NfsFileTransfer
from gnd.uart.client import UartClient

_ALIAS = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,63}\Z")
_REMOTE_PART = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*\Z")
_OPERATIONS = {
    "uname": ("uname", "-sr"),
    "uptime": ("uptime",),
    "memory": ("free", "-b"),
    "disk": ("df", "-Pk"),
    "system_health": ("sh", "-c", "uptime; cat /proc/meminfo; dmesg 2>&1 | tail -n 40"),
}
_UART_READONLY = {"uname", "uptime", "free", "dmesg"}
_UART_BOOTSTRAP = _UART_READONLY | {"ip", "ifconfig", "dhclient", "udhcpc", "mount", "ping"}
_PROCESS_OUTPUT_LIMIT = 65536
_UART_OUTPUT_LIMIT = 4096


class LinuxBootState(StrEnum):
    UNKNOWN = "unknown"
    U_BOOT = "u_boot"
    LINUX_BOOTING = "linux_booting"
    LINUX_LOGIN = "linux_login"
    LINUX_SHELL = "linux_shell"
    KERNEL_PANIC = "kernel_panic"


_BOOT_MARKERS = (
    (LinuxBootState.KERNEL_PANIC, rb"kernel panic(?:\s+-\s+not syncing|\s*:)"),
    (LinuxBootState.U_BOOT, rb"^\s*(?:U-Boot(?: SPL)? \d{4}\.\d+|=>\s*$)"),
    (LinuxBootState.LINUX_BOOTING, rb"Starting kernel\b|\bLinux version \d"),
    (LinuxBootState.LINUX_LOGIN, rb"^(?:[\w.-]+\s+)?login:\s*$"),
    (
        LinuxBootState.LINUX_SHELL,
        rb"^\s*(?:\[[\w.-]+@[\w.-]+[^\r\n]*\]|[\w.-]+@[\w.-]+:[^\r\n]*)[#$]\s*$",
    ),
)
_BOOT_PATTERNS = tuple((state, re.compile(pattern, re.I)) for state, pattern in _BOOT_MARKERS)


def classify_linux_uart(data: bytes) -> LinuxBootState:
    """Classify the most recent recognizable boot phase in a UART window."""
    state = LinuxBootState.UNKNOWN
    for line in data.splitlines():
        for candidate, pattern in _BOOT_PATTERNS:
            if not pattern.search(line):
                continue
            if state == LinuxBootState.KERNEL_PANIC and candidate not in {
                LinuxBootState.U_BOOT, LinuxBootState.LINUX_BOOTING,
            }:
                break
            if candidate == LinuxBootState.LINUX_BOOTING and state in {
                LinuxBootState.LINUX_LOGIN, LinuxBootState.LINUX_SHELL,
            }:
                break
            state = candidate
            break
    return state


class ProcessRunner(Protocol):
    async def __call__(
        self, argv: Sequence[str], *, timeout: float, cwd: Path | None = None,
        detach: bool = False,
    ) -> subprocess.CompletedProcess[str]: ...


async def _read_bounded(stream: asyncio.StreamReader, stream_sink=None, direction: str | None = None) -> str:
    output = bytearray()
    truncated = False
    while chunk := await stream.read(8192):
        if stream_sink is not None:
            try:
                stream_sink(direction, chunk)
            except Exception:
                pass
        remaining = _PROCESS_OUTPUT_LIMIT - len(output)
        output.extend(chunk[:remaining])
        truncated |= len(chunk) > remaining
    if truncated:
        output.extend(b"\n[output truncated]\n")
    return output.decode("utf-8", errors="replace")


def _validate_timeout(timeout: float) -> None:
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("process timeout must be finite and positive")


def _run_process_threaded(argv, *, timeout, cwd, stream_sink):
    process = subprocess.Popen(
        list(argv), cwd=cwd, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert process.stdout is not None and process.stderr is not None

    def read_stream(stream, direction):
        output = bytearray()
        truncated = False
        while chunk := stream.read(8192):
            stream_sink(direction, chunk)
            remaining = _PROCESS_OUTPUT_LIMIT - len(output)
            output.extend(chunk[:remaining])
            truncated |= len(chunk) > remaining
        if truncated:
            output.extend(b"\n[output truncated]\n")
        return output.decode("utf-8", errors="replace")

    with ThreadPoolExecutor(max_workers=2) as pool:
        stdout_future = pool.submit(read_stream, process.stdout, "stdout")
        stderr_future = pool.submit(read_stream, process.stderr, "stderr")
        try:
            returncode = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            raise TimeoutError("SSH process timed out") from None
        return subprocess.CompletedProcess(argv, returncode,
                                           stdout_future.result(), stderr_future.result())


async def _run_detaching_process(
    argv: Sequence[str], *, timeout: float, cwd: Path | None,
) -> subprocess.CompletedProcess[str]:
    # The background master can inherit the launcher's standard streams. A pipe
    # would keep its reader waiting for EOF until that master exits.
    with TemporaryFile() as stdout, TemporaryFile() as stderr:
        process = await asyncio.create_subprocess_exec(
            *argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
        )
        try:
            async with asyncio.timeout(timeout):
                returncode = await process.wait()
        except (TimeoutError, asyncio.CancelledError):
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
            raise
        stdout.seek(0)
        stderr.seek(0)
        return subprocess.CompletedProcess(
            argv, returncode,
            stdout.read(_PROCESS_OUTPUT_LIMIT).decode("utf-8", errors="replace"),
            stderr.read(_PROCESS_OUTPUT_LIMIT).decode("utf-8", errors="replace"),
        )


async def run_process(
    argv: Sequence[str], *, timeout: float, cwd: Path | None = None,
    detach: bool = False, stream_sink=None,
) -> subprocess.CompletedProcess[str]:
    _validate_timeout(timeout)
    if detach:
        return await _run_detaching_process(argv, timeout=timeout, cwd=cwd)
    if stream_sink is not None:
        return await asyncio.to_thread(_run_process_threaded, argv, timeout=timeout,
                                       cwd=cwd, stream_sink=stream_sink)
    process = await asyncio.create_subprocess_exec(
        *argv, cwd=cwd, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert process.stdout is not None and process.stderr is not None
    try:
        async with asyncio.timeout(timeout):
            stdout, stderr, returncode = await asyncio.gather(
                _read_bounded(process.stdout, stream_sink, "stdout"),
                _read_bounded(process.stderr, stream_sink, "stderr"),
                process.wait(),
            )
    except (TimeoutError, asyncio.CancelledError):
        with suppress(ProcessLookupError):
            process.kill()
        # A descendant may still hold a pipe open. Wait for the killed process
        # while bounding the drain, including that case.
        with suppress(TimeoutError):
            await asyncio.wait_for(process.communicate(), timeout=1)
        raise
    return subprocess.CompletedProcess(argv, returncode, stdout, stderr)


def _check(result: subprocess.CompletedProcess[str], action: str) -> None:
    if result.returncode:
        message = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(f"{action} failed (exit {result.returncode}): {message}")


async def cross_build(
    compiler: Path, source: Path, output: Path, *, timeout: float = 60,
    runner: ProcessRunner = run_process,
) -> Path:
    """Compile a local C file with an operator-configured cross compiler."""
    _validate_timeout(timeout)
    source = source.resolve(strict=True)
    output = output.resolve()
    if source.suffix != ".c" or not source.is_file() or source == output:
        raise ValueError("cross-build requires a C source and a separate output file")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="gnd-build-", dir=output.parent) as directory:
        artifact = Path(directory) / output.name
        result = await runner(
            [str(compiler), "-O2", "-o", str(artifact), str(source)],
            cwd=source.parent, timeout=timeout,
        )
        _check(result, "cross-build")
        if not artifact.is_file() or not artifact.stat().st_size:
            raise RuntimeError("cross-build did not produce an artifact")
        artifact.replace(output)
    return output


def _remote_path(value: str) -> PurePosixPath:
    components = value.removeprefix("/").split("/")
    if not value or not all(_REMOTE_PART.fullmatch(part) for part in components):
        raise ValueError("invalid remote path")
    return PurePosixPath(value)


def _ssh_path_option(name: str, path: Path) -> str:
    # OpenSSH reparses the value of each -o argument as a config directive.
    value = path.as_posix()
    if any(char in value for char in ('"', "\r", "\n")) or "${" in value:
        raise ValueError(f"unsupported characters in {name} path")
    return f'{name}="{value.replace("%", "%%")}"'


class SshAdapter:
    """OpenSSH operations for one configured Linux board, with continuous UART RX."""

    def __init__(
        self, alias: str, uart: UartClient | None = None, *,
        known_hosts: Path | None = None, remote_root: str = "/tmp/gnd-hil",
        artifact_root: Path | None = None, multiplex: bool | None = None,
        connect_timeout_s: float = 3, runner: ProcessRunner = run_process,
        event_sink=None, transfer_mode: str = "scp", nfs_root: Path | None = None,
        uart_init_cols: int | None = None, endpoint: SSHConfig | None = None, defer_uart=False,
    ):
        if endpoint is None and (not _ALIAS.fullmatch(alias) or alias.isdecimal()):
            raise ValueError("SSH target must be a configured alias")
        _validate_timeout(connect_timeout_s)
        self.alias = alias
        self.endpoint = endpoint
        self.target_args = options(endpoint) if endpoint else []
        self.effective_target = effective_target(endpoint) if endpoint and endpoint.host else None
        self.ssh_error = self.ssh_verified_at = None
        self.defer_uart = defer_uart
        self.uart_released = False
        self.uart = uart
        self.remote_root = _remote_path(remote_root)
        if not self.remote_root.is_absolute():
            raise ValueError("remote root must be absolute")
        self.artifact_root = artifact_root.resolve() if artifact_root is not None else None
        self.multiplex = os.name != "nt" if multiplex is None else multiplex
        self.runner = runner
        self.event_sink = event_sink
        self.transfer_mode = transfer_mode
        self.nfs_root = nfs_root
        self.uart_init_cols = uart_init_cols
        self._options = [
            "BatchMode=yes", "StrictHostKeyChecking=yes", "UpdateHostKeys=no",
            "ForwardAgent=no", "ForwardX11=no", "ClearAllForwardings=yes", "ProxyCommand=none",
            f"ConnectTimeout={math.ceil(connect_timeout_s)}",
        ]
        if known_hosts is not None:
            self._options.append(_ssh_path_option("UserKnownHostsFile", known_hosts.resolve()))
        self._socket_dir: TemporaryDirectory[str] | None = None
        self._master_attempted = False
        self._started = False
        self._ssh_ok: bool | None = None
        self._boot_cursor = 0
        self._generation = 0
        self._boot_state = LinuxBootState.UNKNOWN
        self._io_lock = asyncio.Lock()

    @classmethod
    def from_config(cls, config: SSHConfig, uart: UartClient | None = None, **kwargs) -> SshAdapter:
        uart_init_cols = kwargs.pop("uart_init_cols", None)
        return cls(
            config.host or config.alias, uart, endpoint=config, known_hosts=config.known_hosts,
            remote_root=config.remote_root, multiplex=config.multiplex,
            connect_timeout_s=config.connect_timeout_s,
            transfer_mode=config.transfer_mode, nfs_root=config.nfs_root,
            uart_init_cols=uart_init_cols, **kwargs,
        )

    @staticmethod
    def allowed_uart_command(command: str, *, ssh_reachable: bool) -> bool:
        command = command.strip().split(None, 1)[0] if command.strip() else ""
        return command in (_UART_READONLY if ssh_reachable else _UART_BOOTSTRAP)

    def _argv(self, executable: str, *, master: bool = False) -> list[str]:
        options = [*self._options, f"ControlMaster={'yes' if master else 'no'}"]
        if self._socket_dir is None:
            options.extend(("ControlPath=none", "ControlPersist=no"))
        else:
            options.append(_ssh_path_option("ControlPath", Path(self._socket_dir.name) / "c"))
            options.append("ControlPersist=60")
        return [executable, *self.target_args, *(arg for option in options for arg in ("-o", option))]

    async def start(self) -> None:
        async with self._io_lock:
            if self._started:
                return
            self._boot_cursor = self.uart.ring.cursor if self.uart else 0
            self._generation = self.uart.disconnections if self.uart else 0
            self._boot_state = LinuxBootState.UNKNOWN
            try:
                if self.multiplex:
                    self._socket_dir = TemporaryDirectory(prefix="gnd-ssh-")
                    # Validate before taking ownership of the UART.
                    self._argv("ssh")
                if self.uart and not self.defer_uart:
                    await self.ensure_uart()
            except BaseException:
                if self._socket_dir is not None:
                    self._socket_dir.cleanup()
                    self._socket_dir = None
                raise
            self._started = True

    async def close(self) -> None:
        async with self._io_lock:
            if not self._started:
                return
            try:
                if self._socket_dir is not None and self._master_attempted:
                    await self.runner([*self._argv("ssh"), "-O", "exit", self.alias], timeout=3)
            finally:
                try:
                    if self._socket_dir is not None:
                        self._socket_dir.cleanup()
                finally:
                    self._socket_dir = None
                    self._master_attempted = self._started = False
                    self._ssh_ok = None
                    if self.uart:
                        await self.uart.close()

    async def ensure_uart(self):
        if self.uart is None or self.uart_released:
            raise ValueError("UART not configured or released")
        if self.uart.connection is None:
            await self.uart.start()
            if self.uart_init_cols:
                with suppress(OSError, RuntimeError):
                    await self.uart.write(f"stty cols {self.uart_init_cols}\n".encode("ascii"))

    async def release_uart(self):
        async with self._io_lock:
            await self.uart.close()
            self.uart_released = True
            return self.status()

    async def acquire_uart(self):
        async with self._io_lock:
            await self.uart.start()
            self.uart_released = False
            return self.status()

    async def _resolve(self):
        if self.endpoint and not self.endpoint.host:
            target = await asyncio.to_thread(effective_target, self.endpoint)
            if self._master_attempted and self.effective_target != target:
                # An existing multiplex socket still points to the previous destination.
                raise RuntimeError("SSH alias changed during a session. Restart the daemon to reconnect.")
            self.effective_target = target

    def _record_link(self, result):
        if result.returncode == 255:
            self._ssh_ok = False
            self.ssh_error = result.stderr.strip()[:512] or "SSH connection failed"
        else:
            self._ssh_ok = True
            self.ssh_error = None
            self.ssh_verified_at = datetime.now(timezone.utc).isoformat()

    async def _start_master(self, timeout: float) -> subprocess.CompletedProcess[str] | None:
        if self._socket_dir is None:
            return None
        if self._master_attempted:
            check = await self.runner([*self._argv("ssh"), "-O", "check", self.alias], timeout=timeout)
            if check.returncode == 0:
                return None
        self._master_attempted = True
        result = await self.runner(
            [*self._argv("ssh", master=True), "-MNf", self.alias], timeout=timeout, detach=True,
        )
        return result if result.returncode else None

    async def _execute(self, command: Sequence[str], timeout: float, stream_sink=None) -> subprocess.CompletedProcess[str]:
        failure = await self._start_master(timeout)
        if failure is not None:
            return failure
        argv = [*self._argv("ssh"), "-T", self.alias, shlex.join(command)]
        if stream_sink is None:
            return await self.runner(argv, timeout=timeout)
        try:
            return await self.runner(argv, timeout=timeout, stream_sink=stream_sink)
        except TypeError as exc:
            if "stream_sink" not in str(exc):
                raise
            return await self.runner(argv, timeout=timeout)

    def _window(self, start: int, generation: int) -> tuple[bytes, bool]:
        if self.uart.disconnections != generation:
            return b"", False
        try:
            rows = self.uart.ring.since(start)
        except ValueError:
            rows = list(self.uart.ring.events)
            return bytes(byte for _, _, byte in rows), False
        return bytes(byte for _, _, byte in rows), True

    def _capture(self, start: int, generation: int, connected: bool) -> dict | None:
        if self.uart is None:
            return None
        data, complete = self._window(start, generation)
        return {
            "start_cursor": start, "end_cursor": self.uart.ring.cursor,
            "generation": generation, "complete": complete and connected,
            "text": data[-_UART_OUTPUT_LIMIT:].decode("utf-8", errors="replace"),
            "text_truncated": len(data) > _UART_OUTPUT_LIMIT,
            "boot_state": classify_linux_uart(data).value,
        }

    def _sync_generation(self) -> None:
        generation = self.uart.disconnections
        if generation != self._generation:
            self._generation = generation
            cursor = getattr(self.uart, "generation_cursor", self.uart.ring.cursor)
            self._boot_cursor = max(self._boot_cursor, cursor)
            self._boot_state = LinuxBootState.UNKNOWN

    def snapshot_status(self) -> dict:
        return self.status(refresh_boot=False)

    def status(self, *, refresh_boot=True) -> dict:
        cursor, generation = 0, 0
        if self.uart:
            self._sync_generation()
            cursor, generation = self.uart.ring.cursor, self.uart.disconnections
        if refresh_boot and self._started and self.uart and self.uart.connection is not None:
            data, _ = self._window(self._boot_cursor, generation)
            state = classify_linux_uart(data)
            if state != LinuxBootState.UNKNOWN:
                self._boot_state = state
        return {
            "alias": self.alias, "ssh_ok": self._ssh_ok,
            "multiplex": self.multiplex, "cursor": cursor,
            "effective_target": self.effective_target, "ssh_last_error": self.ssh_error,
            "ssh_verified_at": self.ssh_verified_at, "uart_released": self.uart_released,
            "uart_connected": bool(self.uart and self.uart.connection is not None),
            "uart_port": getattr(self.uart, "active_port", None),
            "uart_verified_at": getattr(self.uart, "last_verified_at", None),
            "uart_last_error": getattr(self.uart, "last_error", None),
            "uart_disconnections": generation, "boot_state": self._boot_state.value,
        }

    def _require_started(self) -> None:
        if not self._started:
            raise RuntimeError("SSH adapter is closed")

    def _uart_mark(self) -> tuple[int, int, bool]:
        self._require_started()
        if not self.uart:
            return 0, 0, False
        self._sync_generation()
        return self.uart.ring.cursor, self.uart.disconnections, self.uart.connection is not None

    def _emit_event(self, operation_id, event_type, direction, data):
        if self.event_sink is not None:
            try:
                self.event_sink(operation_id, event_type, direction, data)
            except Exception:
                pass

    async def run(self, operation: str, *, timeout: float = 10, operation_id: str | None = None) -> dict:
        if operation not in _OPERATIONS:
            raise ValueError(f"unsupported Linux operation: {operation!r}")
        _validate_timeout(timeout)
        async with self._io_lock:
            started = time.monotonic()
            mark = self._uart_mark()
            operation_id = operation_id or uuid4().hex
            self._emit_event(operation_id, "ssh_operation", "meta", {"operation": operation})

            def stream_sink(direction, chunk):
                event_type = "ssh_stdout" if direction == "stdout" else "ssh_stderr"
                self._emit_event(operation_id, event_type, direction, {
                    "chunk": chunk.decode("utf-8", errors="replace"), "bytes": len(chunk),
                })

            previous = self._ssh_ok
            try:
                async with asyncio.timeout(timeout):
                    await self._resolve()
                    result = await self._execute(_OPERATIONS[operation], timeout, stream_sink=stream_sink)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                self._ssh_ok = False
                self.ssh_error = str(exc) or "SSH execution timeout"
                result = subprocess.CompletedProcess(
                    (), 124 if isinstance(exc, TimeoutError) else 127,
                    "", str(exc) or "SSH command timed out",
                )
            else:
                self._record_link(result)
            if self._ssh_ok is False:
                self._emit_event(operation_id, "transport_error", "meta",
                                 {"error": self.ssh_error, "disconnected": previous is not False})
            elif previous is False:
                self._emit_event(operation_id, "transport_reconnected", "meta", {})
            self._emit_event(operation_id, "command_completed", "meta", {
                "returncode": result.returncode, "elapsed_s": time.monotonic() - started,
            })
            return {
                **self.status(), "operation": operation, "returncode": result.returncode,
                "stdout": result.stdout, "stderr": result.stderr,
                "uart": self._capture(*mark),
            }

    async def system_health(self, *, timeout: float = 10) -> dict:
        return await self.run("system_health", timeout=timeout)

    async def push_file(self, local_path, remote_path, *, timeout=600, operation_id=None):
        return await self._transfer("push", local_path, remote_path, timeout, operation_id)

    async def pull_file(self, remote_path, local_path, *, timeout=600, operation_id=None):
        return await self._transfer("pull", local_path, remote_path, timeout, operation_id)

    def _scp_target(self, path):
        host = f"[{self.alias}]" if ":" in self.alias else self.alias
        return f"{host}:{path}"

    async def _transfer(self, direction, local_path, remote, timeout, operation_id):
        _validate_timeout(timeout)
        op = operation_id or uuid4().hex
        local = Path(local_path).absolute()
        started = time.monotonic()
        info = {"direction": direction, "mode": self.transfer_mode, "remote_path": remote, "bytes": None}
        temp = local.parent / f".gnd-{uuid4().hex}"
        previous = self._ssh_ok
        try:
            async with asyncio.timeout(timeout), self._io_lock:
                if direction == "push":
                    with suppress(OSError):
                        info["bytes"] = local.stat().st_size
                self._emit_event(op, "file_transfer", "meta", info.copy())
                if direction == "push" and not local.is_file():
                    raise FileNotFoundError("local source must be a regular file")
                if self.transfer_mode == "nfs":
                    nfs = NfsFileTransfer(self.nfs_root)
                    args = (local, remote) if direction == "push" else (remote, local)
                    result = await finish_in_thread(getattr(nfs, direction), *args, operation_id=op,
                                                    deadline=started + timeout)
                    info.update(result)
                else:
                    path = self.remote_root / _remote_path(remote)
                    if path == self.remote_root or not path.is_relative_to(self.remote_root):
                        raise ValueError("remote path must be under remote_root")
                    await self._resolve()
                    if direction == "push":
                        await self._publish(local, path, timeout)
                    else:
                        local.parent.mkdir(parents=True, exist_ok=True)
                        result = await self.runner([*self._argv("scp"), "-B", "--",
                                                    self._scp_target(path), str(temp)], timeout=timeout)
                        if result.returncode == 255:
                            self._record_link(result)
                        _check(result, "SCP pull")
                        info["bytes"] = temp.stat().st_size
                        os.replace(temp, local)
                        self._record_link(result)
        except BaseException as exc:
            if direction == "pull":
                temp.unlink(missing_ok=True)
            self._emit_event(op, "transport_error", "meta", {
                **info, "elapsed_s": time.monotonic() - started, "error": str(exc) or type(exc).__name__,
                "disconnected": previous is not False and self._ssh_ok is False,
            })
            raise
        if previous is False and self._ssh_ok is True:
            self._emit_event(op, "transport_reconnected", "meta", {})
        info.update(atomic=True, elapsed_s=time.monotonic() - started,
                    destination=remote if direction == "push" else str(local))
        self._emit_event(op, "command_completed", "meta", info)
        return info

    async def deploy(
        self, local_path: Path, remote_path: str | None = None, *, timeout: float = 60,
    ) -> dict:
        _validate_timeout(timeout)
        local = local_path.absolute()
        if self.artifact_root is not None and not local.is_relative_to(self.artifact_root):
            raise ValueError("local artifact falls outside the configured artifact directory")
        local = local.resolve(strict=True)
        if not local.is_file() or (
            self.artifact_root is not None and not local.is_relative_to(self.artifact_root)
        ):
            raise ValueError("local artifact falls outside the configured artifact directory")
        destination = _remote_path(local.name if remote_path is None else remote_path)
        destination = self.remote_root / destination
        if destination == self.remote_root or not destination.is_relative_to(self.remote_root):
            raise ValueError("remote destination must be below the configured remote root")
        async with self._io_lock, asyncio.timeout(timeout):
            mark = self._uart_mark()
            await self._resolve()
            await self._publish(local, destination, timeout)
            return {**self.status(), "destination": destination.as_posix(), "uart": self._capture(*mark)}

    async def _publish(self, local, destination, timeout):
        parent = destination.parent.as_posix()
        staged = destination.parent / f".gnd-{uuid4().hex}"
        copied = False
        try:
            result = await self._execute(("mkdir", "-p", "-m", "700", "--", parent), timeout)
            self._record_link(result)
            _check(result, "remote mkdir")
            copied = True
            result = await self.runner([*self._argv("scp"), "-B", "--", str(local),
                                        self._scp_target(staged)], timeout=timeout)
            if result.returncode == 255:
                self._record_link(result)
            _check(result, "SCP")
            result = await self._execute(("mv", "-fT", "--", str(staged), str(destination)), timeout)
            self._record_link(result)
            _check(result, "remote publish")
        except BaseException:
            if copied:
                with suppress(OSError, RuntimeError, TimeoutError):
                    await self._execute(("rm", "-f", "--", str(staged)), min(timeout, 3))
            raise
