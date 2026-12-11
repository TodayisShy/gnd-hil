import asyncio
from collections import deque
from queue import Empty, Queue
from time import perf_counter

import pytest

from gnd.config import SerialConfig
from gnd.daemon.agent_tools import AgentBench
from gnd.uart.client import UartClient
from gnd.uart.script import load_script, run_script_steps


def test_uart_open_disables_modem_and_software_flow_control():
    seen = {}

    class Connection:
        in_waiting = 0

        def read(self, _size):
            return b""

        def close(self):
            pass

    def factory(*args, **kwargs):
        seen.update(kwargs)
        return Connection()

    async def scenario():
        uart = UartClient(SerialConfig(port="COM11", baudrate=115200, timeout_s=0.01), factory=factory)
        await uart.start()
        await uart.close()

    asyncio.run(scenario())
    assert seen["dsrdtr"] is False
    assert seen["rtscts"] is False
    assert seen["xonxoff"] is False


def test_uart_half_line_flush_wakes_after_150ms():
    class Connection:
        in_waiting = 0

        def __init__(self):
            self.reads = deque([b"READY>", b"", b"", b""])

        def read(self, _size):
            if self.reads:
                return self.reads.popleft()
            return b""

        def close(self):
            pass

    async def scenario():
        uart = UartClient(SerialConfig(port="COM11", baudrate=115200, timeout_s=0.01),
                          factory=lambda *_args, **_kwargs: Connection())
        await uart.start()
        try:
            async with asyncio.timeout(1):
                await uart.line_changed.wait()
            assert uart.completed_cursor == len(b"READY>")
        finally:
            await uart.close()

    asyncio.run(scenario())


def test_uart_events_aggregate_fragmented_rx_lines_and_flush_prompt():
    emitted = []

    class Connection:
        in_waiting = 0

        def __init__(self):
            self.reads = deque([b"e", b"k\n", b"prompt>"])

        def read(self, _size):
            if self.reads:
                return self.reads.popleft()
            return b""

        def close(self):
            pass

    async def scenario():
        uart = UartClient(SerialConfig(port="COM11", baudrate=115200, timeout_s=0.01),
                          factory=lambda *_args, **_kwargs: Connection(),
                          event_sink=lambda _op, kind, _direction, data: emitted.append((kind, data)))
        await uart.start()
        try:
            await asyncio.sleep(0.25)
        finally:
            await uart.close()

    asyncio.run(scenario())
    chunks = [data["chunk"] for kind, data in emitted if kind == "uart_rx"]
    assert "ek\n" in chunks
    assert "prompt>" in chunks
    assert "e" not in chunks


def test_script_validation_and_failure_policy():
    script = load_script({"steps": [
        {"send": "A", "expect_regex": "OK", "timeout_s": 1, "delay_ms": 2, "on_fail": "continue"},
        {"send": "B", "on_fail": "abort"},
    ]})
    assert script.steps[0].delay_ms == 2
    with pytest.raises(ValueError):
        load_script({"steps": [{"send": "A", "on_fail": "skip"}]})


def test_script_abort_and_continue_are_deterministic():
    async def fake_step(step):
        return {"ok": step.send == "B", "send": step.send}

    async def scenario():
        script = load_script({"steps": [
            {"send": "A", "on_fail": "continue"},
            {"send": "B", "on_fail": "abort"},
            {"send": "C", "on_fail": "abort"},
        ]})
        result = await run_script_steps(script, fake_step)
        assert [row["send"] for row in result["steps"]] == ["A", "B", "C"]

    asyncio.run(scenario())


def test_fifty_uart_steps_share_one_handle_and_ignore_old_output():
    received = Queue()
    received.put(b"ACK OLD\n")
    opened = []

    class Connection:
        in_waiting = 0

        def read(self, _size):
            try:
                return received.get(timeout=0.005)
            except Empty:
                return b""

        def write(self, data):
            received.put(b"ACK " + data)
            return len(data)

        def close(self):
            pass

    def factory(*_args, **_kwargs):
        opened.append(Connection())
        return opened[-1]

    async def scenario():
        uart = UartClient(SerialConfig(port="COM11", baudrate=115200, timeout_s=0.01), factory=factory)
        await uart.start()
        try:
            await asyncio.wait_for(uart.line_changed.wait(), 1)
            for index in range(50):
                result = await AgentBench._uart_window(uart, str(index), f"^ACK {index}$", 0.25)
                assert result["matched"]
                assert result["text"] == f"ACK {index}\n"
            assert len(opened) == 1
            assert uart.disconnections == 0
        finally:
            await uart.close()

    asyncio.run(scenario())


def test_unterminated_prompt_matches_and_measures_idle_flush():
    received = Queue()

    class Connection:
        in_waiting = 0

        def read(self, _size):
            try:
                return received.get(timeout=0.005)
            except Empty:
                return b""

        def write(self, data):
            received.put(b"READY>")
            return len(data)

        def close(self):
            pass

    async def scenario():
        uart = UartClient(SerialConfig(port="COM11", baudrate=115200, timeout_s=0.01),
                          factory=lambda *_args, **_kwargs: Connection())
        await uart.start()
        try:
            start = perf_counter()
            result = await AgentBench._uart_window(uart, "PING", "^READY>$", 0.7)
            assert result["matched"] and result["text"] == "READY>"
            assert 0.150 <= perf_counter() - start < 0.7
        finally:
            await uart.close()

    asyncio.run(scenario())


def test_expired_fifo_lease_releases_board_for_next_request():
    async def scenario():
        bench = AgentBench.__new__(AgentBench)
        bench.requests = {"board": asyncio.Lock()}
        loop = asyncio.get_running_loop()
        order = []

        async def first():
            with pytest.raises(TimeoutError):
                async with bench.request_lease("board", loop.time() + 0.05):
                    order.append(1)
                    await asyncio.sleep(0.5)

        async def next_request(index):
            async with bench.request_lease("board", loop.time() + 0.5):
                order.append(index)

        await asyncio.gather(first(), next_request(2), next_request(3))
        assert order == [1, 2, 3]

    asyncio.run(scenario())
