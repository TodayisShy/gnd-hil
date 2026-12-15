import asyncio
from datetime import datetime, timezone
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress

import serial

from gnd.config import SerialConfig


class ByteRing:
    def __init__(self, capacity: int = 65536):
        self.events: deque[tuple[int, float, int]] = deque(maxlen=capacity)
        self.cursor = 0

    def append(self, data: bytes, timestamp: float) -> None:
        for byte in data:
            self.events.append((self.cursor, timestamp, byte))
            self.cursor += 1

    def since(self, cursor: int) -> list[tuple[int, float, int]]:
        if not self.cursor - len(self.events) <= cursor <= self.cursor:
            raise ValueError("UART cursor expired or invalid")
        return [event for event in self.events if event[0] >= cursor]


class Mirror:
    """A bounded, one-way fan-out. Client input is consumed and discarded."""

    def __init__(self):
        self.clients: dict[asyncio.Queue, asyncio.StreamWriter] = {}

    def publish(self, data: bytes) -> None:
        for queue, writer in tuple(self.clients.items()):
            try:
                queue.put_nowait(data)
            except asyncio.QueueFull:
                writer.close()

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        if len(self.clients) >= 16:
            writer.close()
            await writer.wait_closed()
            return
        queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=32)
        self.clients[queue] = writer

        async def send():
            while True:
                writer.write(await queue.get())
                await writer.drain()

        async def discard():
            while await reader.read(4096):
                pass

        tasks = [asyncio.create_task(coro()) for coro in (send, discard)]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            self.clients.pop(queue, None)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()


class UartClient:
    def __init__(self, config: SerialConfig, factory=serial.Serial, *, port_resolver=None,
                 event_sink=None, board_id="unknown", session_id="unknown"):
        self.config = config
        self.factory = factory
        self.port_resolver = port_resolver
        self.active_port: str | None = None
        self.last_verified_at = None
        self.ring = ByteRing()
        self.mirror = Mirror()
        self.connection = None
        self.changed = asyncio.Event()
        self.line_changed = asyncio.Event()
        self.reader: asyncio.Task | None = None
        self.disconnections = 0
        self.generation_cursor = 0
        self.last_error: str | None = None
        self.completed_cursor = 0
        self.completed_at = 0.0
        self._partial_last_data: float | None = None
        self._worker: ThreadPoolExecutor | None = None
        self.event_sink = event_sink
        self.board_id = board_id
        self.session_id = session_id
        self.operation_id = None
        self._event_rx_buffer = bytearray()
        self._event_flush_task: asyncio.Task | None = None

    def set_operation(self, operation_id: str | None):
        if self.operation_id != operation_id and self._event_rx_buffer:
            data = bytes(self._event_rx_buffer)
            self._event_rx_buffer.clear()
            self._emit_event("uart_rx", "rx", {"chunk": data.decode("utf-8", "replace"), "bytes": len(data)})
        self.operation_id = operation_id

    def _emit_event(self, event_type, direction, data):
        if self.event_sink is not None:
            try:
                self.event_sink(self.operation_id or "system", event_type, direction, data)
            except Exception:
                pass

    def _publish_rx_events(self, data: bytes):
        self._event_rx_buffer.extend(data)
        while b"\n" in self._event_rx_buffer:
            line, _, remainder = self._event_rx_buffer.partition(b"\n")
            self._event_rx_buffer = bytearray(remainder)
            self._emit_event("uart_rx", "rx", {"chunk": (line + b"\n").decode("utf-8", errors="replace"),
                                                 "bytes": len(line) + 1})
        if self._event_rx_buffer and self._event_flush_task is None:
            self._event_flush_task = asyncio.create_task(self._flush_event_rx())

    async def _flush_event_rx(self):
        try:
            await asyncio.sleep(0.12)
            if self._event_rx_buffer:
                data = bytes(self._event_rx_buffer)
                self._event_rx_buffer.clear()
                self._emit_event("uart_rx", "rx", {"chunk": data.decode("utf-8", errors="replace"),
                                                     "bytes": len(data)})
        finally:
            self._event_flush_task = None

    async def _io(self, function, *args):
        if self._worker is None:
            raise RuntimeError("UART worker is stopped")
        pending = self._worker.submit(function, *args)
        future = asyncio.wrap_future(pending)
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            if not pending.cancel():
                await asyncio.gather(future, return_exceptions=True)
            raise

    def _open(self):
        port = self.port_resolver() if self.port_resolver else self.config.port
        if port is None:
            raise OSError("no unique serial device matches the board binding")
        connection = self.factory(port, self.config.baudrate,
                                  timeout=min(self.config.timeout_s, 0.02), write_timeout=1,
                                  dsrdtr=False, rtscts=False, xonxoff=False)
        self.active_port = port
        return connection

    async def start(self):
        if self.reader is not None:
            return
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gnd-uart")
        try:
            await self._io(self._connect)
            self.last_error = None
        except BaseException as exc:
            self.last_error = str(exc)
            await self.close()
            raise
        self.reader = asyncio.create_task(self._receive())

    def _connect(self):
        self.connection = self._open()
        self.last_verified_at = None

    async def close(self):
        if self._event_flush_task is not None:
            self._event_flush_task.cancel()
            await asyncio.gather(self._event_flush_task, return_exceptions=True)
            self._event_flush_task = None
        if self._event_rx_buffer:
            data = bytes(self._event_rx_buffer)
            self._event_rx_buffer.clear()
            self._emit_event("uart_rx", "rx", {"chunk": data.decode("utf-8", errors="replace"),
                                                 "bytes": len(data)})
        if self.reader:
            self.reader.cancel()
            with suppress(asyncio.CancelledError):
                await self.reader
            self.reader = None
        try:
            if self.connection is not None:
                await self._io(self.connection.close)
        finally:
            self.connection = self.active_port = None
            self._partial_last_data = None
            if self._worker is not None:
                self._worker.shutdown(wait=False, cancel_futures=True)
                self._worker = None

    def _read(self) -> tuple[bytes, float]:
        data = self.connection.read(max(1, min(self.connection.in_waiting, 1024)))
        return data, time.perf_counter()

    async def _receive(self):
        while True:
            if self.connection is None:
                try:
                    await self._io(self._connect)
                    self.last_error = None
                    if self.disconnections:
                        self._emit_event("transport_reconnected", "meta", {"port": self.active_port})
                except (OSError, serial.SerialException) as exc:
                    self.last_error = str(exc)
                    self._emit_event("transport_error", "meta", {"error": self.last_error})
                    await asyncio.sleep(0.2)
                    continue
            try:
                data, stamp = await self._io(self._read)
            except (OSError, serial.SerialException) as exc:
                self.last_error = str(exc)
                self._emit_event("transport_error", "meta", {"error": self.last_error})
                self.disconnections += 1
                self.generation_cursor = self.ring.cursor
                self._partial_last_data = None
                connection, self.connection = self.connection, None
                with suppress(OSError):
                    await self._io(connection.close)
                self.active_port = None
                self.changed.set()
                self.line_changed.set()
                continue
            if data:
                self.last_verified_at = datetime.now(timezone.utc).isoformat()
                self._publish_rx_events(data)
                self.ring.append(data, stamp)
                self.mirror.publish(data)
                self.changed.set()
                last_newline = data.rfind(b"\n")
                self._partial_last_data = None if last_newline == len(data) - 1 else stamp
                if last_newline >= 0:
                    self.completed_cursor = self.ring.cursor - len(data) + last_newline + 1
                    self.completed_at = stamp
                    self.line_changed.set()
            elif self._partial_last_data is not None and stamp - self._partial_last_data >= 0.150:
                self._partial_last_data = None
                self.completed_cursor = self.ring.cursor
                self.completed_at = stamp
                self.line_changed.set()

    async def write(self, data: bytes):
        if self._event_flush_task is not None:
            self._event_flush_task.cancel()
            await asyncio.gather(self._event_flush_task, return_exceptions=True)
            self._event_flush_task = None
        if self._event_rx_buffer:
            pending = bytes(self._event_rx_buffer)
            self._event_rx_buffer.clear()
            self._emit_event("uart_rx", "rx", {"chunk": pending.decode("utf-8", errors="replace"),
                                                 "bytes": len(pending)})
        self._emit_event("uart_tx", "tx", {"chunk": data.decode("utf-8", errors="replace"), "bytes": len(data)})
        await self._io(self._write, data)

    def _write(self, data: bytes):
        if self.connection is None:
            raise RuntimeError("UART is disconnected")
        if self.connection.write(data) != len(data):
            raise RuntimeError("short UART write")

    async def wait(self, cursor, pattern, protocol, timeout: float, generation: int) -> str:
        async with asyncio.timeout(timeout):
            while True:
                if generation != self.disconnections:
                    raise RuntimeError("UART disconnected while waiting for response")
                self.changed.clear()
                match = pattern.search(protocol.text(self.ring.since(cursor)))
                if match:
                    return match.group().strip().decode("utf-8", "replace")
                await self.changed.wait()
