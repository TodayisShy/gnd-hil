import asyncio
import json
from collections import deque

import pytest


def test_top_level_operation_id_stays_outside_interaction_step():
    from gnd.daemon.interaction import parse_steps

    steps, batch = parse_steps({
        "board_id": "linux-board-01", "channel": "uart", "command": "STATUS",
        "timeout_s": 120, "operation_id": "op-01",
    })

    assert not batch
    assert steps[0].command == "STATUS"
    assert "operation_id" not in steps[0].model_dump()
    assert steps[0].timeout == 120
    batched, is_batch = parse_steps({
        "board_id": "linux-board-01", "operation_id": "op-01",
        "steps": [{"channel": "uart", "command": "STATUS", "timeout_s": 120}],
    })
    assert is_batch and batched[0].command == "STATUS"


def test_bearer_scheme_is_case_insensitive_but_token_is_not():
    from gnd.daemon.ipc import authorized_bearer

    assert authorized_bearer("bEaReR AbCd", "AbCd")
    assert not authorized_bearer("Bearer abcd", "AbCd")


def test_uart_wait_ignores_echo_before_matching_real_output():
    from gnd.daemon.agent_tools import AgentBench
    from gnd.uart.client import ByteRing

    class FakeUart:
        def __init__(self):
            self.ring = ByteRing()
            self.changed = asyncio.Event()
            self.line_changed = asyncio.Event()
            self.completed_cursor = 0
            self.completed_at = 0
            self.disconnections = 0
            self.connection = object()
            self.writes = []

        async def write(self, data):
            self.writes.append(data)
            self.ring.append(b"STATUS\r\n", 0)
            self.ring.append(b"ready\r\n", 0)
            self.completed_cursor = self.ring.cursor
            self.line_changed.set()

    async def scenario():
        uart = FakeUart()
        result = await AgentBench._uart_window(uart, "STATUS", r"^STATUS$", 0.2)
        assert result["matched"] is False
        result = await AgentBench._uart_window(uart, "STATUS", r"^ready$", 0.2)
        assert result["matched"] is True

    asyncio.run(scenario())


def test_linux_uart_uses_default_shell_prompt_without_waiting_full_timeout():
    from types import SimpleNamespace
    from time import perf_counter
    from gnd.daemon.agent_tools import AgentBench
    from gnd.daemon.locks import HardwareLease
    from gnd.uart.client import ByteRing

    class FakeUart:
        def __init__(self):
            self.ring = ByteRing()
            self.changed = asyncio.Event()
            self.line_changed = asyncio.Event()
            self.completed_cursor = 0
            self.completed_at = 0
            self.disconnections = 0
            self.connection = object()

        async def write(self, _data):
            self.ring.append(b"root@linux-board-01:~$\n", 0)
            self.completed_cursor = self.ring.cursor
            self.line_changed.set()

    class Device:
        def __init__(self):
            self.config = SimpleNamespace(recipe="linux-soc-uart", shell_prompt=None, uart_echo=False)
            self.uart = FakeUart()
            self.lease = HardwareLease()
            self.bus = asyncio.Lock()

    async def scenario():
        started = perf_counter()
        result = await AgentBench.__new__(AgentBench)._interact(
            Device(), {"channel": "uart", "command": "STATUS", "timeout_s": 0.6})
        return perf_counter() - started, result

    elapsed, result = asyncio.run(scenario())
    assert elapsed < 0.3
    assert result["matched"] is True


def test_uart_event_chunks_are_line_aggregated_and_watch_preserves_lines():
    from gnd.daemon.watch import format_event

    line = format_event({
        "timestamp": "2026-12-11T00:00:00Z", "channel": "uart", "direction": "rx",
        "data": {"chunk": "first\nsecond\n"},
    })
    assert "UART<" in line
    assert "first\n" in line
    assert "second" in line
