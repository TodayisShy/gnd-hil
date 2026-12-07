import asyncio
from contextlib import asynccontextmanager


async def finish_in_thread(function, *args, **kwargs):
    """Keep the caller's lease until a started synchronous operation has finished."""
    worker = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        await asyncio.gather(worker, return_exceptions=True)
        raise


class HardwareLease:
    """Writer-priority lease. Serial RX runs independently of SWD leases."""

    def __init__(self):
        self.condition = asyncio.Condition()
        self.readers = 0
        self.waiting_writers = 0
        self.writer = False

    @asynccontextmanager
    async def read(self):
        async with self.condition:
            await self.condition.wait_for(lambda: not (self.writer or self.waiting_writers))
            self.readers += 1
        try:
            yield
        finally:
            async with self.condition:
                self.readers -= 1
                self.condition.notify_all()

    @asynccontextmanager
    async def write(self):
        async with self.condition:
            self.waiting_writers += 1
            try:
                await self.condition.wait_for(lambda: not (self.writer or self.readers))
                self.writer = True
            finally:
                self.waiting_writers -= 1
                self.condition.notify_all()
        try:
            yield
        finally:
            async with self.condition:
                self.writer = False
                self.condition.notify_all()
