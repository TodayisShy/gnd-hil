import asyncio
import json
from pathlib import Path


def test_nfs_push_uses_temp_file_then_atomic_replace(tmp_path):
    from gnd.transport.files import NfsFileTransfer

    source = tmp_path / "model.bin"
    source.write_bytes(b"complete-payload")
    shared = tmp_path / "nfs"
    shared.mkdir()
    events = []

    result = NfsFileTransfer(shared, event_sink=events.append).push(source, "/opt/app/model.bin")

    target = shared / "opt/app/model.bin"
    assert target.read_bytes() == b"complete-payload"
    assert not list(target.parent.glob(".gnd-*"))
    assert result["bytes"] == len(b"complete-payload")
    assert result["atomic"] is True
    assert [event["event_type"] for event in events] == ["file_transfer", "command_completed"]


def test_init_profiles_generate_schema_valid_external_benches(tmp_path):
    from gnd.cli import main
    from gnd.config import load_config

    for profile in ("linux-soc-ssh", "linux-soc-uart", "stm32"):
        output = tmp_path / profile
        assert main(["init", "--profile", profile, "--output", str(output),
                     "--board-id", "linux-board-01"]) == 0
        config = load_config(output / "config.yaml")
        assert config.board == "linux-board-01"
        assert config.recipe == ("mcu-cortex-m" if profile == "stm32" else profile)
        assert (output / "boards/linux-board-01/board_facts.yaml").is_file()
        from gnd.board.facts import load_board
        if profile == "stm32":
            # The generated placeholder facts are schema-valid even before hardware facts are filled.
            load_board(config)


def test_uart_init_cols_is_optional_and_silent_when_stty_fails():
    from types import SimpleNamespace
    from gnd.daemon.agent_tools import UartOnlySession

    class FakeUart:
        def __init__(self):
            self.writes = []
            self.connection = None

        async def start(self):
            self.connection = object()

        async def close(self):
            self.connection = None

        async def write(self, data):
            self.writes.append(data)
            raise OSError("stty unavailable")

    async def scenario():
        config = SimpleNamespace(board="linux-board-01", serial=SimpleNamespace(),
                                 root=Path("."), uart_init_cols=200)
        session = UartOnlySession.__new__(UartOnlySession)
        session.config = config
        session.uart = FakeUart()
        session.uart.start = session.uart.start
        session.lease = None
        session.bus = None
        session.id = "session"
        session.recorder = None
        await UartOnlySession.start(session)
        assert session.uart.connection is not None
        assert session.uart.writes == [b"stty cols 200\n"]

    asyncio.run(scenario())
