from __future__ import annotations

import asyncio
from enum import StrEnum
from typing import Protocol

from gnd.uart.client import UartClient


class RecoveryLevel(StrEnum):
    SYSRESETREQ = "L1"
    CONNECT_UNDER_RESET = "L2"
    POWER_CYCLE = "L3"


class DebugRecovery(Protocol):
    async def sysresetreq(self) -> None: ...
    async def connect_under_reset(self) -> None: ...


class PowerControl(Protocol):
    async def power_cycle(self) -> None: ...


class RecoveryController:
    """Perform the requested recovery step and mark UART before it begins."""

    def __init__(
        self, adapter: DebugRecovery | None, uart: UartClient, *, power: PowerControl | None = None,
    ):
        self.adapter = adapter
        self.uart = uart
        self.power = power
        self._lock = asyncio.Lock()

    async def recover(self, level: str | RecoveryLevel, *, confirm: bool = False) -> dict:
        level = RecoveryLevel(level)
        if level == RecoveryLevel.POWER_CYCLE:
            if confirm is not True:
                raise PermissionError("L3 power cycle requires explicit confirmation")
            if self.power is None:
                raise RuntimeError("no power plugin is configured for this board")
            action = self.power.power_cycle
            action_name = "power_cycle"
        else:
            if self.adapter is None:
                raise RuntimeError("no debug recovery backend is configured for this board")
            if level == RecoveryLevel.SYSRESETREQ:
                action, action_name = self.adapter.sysresetreq, "sysresetreq"
            else:
                action, action_name = self.adapter.connect_under_reset, "connect_under_reset"
        async with self._lock:
            cursor = self.uart.ring.cursor
            generation = self.uart.disconnections
            await action()
            return {
                "level": level.value, "action": action_name, "boot_cursor": cursor,
                "cursor": self.uart.ring.cursor, "uart_disconnections": generation,
            }
