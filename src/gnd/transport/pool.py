from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import Generic, Protocol, TypeVar


class Transport(Protocol):
    async def start(self) -> None: ...
    async def close(self) -> None: ...


T = TypeVar("T", bound=Transport)


@dataclass
class _Board(Generic[T]):
    factory: Callable[[], T]
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    transport: T | None = None
    last_error: str | None = None


class TransportPool(Generic[T]):
    """Keep one lazily opened transport per board and grant exclusive leases."""

    def __init__(self, factories: Mapping[str, Callable[[], T]]):
        self._boards = {board: _Board(factory) for board, factory in factories.items()}
        self._closing: asyncio.Task[None] | None = None

    @asynccontextmanager
    async def lease(self, board_id: str, *, lazy=False) -> AsyncIterator[T]:
        if self._closing is not None:
            raise RuntimeError("transport pool is closed")
        try:
            board = self._boards[board_id]
        except KeyError as exc:
            raise ValueError(f"unknown board: {board_id!r}") from exc
        async with board.lock:
            if self._closing is not None:
                raise RuntimeError("transport pool is closed")
            if board.transport is None:
                candidate = board.factory()
                try:
                    if not lazy:
                        await candidate.start()
                except BaseException as exc:
                    board.last_error = f"{type(exc).__name__}: {exc}"
                    with suppress(Exception):
                        await candidate.close()
                    raise
                board.transport = candidate
                board.last_error = None
            yield board.transport

    def snapshot(self) -> dict[str, dict]:
        result = {}
        for board_id, board in self._boards.items():
            transport = board.transport
            details = {}
            has_status = False
            if transport is not None:
                status = getattr(transport, "snapshot_status", None) or getattr(transport, "status", None)
                if callable(status):
                    try:
                        details = dict(status())
                        has_status = True
                    except Exception as exc:
                        details = {"last_error": f"{type(exc).__name__}: {exc}"}
            connected = details.get("uart_connected")
            last_error = details.get("last_error") or details.get("uart_last_error") or board.last_error
            if not has_status and transport is not None:
                connected = getattr(transport, "connection", None) is not None
                state = "connected" if connected else "unknown"
            else:
                state = "connected" if connected else ("disconnected" if last_error else "unknown")
            ssh_ok = details.get("ssh_ok")
            result[board_id] = {
                **details,
                "board_id": board_id,
                "status": state,
                "port": details.get("uart_port") or details.get("port"),
                "ssh_status": ("connected" if ssh_ok is True else
                               "disconnected" if ssh_ok is False else "unknown"),
                "lease_holder": None,
                "last_error": last_error,
                "session_id": details.get("session_id"),
            }
        return result

    async def _close_board(self, board: _Board[T]) -> None:
        async with board.lock:
            if board.transport is not None:
                await board.transport.close()

    async def _close(self) -> None:
        outcomes = await asyncio.gather(
            *(self._close_board(board) for board in self._boards.values()),
            return_exceptions=True,
        )
        failures = [error for error in outcomes if isinstance(error, BaseException)]
        if failures:
            raise BaseExceptionGroup("failed to close board transports", failures)

    async def close(self) -> None:
        if self._closing is None:
            self._closing = asyncio.create_task(self._close())
        await asyncio.shield(self._closing)
