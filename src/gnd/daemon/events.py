from __future__ import annotations

import asyncio
import threading
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

CHANNELS = {"agent", "ssh", "uart", "system"}
DIRECTIONS = {"in", "out", "stdout", "stderr", "tx", "rx", "meta"}


class Event(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timestamp: AwareDatetime
    board_id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    operation_id: str = Field(min_length=1)
    channel: Literal["agent", "ssh", "uart", "system"]
    direction: Literal["in", "out", "stdout", "stderr", "tx", "rx", "meta"]
    sequence: int = Field(ge=1)
    event_type: str = Field(min_length=1)
    data: Any


class EventSubscription:
    def __init__(self, bus: EventBus, replay: list[Event], channels: set[str] | None,
                 board_id: str | None, maxsize: int):
        self.bus = bus
        self.replay = replay
        self.channels = channels
        self.board_id = board_id
        self.queue: asyncio.Queue[Event | None] = asyncio.Queue(maxsize=maxsize)
        self.closed = False
        self.last_seq = replay[-1].sequence if replay else 0

    async def get(self) -> Event | None:
        event = await self.queue.get()
        if event is not None:
            self.last_seq = max(self.last_seq, event.sequence)
        return event

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        with self.bus._lock:
            self.bus._observers.discard(self)
        while not self.queue.empty():
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        self.queue.put_nowait(None)

    def _accepts(self, event: Event) -> bool:
        return ((self.channels is None or event.channel in self.channels)
                and (self.board_id is None or event.board_id == self.board_id))

    def _publish(self, event: Event) -> None:
        if self.closed or not self._accepts(event):
            return
        if event.sequence <= self.last_seq:
            return
        try:
            self.queue.put_nowait(event)
        except asyncio.QueueFull:
            self.bus._drop(event)


def _empty_metrics():
    return dict(sequence=0, dropped_bytes=0, last_event_at=None, last_activity={},
                last_command_duration_s=None, last_error=None, disconnects=0, reconnects=0)


class EventBus:
    def __init__(
        self,
        root: Path,
        board_id: str,
        session_id: str,
        *,
        replay_capacity: int = 4096,
        observer_queue_size: int = 128,
    ):
        self.root = root
        self.board_id = board_id
        self.session_id = session_id
        self.replay: deque[Event] = deque(maxlen=replay_capacity)
        self.observer_queue_size = observer_queue_size
        self._observers: set[EventSubscription] = set()
        self._sequence = 0
        self._stats = defaultdict(_empty_metrics)
        self._lock = threading.RLock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._persistence_queue: asyncio.Queue[Event] = asyncio.Queue(maxsize=4096)
        self._writer_failed = False
        self._writer_task: asyncio.Task | None = None
        self._event_root = root / ".gnd" / "events"

    async def start(self) -> None:
        if self._writer_task is None:
            self._loop = asyncio.get_running_loop()
            self._event_root.mkdir(parents=True, exist_ok=True)
            self._writer_task = asyncio.create_task(self._write_events())

    async def _write_events(self) -> None:
        while True:
            event = await self._persistence_queue.get()
            try:
                await asyncio.to_thread(self._append_event, event)
            except OSError as exc:
                with self._lock:
                    for key in (None, event.board_id):
                        self._stats[key]["last_error"] = f"event persistence: {exc}"
                self._drop(event)
                self._writer_failed = True
            finally:
                self._persistence_queue.task_done()

    def _append_event(self, event: Event) -> None:
        path = self._event_root / f"{event.board_id}-{event.timestamp:%Y-%m-%d}.jsonl"
        with path.open("a", encoding="utf-8") as stream:
            stream.write(event.model_dump_json() + "\n")

    def emit(
        self,
        *,
        operation_id: str,
        channel: str,
        direction: str,
        event_type: str,
        data: Any,
        board_id: str | None = None,
        session_id: str | None = None,
    ) -> Event:
        with self._lock:
            if channel not in CHANNELS:
                raise ValueError(f"invalid event channel: {channel}")
            if direction not in DIRECTIONS:
                raise ValueError(f"invalid event direction: {direction}")
            self._sequence += 1
            event = Event(
                timestamp=datetime.now(timezone.utc),
                session_id=session_id or self.session_id, operation_id=operation_id,
                board_id=board_id or self.board_id,
                channel=channel, direction=direction, sequence=self._sequence,
                event_type=event_type, data=data,
            )
            self.replay.append(event)
            payload = data if isinstance(data, dict) else {}
            for key in (None, event.board_id):
                stats = self._stats[key]
                stats["sequence"] = event.sequence
                stats["last_event_at"] = event.timestamp.isoformat()
                stats["last_activity"][channel] = stats["last_event_at"]
                if event_type == "transport_error":
                    stats["last_error"] = str(payload.get("error", data))
                    if payload.get("disconnected", True):
                        stats["disconnects"] += 1
                elif event_type == "transport_reconnected":
                    stats["reconnects"] += 1
                elif event_type == "command_completed" and isinstance(payload.get("elapsed_s"), (int, float)):
                    stats["last_command_duration_s"] = payload["elapsed_s"]
            observers = tuple(self._observers)
            if self._loop is None:
                self._deliver(event, observers)
            else:
                self._loop.call_soon_threadsafe(self._deliver, event, observers)
        return event

    def _deliver(self, event, observers):
        self._queue_event(event)
        for observer in observers:
            observer._publish(event)

    def _drop(self, event):
        size = len(event.model_dump_json().encode())
        with self._lock:
            for key in (None, event.board_id):
                self._stats[key]["dropped_bytes"] += size

    def _queue_event(self, event: Event) -> None:
        if self._writer_failed:
            self._drop(event)
            return
        try:
            self._persistence_queue.put_nowait(event)
        except asyncio.QueueFull:
            self._drop(event)

    def subscribe(self, *, since: int = 0, channels: set[str] | None = None,
                  board_id: str | None = None) -> EventSubscription:
        if since < 0:
            raise ValueError("event cursor must be non-negative")
        if channels is not None and not channels <= CHANNELS:
            raise ValueError("invalid event channel filter")
        with self._lock:
            replay = [event for event in self.replay if event.sequence > since
                      and (channels is None or event.channel in channels)
                      and (board_id is None or event.board_id == board_id)]
            subscription = EventSubscription(self, replay, channels, board_id, self.observer_queue_size)
            self._observers.add(subscription)
        return subscription

    async def flush(self) -> None:
        await asyncio.sleep(0)
        if not self._writer_failed:
            await self._persistence_queue.join()

    async def close(self) -> None:
        if self._writer_task is None:
            return
        await self.flush()
        self._writer_task.cancel()
        await asyncio.gather(self._writer_task, return_exceptions=True)
        self._writer_task = None
        for observer in tuple(self._observers):
            observer.close()

    def metrics(self, board_id=None) -> dict[str, Any]:
        with self._lock:
            stats = self._stats.get(board_id) or _empty_metrics()
            observers = sum(board_id is None or sub.board_id in (None, board_id) for sub in self._observers)
            return {**stats, "last_activity": stats["last_activity"].copy(), "observers": observers}
