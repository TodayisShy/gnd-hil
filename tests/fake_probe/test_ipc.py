import asyncio
import json
import shutil
import socket
import threading
from pathlib import Path
import pytest

from gnd.config import load_config
from gnd.daemon.server import DiscoveryEndpoint, connected_request, request, serve
from gnd.timing import Recorder
from gnd.uart.client import Mirror

ROOT = Path(__file__).resolve().parents[2]


def test_event_watch_iter_events_uses_bearer_and_surfaces_401(tmp_path):
    from gnd.daemon.watch import iter_events

    cfg = load_config(ROOT / "config.example.yaml")
    cfg._root = tmp_path
    with socket.socket() as ipc, socket.socket() as mirror, socket.socket() as events:
        ipc.bind(("127.0.0.1", 0))
        mirror.bind(("127.0.0.1", 0))
        events.bind(("127.0.0.1", 0))
        cfg = cfg.model_copy(update={"runtime": cfg.runtime.model_copy(update={
            "http_port": ipc.getsockname()[1], "mirror_port": mirror.getsockname()[1],
            "event_port": events.getsockname()[1],
        })})

    class Fixture:
        def __init__(self):
            self.config = cfg
            self.id = "watch-session"
            self.uart = type("Uart", (), {"mirror": Mirror(), "connection": None})()
            self.recorder = Recorder(tmp_path / "events.jsonl", self.id)

        async def start(self):
            pass

        async def close(self):
            pass

        def status(self):
            return {"session_id": self.id, "uart_connected": False}

        async def release_uart(self):
            return self.status()

    async def scenario():
        fixture = Fixture()
        ready = asyncio.Event()
        daemon = asyncio.create_task(serve(cfg, board=fixture, ready=lambda _: ready.set()))
        try:
            await asyncio.wait_for(ready.wait(), 3)
            token = (cfg.state_dir / f"ipc-{cfg.runtime.http_port}.token").read_text(encoding="ascii").strip()
            stream = iter_events("127.0.0.1", cfg.runtime.event_port, token, board_id=cfg.board)
            pending = asyncio.create_task(asyncio.to_thread(next, stream))
            await asyncio.sleep(0.05)
            for _ in range(3):
                status = (await asyncio.to_thread(request, cfg, "status"))["data"]
                assert status["events"]["sequence"] == 0
            await asyncio.to_thread(request, cfg, "release_uart")
            event = await asyncio.wait_for(pending, 2)
            assert event["event_type"] == "agent_request"
            with pytest.raises(PermissionError):
                await asyncio.to_thread(lambda: next(iter_events(
                    "127.0.0.1", cfg.runtime.event_port, "wrong-token", board_id=cfg.board)))
            await asyncio.to_thread(request, cfg, "stop")
            await asyncio.wait_for(daemon, 3)
        finally:
            daemon.cancel()
            await asyncio.gather(daemon, return_exceptions=True)

    asyncio.run(scenario())


def test_http_service_status_and_stop(tmp_path):
    class Fixture:
        def __init__(self):
            self.uart = type("Uart", (), {"mirror": Mirror(), "connection": None})()
            self.config = cfg
            self.recorder = Recorder(tmp_path / "events.jsonl", "test-session")
            self.clients = 0

        async def start(self):
            self.clients += 1
            self.uart.connection = object()

        async def close(self):
            self.clients -= 1
            self.uart.connection = None

        def status(self):
            return {"session_id": "test-session", "clients": self.clients,
                    "uart_connected": self.uart.connection is not None,
                    "uart_port": "FAKE-COM"}

    shutil.copyfile(ROOT / "config.yaml", tmp_path / "config.yaml")
    cfg = load_config(tmp_path / "config.yaml")
    with socket.socket() as ipc, socket.socket() as mirror, socket.socket() as events:
        ipc.bind(("127.0.0.1", 0))
        mirror.bind(("127.0.0.1", 0))
        events.bind(("127.0.0.1", 0))
        cfg = cfg.model_copy(update={"runtime": cfg.runtime.model_copy(update={
            "http_port": ipc.getsockname()[1], "mirror_port": mirror.getsockname()[1],
            "event_port": events.getsockname()[1],
        })})
    fixture = Fixture()

    async def scenario():
        ready = asyncio.Event()
        daemon = asyncio.create_task(serve(cfg, board=fixture, ready=lambda _: ready.set()))
        try:
            await asyncio.wait_for(ready.wait(), 3)
            first = await asyncio.to_thread(request, cfg, "status")
            second = await asyncio.to_thread(request, cfg, "status")
            assert first["data"]["session_id"] == second["data"]["session_id"] == "test-session"
            assert first["data"]["clients"] == second["data"]["clients"] == 1
            assert first["data"]["uart_connected"] is True
            assert first["data"]["events"]["observers"] == 0
            assert first["operation"]["tool_call_id"] != second["operation"]["tool_call_id"]
            await asyncio.to_thread(request, cfg, "stop")
            await asyncio.wait_for(daemon, 3)
            assert fixture.clients == 0
            persisted = json.loads((cfg.state_dir / "daemon-status.json").read_text(encoding="utf-8"))
            assert persisted["uart_status"] == "released"
            assert persisted["uart_port"] == "FAKE-COM"
        finally:
            daemon.cancel()
            await asyncio.gather(daemon, return_exceptions=True)

    asyncio.run(scenario())


def test_disconnected_client_cannot_run_queued_operation():
    async def scenario():
        reader = asyncio.StreamReader()
        lock = asyncio.Lock()
        await lock.acquire()
        executed = []

        async def queued():
            async with lock:
                executed.append(True)

        pending = asyncio.create_task(connected_request(reader, queued()))
        await asyncio.sleep(0)
        reader.feed_eof()
        try:
            await asyncio.wait_for(pending, 1)
        except ConnectionError:
            pass
        else:
            raise AssertionError("client disconnect must cancel the operation")
        lock.release()
        assert executed == []

    asyncio.run(scenario())






def test_linux_status_tracks_fake_uart_release_and_reacquire(tmp_path, monkeypatch):
    shutil.copyfile(ROOT / "config.yaml", tmp_path / "config.yaml")
    source = load_config(tmp_path / "config.yaml")
    values = source.model_dump()
    values.update({"recipe": "linux-soc-uart", "probe": None, "toolchain": None, "ssh": None})
    cfg = type(source).model_validate(values)
    cfg._root = tmp_path
    cfg._config_path = tmp_path / "config.yaml"

    class FakeTransport:
        def __init__(self):
            self.connected = False
            self.port = "FAKE-UART"
            self.last_error = None
            self.release_started = threading.Event()
            self.release_gate = threading.Event()

        async def start(self):
            self.connected = True

        async def close(self):
            self.connected = False

        async def release_uart(self):
            self.release_started.set()
            await asyncio.to_thread(self.release_gate.wait, 3)
            await self.close()
            return self.status()

        async def acquire_uart(self):
            await self.start()
            return self.status()

        def status(self):
            return {"uart_connected": self.connected, "uart_port": self.port,
                    "last_error": self.last_error}

    fake = FakeTransport()
    monkeypatch.setattr("gnd.daemon.agent_tools.AgentBench._make_transport", lambda self, board_id: fake)
    endpoint = DiscoveryEndpoint(cfg)

    with socket.socket() as ipc, socket.socket() as mirror, socket.socket() as events:
        ipc.bind(("127.0.0.1", 0))
        mirror.bind(("127.0.0.1", 0))
        events.bind(("127.0.0.1", 0))
        cfg = cfg.model_copy(update={"runtime": cfg.runtime.model_copy(update={
            "http_port": ipc.getsockname()[1], "mirror_port": mirror.getsockname()[1],
            "event_port": events.getsockname()[1],
        })})
        endpoint.config = cfg

    async def scenario():
        ready = asyncio.Event()
        daemon = asyncio.create_task(serve(cfg, board=endpoint, ready=lambda _: ready.set()))
        try:
            await asyncio.wait_for(ready.wait(), 3)
            initial = (await asyncio.to_thread(request, cfg, "status"))["data"]
            assert initial["boards"][cfg.board]["status"] != "released"
            assert initial["boards"][cfg.board]["interfaces"]["uart"]["lease"] == "idle"
            release = asyncio.create_task(asyncio.to_thread(
                request, cfg, "release_uart", board_id=cfg.board))
            assert await asyncio.to_thread(fake.release_started.wait, 3)
            inflight = (await asyncio.to_thread(request, cfg, "status"))["data"]
            assert inflight["boards"][cfg.board]["lease_holder"].startswith("release_uart:")
            fake.release_gate.set()
            await release
            released = (await asyncio.to_thread(request, cfg, "status"))["data"]
            assert released["boards"][cfg.board]["status"] == "released"
            assert released["boards"][cfg.board]["port"] == "FAKE-UART"
            await asyncio.to_thread(request, cfg, "acquire_uart", board_id=cfg.board)
            connected = (await asyncio.to_thread(request, cfg, "status"))["data"]
            assert connected["boards"][cfg.board]["status"] == "connected"
            assert connected["boards"][cfg.board]["port"] == "FAKE-UART"
            assert connected["boards"][cfg.board]["interfaces"]["uart"]["link"] == "connected"
            for _ in range(50):
                state = json.loads((cfg.state_dir / "daemon-status.json").read_text(encoding="utf8"))
                if state["uart_connected"]:
                    break
                await asyncio.sleep(0.02)
            assert state["uart_connected"] and state["status"] == "running"
            await asyncio.to_thread(request, cfg, "stop")
            await asyncio.wait_for(daemon, 3)
            persisted = json.loads((cfg.state_dir / "daemon-status.json").read_text(encoding="utf-8"))
            assert persisted["summary"]["boards"][cfg.board]["status"] == "released"
        finally:
            daemon.cancel()
            await asyncio.gather(daemon, return_exceptions=True)

    asyncio.run(scenario())
