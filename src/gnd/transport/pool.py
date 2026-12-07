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


class TransportPool(Generic[T]):
    """Keep one lazily opened transport per board and grant exclusive leases."""

    def __init__(self, factories: Mapping[str, Callable[[], T]]):
        self._boards = {board: _Board(factory) for board, factory in factories.items()}
        self._closing: asyncio.Task[None] | None = None

    @asynccontextmanager
    async def lease(self, board_id: str) -> AsyncIterator[T]:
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
                    await candidate.start()
                except BaseException:
                    with suppress(Exception):
                        await candidate.close()
                    raise
                board.transport = candidate
            yield board.transport

    async def _close_board(self, board: _Board[T]) -> None:
        async with board.lock:
            if board.transport is not None:
                transport, board.transport = board.transport, None
                await transport.close()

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
