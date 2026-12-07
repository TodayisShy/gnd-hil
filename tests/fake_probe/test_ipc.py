import asyncio
import shutil
import socket
from pathlib import Path

from gnd.config import load_config
from gnd.daemon.server import connected_request, request, serve
from gnd.harbor.timing import Recorder
from gnd.uart.client import Mirror

ROOT = Path(__file__).resolve().parents[2]


def test_http_service_status_and_stop(tmp_path):
    class Fixture:
        def __init__(self):
            self.uart = type("Uart", (), {"mirror": Mirror()})()
            self.config = cfg
            self.recorder = Recorder(tmp_path / "events.jsonl", "test-session")
            self.clients = 0

        async def start(self):
            self.clients += 1

        async def close(self):
            self.clients -= 1

        def status(self):
            return {"session_id": "test-session", "clients": self.clients}

    shutil.copyfile(ROOT / "config.yaml", tmp_path / "config.yaml")
    cfg = load_config(tmp_path / "config.yaml")
    with socket.socket() as ipc, socket.socket() as mirror:
        ipc.bind(("127.0.0.1", 0))
        mirror.bind(("127.0.0.1", 0))
        cfg = cfg.model_copy(update={"runtime": cfg.runtime.model_copy(update={
            "http_port": ipc.getsockname()[1], "mirror_port": mirror.getsockname()[1],
        })})
    fixture = Fixture()

    async def scenario():
        ready = asyncio.Event()
        daemon = asyncio.create_task(serve(cfg, board=fixture, ready=lambda _: ready.set()))
        try:
            await asyncio.wait_for(ready.wait(), 3)
            first = await asyncio.to_thread(request, cfg, "status")
            second = await asyncio.to_thread(request, cfg, "status")
            assert first["data"] == second["data"] == {"session_id": "test-session", "clients": 1}
            assert first["operation"]["tool_call_id"] != second["operation"]["tool_call_id"]
            await asyncio.to_thread(request, cfg, "stop")
            await asyncio.wait_for(daemon, 3)
            assert fixture.clients == 0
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
