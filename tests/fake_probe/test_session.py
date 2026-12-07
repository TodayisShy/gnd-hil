import asyncio
from pathlib import Path

import pytest

from gnd.config import load_config
from gnd.daemon.locks import HardwareLease
from gnd.daemon.session import BoardSession
from gnd.uart.client import ByteRing, Mirror
from gnd.uart.protocol import PC13Protocol


def test_cursor_and_text():
    ring = ByteRing(64)
    mark = ring.cursor
    ring.append(b"![BO!OT_OK] STM32H743_PC13_READY\n", 1.0)
    protocol = PC13Protocol()
    data = ring.since(mark)
    assert protocol.boot.search(protocol.text(data))
    assert len(protocol.pulses(data)) == 2
    assert ring.since(ring.cursor) == []
    ring.append(b"x" * 64, 2.0)
    with pytest.raises(ValueError):
        ring.since(mark)


def test_writer_waits_and_no_reader_overtakes():
    async def scenario():
        lease = HardwareLease()
        order = []

        async def use(manager, label):
            async with manager():
                order.append(label)

        async with lease.read():
            write = asyncio.create_task(use(lease.write, "writer"))
            await asyncio.sleep(0)
            read = asyncio.create_task(use(lease.read, "reader"))
            await asyncio.sleep(0)
            assert order == []
        await asyncio.gather(write, read)
        assert order == ["writer", "reader"]

    asyncio.run(scenario())


def test_board_owns_one_probe_and_captures_boot_after_write(tmp_path):
    class FakeUart:
        def __init__(self):
            self.ring = ByteRing()
            self.connection = None
            self.disconnections = 0
            self.last_mark = None

        async def start(self):
            self.connection = object()
            self.ring.append(b"[BOOT_OK] STM32H743_PC13_READY\n", 0)

        async def close(self):
            self.connection = None

        async def wait(self, cursor, pattern, protocol, _timeout, _generation):
            self.last_mark = cursor
            return pattern.search(protocol.text(self.ring.since(cursor))).group().decode().strip()

    class FakeProbe:
        open_count = 0

        def open(self):
            self.open_count += 1

        def close(self):
            pass

        def flash(self, _elf):
            assert uart.connection is not None
            uart.ring.append(b"![BOOT_OK] STM32H743_PC13_READY\n", 1)
            return "fake"

        def read32(self, address):
            return address & 0xFF

    cfg = load_config(Path(__file__).resolve().parents[2] / "config.yaml")
    uart = FakeUart()
    probe = FakeProbe()

    async def scenario():
        board = BoardSession(cfg, probe=probe, uart=uart)
        await board.start()
        initial = uart.ring.cursor
        try:
            flashed = await board.flash(tmp_path / "app.elf")
            snapshot = await board.registers()
            assert flashed["session_id"] == snapshot["session_id"]
            assert flashed["boot_cursor"] == uart.last_mark == initial
            assert flashed["boot"].startswith("[BOOT_OK]")
            assert probe.open_count == 1
        finally:
            await board.close()

    asyncio.run(scenario())


def test_transient_health_read_preserves_probe_session():
    class Probe:
        fail_read = True

        def read32(self, address):
            assert address == 0xE000ED00
            if self.fail_read:
                raise OSError("transient SWD error")
            return 0x411FC271

        def close(self):
            raise AssertionError("health checks must preserve the probe session")

    async def scenario():
        cfg = load_config(Path(__file__).resolve().parents[2] / "config.yaml")
        probe = Probe()
        board = BoardSession(cfg, probe=probe, uart=object())
        board.connected = True
        assert await board.probe_healthy() is False
        probe.fail_read = False
        assert await board.probe_healthy() is True

    asyncio.run(scenario())


def test_command_ack_is_exact_and_ignores_pulses():
    ring = ByteRing()
    protocol = PC13Protocol()
    _, ack = protocol.request(1)
    ring.append(b"OK HZ=10\n", 1)
    assert ack.search(protocol.text(ring.since(0))) is None
    mark = ring.cursor
    ring.append(b"O!K HZ=1\n", 2)
    assert ack.search(protocol.text(ring.since(mark)))


def test_tcp_mirror_does_not_echo_input():
    async def scenario():
        mirror = Mirror()
        server = await asyncio.start_server(mirror.handle, "127.0.0.1", 0)
        async with server:
            reader, writer = await asyncio.open_connection(*server.sockets[0].getsockname())
            writer.write(b"injected")
            await writer.drain()
            await asyncio.sleep(0.02)
            mirror.publish(b"board-only")
            assert await asyncio.wait_for(reader.readexactly(10), 1) == b"board-only"
            writer.close()
            await writer.wait_closed()

    asyncio.run(scenario())
