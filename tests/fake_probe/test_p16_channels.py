import asyncio
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from gnd.config import SSHConfig, BoardConfig, load_config
from gnd.daemon.agent_tools import AgentBench
from gnd.daemon.server import DiscoveryEndpoint
from gnd.daemon.session import BoardSession
from gnd.discovery import _ssh_bindings
from gnd.init import initialize_bench
from gnd.transport.ssh import SshAdapter


def test_no_uart_swd(tmp_path):
    cfg = load_config(initialize_bench("generic-elf-uart", tmp_path, "one") / "config.yaml")
    cfg = cfg.model_copy(update={"serial": None})
    probe = Mock(open_count=1)
    probe.read_memory_block8.return_value = [42]
    probe.flash.return_value = "fake"
    board = BoardSession(cfg, probe=probe)

    async def scenario():
        assert (await board.peek(0, 1))["hex"] == "2a"
        await board.reset("auto")
        assert (await board.flash(tmp_path / "external.elf"))["boot_state"] == "UNOBSERVED"
        assert board.status()["swd_verified"]
        state = AgentBench(board).status_summary("one")["interfaces"]["swd"]
        assert state["health"] == "ok" and state["last_verified_at"]
        await board.close()
    asyncio.run(scenario())


def test_ssh_only_and_jtag(tmp_path):
    cfg = load_config(initialize_bench("linux-soc-ssh", tmp_path, "one") / "config.yaml")
    cfg = cfg.model_copy(update={"serial": None, "boards": {"two": BoardConfig(recipe="jtag-generic")}})
    bench = AgentBench(DiscoveryEndpoint(cfg))

    async def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 2, "", "command failed")

    async def scenario():
        async with bench.device("one") as dev:
            dev.runner = run
        result = await bench.dispatch("interact_and_watch", dict(channel="ssh", command="uname"))
        assert result["returncode"] == 2
        boards = bench.status_summary()["boards"]
        assert boards["one"]["interfaces"]["ssh"]["link"] == "connected"
        assert boards["one"]["interfaces"]["uart"]["link"] == "not_configured"
        assert boards["two"]["interfaces"]["jtag"]["link"] == "unsupported"
        await bench.pool.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("direct", [True, False])
def test_targets_and_scp(direct, monkeypatch, tmp_path):
    cfg = SSHConfig(alias="lab", host="192.0.2.10" if direct else None,
                    user="tester" if direct else None, multiplex=False, port=2222 if direct else None)
    calls, events = [], []
    expected = "192.0.2.10" if direct else "192.0.2.11"
    def resolve(argv, **kw):
        assert "-G" in argv and argv[-1] == "lab"
        return subprocess.CompletedProcess(argv, 0, "hostname 192.0.2.11\nuser tester\nport 2222\n", "")
    monkeypatch.setattr(subprocess, "run", resolve)
    connect = Mock()
    monkeypatch.setattr("gnd.discovery.socket.create_connection", connect)
    row = _ssh_bindings({"one": BoardConfig(ssh=cfg)}, True)["one"]
    assert connect.call_args.args[0] == (expected, 2222)
    async def runner(argv, **kw):
        calls.append(argv)
        if argv[0] == "scp" and ":" in argv[-2] and argv[-2].startswith(("lab:", "192.")):
            Path(argv[-1]).write_bytes(b"data")
        return subprocess.CompletedProcess(argv, 0, "", "")
    async def scenario():
        adapter = SshAdapter.from_config(cfg, None, runner=runner, event_sink=lambda *a: events.append(a))
        await adapter.start()
        source = tmp_path / "source.bin"
        source.write_bytes(b"data")
        await adapter.push_file(source, "model.bin", operation_id="up")
        await adapter.pull_file("model.bin", tmp_path / "dest", operation_id="down")
        assert (tmp_path / "dest").read_bytes() == b"data"
        assert adapter.status()["effective_target"] == row["effective_target"]
        assert expected in str(row["effective_target"])
        for argv in calls:
            assert any(arg.startswith(expected if direct else "lab") for arg in argv)
            if direct:
                assert "Port=2222" in argv and "User=tester" in argv and "-F" in argv
        assert any("mv -fT" in argv[-1] for argv in calls)
        assert {op for op, kind, _, data in events if kind == "command_completed"
                and data["bytes"] == 4 and "elapsed_s" in data} == {"up", "down"}
        await adapter.close()
    asyncio.run(scenario())


def test_uart_without_ssh_or_probe(tmp_path, monkeypatch):
    from gnd.uart.client import UartClient

    cfg = load_config(initialize_bench("linux-soc-ssh", tmp_path, "one") / "config.yaml")
    cfg = cfg.model_copy(update={"ssh": None})
    bench = AgentBench(DiscoveryEndpoint(cfg))

    async def start(uart):
        uart.connection = object()
        uart.active_port = "FAKE"

    async def write(uart, data):
        import time
        assert uart.connection and data == b"ip addr\n"
        uart.completed_at = time.perf_counter()
        uart.ring.append(b"READY\n", uart.completed_at)
        uart.completed_cursor = uart.ring.cursor
        uart.line_changed.set()
        uart.changed.set()

    async def close(uart):
        uart.connection = None

    monkeypatch.setattr(UartClient, "start", start)
    monkeypatch.setattr(UartClient, "write", write)
    monkeypatch.setattr(UartClient, "close", close)

    async def scenario():
        result = await bench.dispatch("interact_and_watch",
                                      dict(channel="uart", command="ip addr", wait_pattern="READY"))
        assert result["matched"]
        assert bench.status_summary("one")["interfaces"]["uart"]["link"] == "connected"
        await bench.pool.close()
    asyncio.run(scenario())


def test_nfs_daemon_roundtrip(tmp_path):
    import json
    import socket
    from gnd.daemon.server import request, serve

    cfg = load_config(initialize_bench("linux-soc-ssh", tmp_path, "one") / "config.yaml")
    with socket.socket() as ipc, socket.socket() as mirror, socket.socket() as events:
        ports = {}
        for key, sock in zip(("http_port", "mirror_port", "event_port"), (ipc, mirror, events)):
            sock.bind(("127.0.0.1", 0))
            ports[key] = sock.getsockname()[1]
        cfg = cfg.model_copy(update={"runtime": cfg.runtime.model_copy(update=ports),
                                     "ssh": cfg.ssh.model_copy(update={"transfer_mode": "nfs",
                                                                       "nfs_root": tmp_path / "share"})})
    local = tmp_path / "local.bin"
    local.write_bytes(b"data")

    async def scenario():
        ready = asyncio.Event()
        daemon = asyncio.create_task(serve(cfg, ready=lambda _: ready.set()))
        try:
            await asyncio.wait_for(ready.wait(), 5)
            for route in ("push", "pull"):
                result = await asyncio.to_thread(request, cfg, route, local_path=str(local),
                                                 remote_path="model.bin", timeout_s=300)
                assert result["data"]["atomic"] and result["data"]["bytes"] == 4
                assert local.read_bytes() == b"data"
                if route == "push":
                    local.write_bytes(b"old")
            with pytest.raises(RuntimeError):
                await asyncio.to_thread(request, cfg, "pull", local_path=str(local),
                                        remote_path="missing.bin")
            assert local.read_bytes() == b"data"
            await asyncio.to_thread(request, cfg, "stop")
            await asyncio.wait_for(daemon, 5)
        finally:
            daemon.cancel()
            await asyncio.gather(daemon, return_exceptions=True)
    asyncio.run(scenario())
    rows = [json.loads(line) for file in (cfg.state_dir / "events").glob("one-*.jsonl")
            for line in file.read_text(encoding="utf8").splitlines()]
    assert [row["event_type"] for row in rows] == ["file_transfer", "command_completed"] * 2 + [
        "file_transfer", "transport_error"]


def test_scp_pull_error_preserves_local(tmp_path):
    async def fail(argv, **kwargs):
        Path(argv[-1]).write_bytes(b"partial")
        return subprocess.CompletedProcess(argv, 1, "", "copy failed")

    async def scenario():
        local = tmp_path / "result.bin"
        local.write_bytes(b"old")
        adapter = SshAdapter.from_config(SSHConfig(host="192.0.2.10", multiplex=False), runner=fail)
        await adapter.start()
        with pytest.raises(RuntimeError):
            await adapter.pull_file("result.bin", local)
        assert local.read_bytes() == b"old"
        assert not list(tmp_path.glob(".gnd-*"))
        await adapter.close()
    asyncio.run(scenario())


def test_inspect_and_ssh_ignore_missing_optional_uart(tmp_path, monkeypatch):
    from gnd.hygiene import clean_payload

    cfg = load_config(initialize_bench("linux-soc-ssh", tmp_path, "one") / "config.yaml")
    cfg = cfg.model_copy(update={"ssh": cfg.ssh.model_copy(update={"multiplex": False})})
    bench = AgentBench(DiscoveryEndpoint(cfg))
    topology = {"boards": {"one": {"serial_status": "missing", "tools": {"ssh": {"available": True}}}},
                "extra": "x" * 10000}
    monkeypatch.setattr("gnd.daemon.agent_tools.scan", lambda *a, **kw: topology)
    codes = iter([255, 0])

    async def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, next(codes), "", "unreachable")

    async def scenario():
        inspected = await bench.inspect()
        assert inspected["gate"]["ok"]
        compact = clean_payload(inspected, tmp_path)
        assert compact["snapshot"]["interfaces"] == bench.status_summary("one")["interfaces"]
        assert compact["gate"]["recipe"] == cfg.recipe
        async with bench.device("one", {"ssh"}) as dev:
            dev.runner = run
        for link in ("error", "connected"):
            await bench.dispatch("interact_and_watch", dict(channel="ssh", command="uname"))
            assert bench.status_summary("one")["interfaces"]["ssh"]["link"] == link
        stats = bench.events.metrics("one")
        assert stats["disconnects"] == stats["reconnects"] == 1
        await bench.pool.close()

    asyncio.run(scenario())


def test_uart_only_lease_does_not_open_until_claimed(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from gnd.uart.client import UartClient

    cfg = load_config(initialize_bench("linux-soc-uart", tmp_path, "one") / "config.yaml")
    bench = AgentBench(DiscoveryEndpoint(cfg))
    start = AsyncMock()
    monkeypatch.setattr(UartClient, "start", start)

    async def scenario():
        async with bench.device("one") as device:
            await device.release_uart()
        start.assert_not_called()
        await bench.pool.close()

    asyncio.run(scenario())


def test_ssh_only_deploy(tmp_path, monkeypatch):
    cfg = load_config(initialize_bench("linux-soc-ssh", tmp_path, "one") / "config.yaml")
    source = tmp_path / "demo.c"
    source.write_text("int main(void) {return 0;}")
    ssh = cfg.ssh.model_copy(update={"cross_compiler": source, "multiplex": False})
    cfg = cfg.model_copy(update={"ssh": ssh, "serial": None})
    bench = AgentBench(DiscoveryEndpoint(cfg))
    commands = []

    async def build(compiler, source, artifact, timeout):
        assert timeout == 300
        artifact.parent.mkdir(parents=True)
        artifact.write_bytes(b"demo")

    async def runner(argv, **kwargs):
        commands.append(argv)
        assert kwargs["timeout"] == 300
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr("gnd.daemon.agent_tools.cross_build", build)

    async def scenario():
        async with bench.device("one", {"ssh"}) as dev:
            dev.runner = runner
        result = await bench.dispatch("build_and_deploy", dict(source_dir="demo.c", timeout_s=300))
        assert result["destination"].endswith("/demo") and result["uart"] is None
        assert [argv[0] for argv in commands] == ["ssh", "scp", "ssh"]
        await bench.pool.close()

    asyncio.run(scenario())
