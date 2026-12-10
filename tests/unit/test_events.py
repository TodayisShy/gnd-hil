import asyncio
import json
import threading


def test_event_bus_persists_replays_and_drops_only_slow_observer_frames(tmp_path):
    from gnd.daemon.events import EventBus

    async def scenario():
        bus = EventBus(tmp_path, "linux-board-01", "session-01",
                       replay_capacity=4, observer_queue_size=1)
        await bus.start()
        try:
            first = bus.emit(
                operation_id="op-01", channel="agent", direction="in",
                event_type="agent_request", data={"route": "system_health"},
            )
            subscription = bus.subscribe(since=0)
            assert [event.sequence for event in subscription.replay] == [first.sequence]

            second = bus.emit(
                operation_id="op-01", channel="ssh", direction="stdout",
                event_type="ssh_stdout", data={"chunk": "up 2 days"},
            )
            assert (await subscription.get()).sequence == second.sequence

            bus.emit(
                operation_id="op-01", channel="ssh", direction="stderr",
                event_type="ssh_stderr", data={"chunk": "warning"},
            )
            bus.emit(
                operation_id="op-01", channel="system", direction="meta",
                event_type="command_completed", data={"returncode": 0},
            )
            await asyncio.sleep(0)
            assert bus.metrics()["dropped_bytes"] > 0
            await bus.flush()
        finally:
            subscription.close()
            await bus.close()

        paths = list((tmp_path / ".gnd" / "events").glob("linux-board-01-*.jsonl"))
        rows = [json.loads(line) for line in paths[0].read_text(encoding="utf-8").splitlines()]
        assert len(rows) == 4
        assert rows[0]["operation_id"] == "op-01"
        assert rows[1]["event_type"] == "ssh_stdout"
        assert rows[-1]["sequence"] == 4

    asyncio.run(scenario())


def test_event_bus_rejects_invalid_channel():
    from gnd.daemon.events import EventBus

    bus = EventBus(__import__("pathlib").Path("."), "linux-board-01", "session")
    try:
        bus.emit(operation_id="op", channel="invalid", direction="in",
                 event_type="agent_request", data={})
    except ValueError as exc:
        assert "channel" in str(exc)
    else:
        raise AssertionError("invalid channels must be rejected")


def test_runtime_config_assigns_distinct_event_port():
    from gnd.config import RuntimeConfig

    config = RuntimeConfig(python_executable="python", http_port=18765, mirror_port=7777)
    assert config.event_port not in {config.http_port, config.mirror_port}


def test_closing_subscription_wakes_waiting_observer():
    from gnd.daemon.events import EventBus

    async def scenario():
        bus = EventBus(__import__("pathlib").Path("."), "linux-board-01", "session")
        subscription = bus.subscribe()
        waiter = asyncio.create_task(subscription.get())
        await asyncio.sleep(0)
        subscription.close()
        assert await asyncio.wait_for(waiter, 1) is None

    asyncio.run(scenario())


def test_event_bus_sequences_are_safe_when_emitted_from_threads(tmp_path):
    from gnd.daemon.events import EventBus

    async def scenario():
        bus = EventBus(tmp_path, "linux-board-01", "session")
        await bus.start()
        try:
            threads = [threading.Thread(target=lambda: bus.emit(
                operation_id="op", channel="system", direction="meta",
                event_type="agent_request", data={})) for _ in range(20)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            assert sorted(event.sequence for event in bus.replay) == list(range(1, 21))
        finally:
            await bus.close()

    asyncio.run(scenario())
