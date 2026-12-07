from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Protocol


class JtagBackend(Protocol):
    """Debug probe operations a board-specific recovery backend can provide."""

    def open(self) -> None: ...
    def close(self) -> None: ...
    def sysresetreq(self) -> None: ...
    def connect_under_reset(self) -> None: ...


class JtagAdapter:
    def __init__(self, backend: JtagBackend):
        self.backend = backend
        self._connected = False
        self._lock = asyncio.Lock()

    async def _call(self, method: Callable[[], None]) -> None:
        worker = asyncio.create_task(asyncio.to_thread(method))
        try:
            await asyncio.shield(worker)
        except asyncio.CancelledError:
            # Keep the lease until the non-interruptible probe call finishes.
            await asyncio.gather(worker, return_exceptions=True)
            raise

    async def start(self) -> None:
        async with self._lock:
            if self._connected:
                return
            try:
                await self._call(self.backend.open)
            except BaseException:
                await self._call(self.backend.close)
                raise
            self._connected = True

    async def close(self) -> None:
        async with self._lock:
            if self._connected:
                self._connected = False
                await self._call(self.backend.close)

    async def sysresetreq(self) -> None:
        async with self._lock:
            if not self._connected:
                raise RuntimeError("JTAG adapter is closed")
            await self._call(self.backend.sysresetreq)

    async def connect_under_reset(self) -> None:
        async with self._lock:
            if not self._connected:
                raise RuntimeError("JTAG adapter is closed")
            await self._call(self.backend.connect_under_reset)
