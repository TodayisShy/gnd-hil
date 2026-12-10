import asyncio
import os
import subprocess
import sys
import time
from collections import deque
from pathlib import Path

import pytest

from gnd.config import SerialConfig
from gnd.transport.jtag import JtagAdapter
from gnd.transport.pool import TransportPool
from gnd.transport.recovery import RecoveryController
from gnd.transport.ssh import SshAdapter, cross_build, run_process
from gnd.uart.client import ByteRing, UartClient


class FakeUart:
    def __init__(self, capacity=65536):
        self.ring = ByteRing(capacity)
        self.disconnections = 0
        self.connection = None
        self.calls = []

    async def start(self):
        self.connection = object()
        self.calls.append("start")

    async def close(self):
        self.connection = None
        self.calls.append("close")

    def receive(self, data):
        assert self.connection is not None
        self.ring.append(data, 0)


class FakeSSH:
    def __init__(self, uart):
        self.uart = uart
        self.calls = []
        self.online = True
        self.copy_succeeds = True

    async def __call__(self, argv, *, timeout, cwd=None, detach=False):
        self.calls.append(tuple(argv))
        assert self.uart.connection is not None
        command = argv[-1]
        if "-MNf" in argv:
            assert detach
        if command == "uname -sr":
            await asyncio.sleep(0)
            self.uart.receive(b"Starting kernel ...\r\nLinux version 6.6.\r\n")
            await asyncio.sleep(0)
            self.uart.receive(b"root@lab-board:~# ")
            return subprocess.CompletedProcess(argv, 0, "Linux 6.6\n", "")
        if (command == "uptime" or "/proc/meminfo" in command) and not self.online:
            self.uart.receive(b"Kernel panic - not syncing: Fatal exception\r\n")
            return subprocess.CompletedProcess(argv, 255, "", "Connection closed")
        if argv[0] == "scp" and not self.copy_succeeds:
            return subprocess.CompletedProcess(argv, 1, "", "Copy refused")
        return subprocess.CompletedProcess(argv, 0, "", "")


def test_ssh_master_uses_alias_and_aligns_uart_to_its_operation():
    async def scenario():
        uart = FakeUart()
        ssh = FakeSSH(uart)
        adapter = SshAdapter("lab-board", uart, runner=ssh, multiplex=True)
        await adapter.start()
        try:
            uart.receive(b"old pre-command line\r\n")
            command_cursor = uart.ring.cursor
            result = await adapter.run("uname")
            assert result["stdout"] == "Linux 6.6\n"
            assert result["uart"]["start_cursor"] == command_cursor
            assert result["uart"]["end_cursor"] == uart.ring.cursor
            assert "old pre-command" not in result["uart"]["text"]
            assert "Starting kernel" in result["uart"]["text"]
            assert result["uart"]["boot_state"] == "linux_shell"
            assert adapter.status()["boot_state"] == "linux_shell"
            assert "-MNf" in ssh.calls[0]
            assert "StrictHostKeyChecking=yes" in ssh.calls[1]
            assert "ForwardAgent=no" in ssh.calls[1]
            assert ssh.calls[1][-2:] == ("lab-board", "uname -sr")
            assert next(arg for arg in ssh.calls[0] if arg.startswith("ControlPath=")) in ssh.calls[1]
            previous = len(ssh.calls)
            with pytest.raises(ValueError, match="unsupported"):
                await adapter.run("uname; reboot")
            assert len(ssh.calls) == previous
            ssh.online = False
            second = await adapter.system_health()
            assert second["ssh_ok"] is False
            assert "/proc/meminfo" in ssh.calls[-1][-1] and "dmesg" in ssh.calls[-1][-1]
            assert second["boot_state"] == "kernel_panic"
            uart.receive(b"U-Boot 2024.01\r\n=> ")
            assert adapter.status()["boot_state"] == "u_boot"
        finally:
            await adapter.close()
        assert ssh.calls[-1][-3:] == ("-O", "exit", "lab-board")
        assert uart.calls == ["start", "close"]

    asyncio.run(scenario())


@pytest.mark.parametrize("alias", ["-F", "root@lab-board", "lab-board;reboot", "192.0.2.23", "lab.example"])
def test_ssh_rejects_connection_targets_outside_alias_grammar(alias):
    with pytest.raises(ValueError, match="alias"):
        SshAdapter(alias, FakeUart())


def test_ssh_no_multiplex_mode_and_atomic_scp_destination(tmp_path):
    async def scenario():
        source = tmp_path / "demo.bin"
        source.write_bytes(b"test")
        uart = FakeUart()
        ssh = FakeSSH(uart)
        known_hosts = tmp_path / "lab known hosts"
        adapter = SshAdapter(
            "lab-board", uart, runner=ssh, multiplex=False,
            known_hosts=known_hosts, remote_root="/home/lab/artifacts",
            artifact_root=tmp_path,
        )
        await adapter.start()
        try:
            assert not ssh.calls
            assert adapter.status()["multiplex"] is False
            for bad_path in ("../other.bin", "/etc/demo.bin", "name;reboot", "."):
                with pytest.raises(ValueError, match="remote"):
                    await adapter.deploy(source, bad_path)
            assert not ssh.calls
            result = await adapter.deploy(source, "out/demo.bin")
            assert result["destination"] == "/home/lab/artifacts/out/demo.bin"
            scp = next(argv for argv in ssh.calls if argv[0] == "scp")
            assert "ControlMaster=no" in scp
            assert "ControlPath=none" in scp
            assert "StrictHostKeyChecking=yes" in scp
            assert f'UserKnownHostsFile="{known_hosts.as_posix()}"' in scp
            assert scp[-2] == os.fspath(source)
            prefix = "lab-board:/home/lab/artifacts/out/.gnd-"
            assert scp[-1].startswith(prefix)
            assert ssh.calls[-1][-1].startswith("mv -fT -- /home/lab/artifacts/out/.gnd-")
            assert ssh.calls[-1][-1].endswith(" /home/lab/artifacts/out/demo.bin")

            ssh.copy_succeeds = False
            before = len(ssh.calls)
            with pytest.raises(RuntimeError, match="Copy refused"):
                await adapter.deploy(source, "out/demo.bin")
            failed_copy = ssh.calls[before:]
            assert failed_copy[-1][-1].startswith("rm -f -- /home/lab/artifacts/out/.gnd-")
            assert not any(argv[-1].startswith("mv ") for argv in failed_copy)
        finally:
            await adapter.close()

    asyncio.run(scenario())


def test_ssh_uart_evidence_does_not_reuse_a_previous_connection():
    async def scenario():
        uart = FakeUart()

        async def disconnect_during_command(argv, **_):
            uart.receive(b"Kernel panic - not syncing\n")
            uart.disconnections += 1
            uart.connection = None
            return subprocess.CompletedProcess(argv, 0, "", "")

        adapter = SshAdapter("lab", uart, runner=disconnect_during_command, multiplex=False)
        await adapter.start()
        try:
            result = await adapter.run("uptime")
            assert result["uart"]["complete"] is False
            assert result["uart"]["text"] == ""
            assert result["uart"]["boot_state"] == "unknown"
        finally:
            await adapter.close()

    asyncio.run(scenario())


def test_ssh_reports_incomplete_uart_for_operation_started_while_disconnected():
    async def scenario():
        uart = FakeUart()

        async def resume_during_command(argv, **_):
            uart.connection = object()
            uart.receive(b"root@lab:~# ")
            return subprocess.CompletedProcess(argv, 0, "", "")

        adapter = SshAdapter("lab", uart, runner=resume_during_command, multiplex=False)
        await adapter.start()
        try:
            uart.disconnections += 1
            uart.connection = None
            result = await adapter.run("uptime")
            assert result["uart"]["complete"] is False
            assert result["uart"]["boot_state"] == "linux_shell"
            assert result["boot_state"] == "linux_shell"
        finally:
            await adapter.close()

    asyncio.run(scenario())


def test_ssh_reads_uart_boot_markers_received_after_reconnect_before_status():
    class Port:
        in_waiting = 0

        def __init__(self, *reads):
            self.reads = deque(reads)

        def read(self, size):
            if not self.reads:
                time.sleep(0.01)
                return b""
            value = self.reads.popleft()
            if isinstance(value, OSError):
                raise value
            return value

        def close(self):
            pass

    async def scenario():
        previous = b"Kernel panic - not syncing\n"
        boot = b"U-Boot 2024.01\r\n=> "
        ports = iter((Port(previous, OSError("connection lost")), Port(boot)))
        uart = UartClient(
            SerialConfig(port="COM12", timeout_s=0.01, baudrate=115200),
            factory=lambda *args, **kwargs: next(ports),
        )
        adapter = SshAdapter("lab", uart, multiplex=False)
        await adapter.start()
        try:
            async with asyncio.timeout(2):
                while uart.ring.cursor < len(previous + boot):
                    uart.changed.clear()
                    await uart.changed.wait()
            status = adapter.status()
            assert status["uart_disconnections"] == 1
            assert status["boot_state"] == "u_boot"
        finally:
            await adapter.close()

    asyncio.run(scenario())


def test_uart_rechecks_binding_before_reopening_after_disconnect():
    original = b"normal"
    replacement = b"bound adapter moved"
    opened = []
    port = "COM11"

    class Connection:
        in_waiting = 0

        def __init__(self, chosen):
            self.reads = deque([original, OSError("unplug")] if chosen == "COM11" else [replacement])

        def read(self, _size):
            if not self.reads:
                time.sleep(0.01)
                return b""
            value = self.reads.popleft()
            if isinstance(value, OSError):
                raise value
            return value

        def close(self):
            pass

    def factory(chosen, *_args, **_kwargs):
        opened.append(chosen)
        return Connection(chosen)

    async def scenario():
        nonlocal port
        uart = UartClient(
            SerialConfig(port="COM11", timeout_s=0.01, baudrate=115200),
            factory=factory, port_resolver=lambda: port,
        )
        await uart.start()
        port = None
        try:
            async with asyncio.timeout(2):
                while not uart.disconnections:
                    await asyncio.sleep(0.005)
                await asyncio.sleep(0.25)
                assert opened == ["COM11"]
                port = "COM12"
                while uart.ring.cursor < len(original + replacement):
                    await asyncio.sleep(0.005)
            assert opened == ["COM11", "COM12"]
            assert uart.active_port == "COM12"
        finally:
            await uart.close()

    asyncio.run(scenario())


def test_cross_build_uses_local_compiler_argv_with_space_in_paths(tmp_path):
    async def scenario():
        source_dir = tmp_path / "linux project"
        source_dir.mkdir()
        source = source_dir / "test file.c"
        source.write_text("int main(void) {return 0;}", encoding="ascii")
        artifact = tmp_path / "build output" / "app"
        compiler = tmp_path / "tool chain" / "aarch64-linux-gnu-gcc"

        async def compile_source(argv, *, timeout, cwd):
            assert cwd == source_dir
            assert argv == [str(compiler), "-O2", "-o", argv[3], str(source)]
            assert Path(argv[3]).is_relative_to(artifact.parent)
            assert Path(argv[3]) != artifact
            Path(argv[3]).write_bytes(b"compiled")
            return subprocess.CompletedProcess(argv, 0, "", "")

        assert await cross_build(compiler, source, artifact, runner=compile_source) == artifact
        assert artifact.read_bytes() == b"compiled"

    asyncio.run(scenario())


def test_process_runner_preserves_argument_boundaries_and_times_out(tmp_path):
    async def scenario():
        result = await run_process(
            [sys.executable, "-c", "import sys; print(sys.argv[1])", "argument with spaces"],
            timeout=5, cwd=tmp_path,
        )
        assert result.stdout.strip() == "argument with spaces"
        with pytest.raises(TimeoutError):
            await run_process([sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.1)

    asyncio.run(scenario())


def test_process_runner_streams_windows_safe_pipe_chunks(tmp_path):
    async def scenario():
        chunks = []
        result = await run_process(
            [sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr)"],
            timeout=5, cwd=tmp_path, stream_sink=lambda direction, chunk: chunks.append((direction, chunk)),
        )
        assert result.stdout.strip() == "out"
        assert result.stderr.strip() == "err"
        assert {direction for direction, _ in chunks} == {"stdout", "stderr"}

    asyncio.run(scenario())


def test_ssh_streams_stdout_and_stderr_chunks_before_completion():
    async def scenario():
        uart = FakeUart()
        events = []

        async def runner(argv, *, timeout, cwd=None, detach=False, stream_sink=None):
            assert stream_sink is not None
            stream_sink("stdout", b"part-1")
            await asyncio.sleep(0)
            stream_sink("stderr", b"warning")
            stream_sink("stdout", b"part-2")
            return subprocess.CompletedProcess(argv, 0, "part-1part-2", "warning")

        def event_sink(operation_id, event_type, direction, data):
            events.append((operation_id, event_type, direction, data))

        adapter = SshAdapter("lab-board", uart, runner=runner, multiplex=False,
                             event_sink=event_sink)
        await adapter.start()
        try:
            result = await adapter.run("uname", operation_id="op-01")
        finally:
            await adapter.close()

        assert result["stdout"] == "part-1part-2"
        assert result["stderr"] == "warning"
        assert [event[1] for event in events] == [
            "ssh_operation", "ssh_stdout", "ssh_stderr", "ssh_stdout", "command_completed",
        ]
        assert all(event[0] == "op-01" for event in events)

    asyncio.run(scenario())


def test_pool_keeps_same_board_exclusive_without_blocking_other_boards():
    async def scenario():
        left, right = FakeUart(), FakeUart()
        pool = TransportPool({"left": lambda: left, "right": lambda: right})
        entered = asyncio.Event()

        async def same_board():
            async with pool.lease("left") as session:
                assert session is left
                entered.set()

        async with pool.lease("left") as session:
            assert session is left
            same = asyncio.create_task(same_board())
            await asyncio.sleep(0)
            assert not entered.is_set()
            async with pool.lease("right") as other:
                assert other is right
        await same
        assert entered.is_set()
        await pool.close()
        assert left.calls == right.calls == ["start", "close"]
        with pytest.raises(RuntimeError, match="closed"):
            async with pool.lease("left"):
                pytest.fail("closed pool granted a lease")

    asyncio.run(scenario())


def test_pool_shutdown_waits_for_lease_and_rejects_waiters():
    async def scenario():
        uart = FakeUart()
        pool = TransportPool({"board": lambda: uart})

        async def queued():
            with pytest.raises(RuntimeError, match="closed"):
                async with pool.lease("board"):
                    pytest.fail("closing pool granted a lease")

        async with pool.lease("board"):
            waiter = asyncio.create_task(queued())
            await asyncio.sleep(0)
            shutdown = asyncio.create_task(pool.close())
            await asyncio.sleep(0)
            assert not shutdown.done()
            assert uart.connection is not None
        await asyncio.gather(waiter, shutdown)
        assert uart.calls == ["start", "close"]

    asyncio.run(scenario())


def test_recovery_uses_exact_level_with_explicit_power_confirmation():
    class Probe:
        def __init__(self, calls):
            self.calls = calls

        def open(self):
            self.calls.append("open")

        def close(self):
            self.calls.append("close")

        def sysresetreq(self):
            self.calls.append("l1")

        def connect_under_reset(self):
            self.calls.append("l2")

    class Power:
        async def power_cycle(self):
            calls.append("l3")

    calls = []

    async def scenario():
        uart = FakeUart()
        await uart.start()
        uart.receive(b"previous log\n")
        adapter = JtagAdapter(Probe(calls))
        await adapter.start()
        try:
            recovery = RecoveryController(adapter, uart, power=Power())
            with pytest.raises(PermissionError, match="confirmation"):
                await recovery.recover("L3")
            with pytest.raises(PermissionError, match="confirmation"):
                await recovery.recover("L3", confirm="yes")
            assert calls == ["open"]
            result = await recovery.recover("L1")
            assert result["boot_cursor"] == uart.ring.cursor
            assert result["level"] == "L1"
            assert calls == ["open", "l1"]
            await recovery.recover("L2")
            await recovery.recover("L3", confirm=True)
            assert calls == ["open", "l1", "l2", "l3"]
        finally:
            await adapter.close()
            await uart.close()
        assert calls[-1] == "close"

    asyncio.run(scenario())
