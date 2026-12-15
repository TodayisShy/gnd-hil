import asyncio
import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from gnd import cli
from gnd.board.fact_gate import fact_gate
from gnd.config import load_config
from gnd.daemon import ipc
from gnd.daemon.events import EventBus
from gnd.init import initialize_bench, PROFILES


@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_init_and_force(profile, tmp_path):
    args = ["init", "--profile", profile, "--output", str(tmp_path), "--board-id", "board-01"]
    assert cli.main(args) == 0
    cfg = load_config(tmp_path / "config.yaml")
    report = fact_gate(cfg, discovery={"tools": {"ssh": {"available": True}, "pyocd": {"available": True}}})
    assert report["ok"], report
    if profile == "linux-soc-ssh":
        assert fact_gate(cfg, channels={"ssh"}, discovery={"tools": {"ssh": {"available": True}}})["ok"]
    facts = tmp_path / "boards/board-01/board_facts.yaml"
    facts.write_text("keep")
    assert cli.main(args) == 1 and facts.read_text() == "keep"
    cfg.config_path.unlink()
    assert cli.main(args) == 1 and not cfg.config_path.exists()
    assert cli.main([*args, "--force"]) == 0 and facts.read_text() != "keep"


def test_both_ipc_budgets(tmp_path, monkeypatch):
    cfg = load_config(initialize_bench("linux-soc-ssh", tmp_path, "board-01") / "config.yaml")
    cfg.state_dir.mkdir()
    ipc.token_path(cfg).write_text("fixture")
    sync = Mock(side_effect=TimeoutError)
    monkeypatch.setattr(ipc.LOCAL_HTTP, "open", sync)
    with pytest.raises(TimeoutError, match="IPC"):
        ipc.request(cfg, "interact_and_watch", timeout_s=300)
    assert 300 < sync.call_args.kwargs["timeout"] < 330
    monkeypatch.setattr(ipc, "_ensure_daemon", AsyncMock())
    client = Mock(side_effect=httpx.ReadTimeout("timeout"))
    monkeypatch.setattr(httpx, "AsyncClient", client)
    with pytest.raises(TimeoutError, match="IPC"):
        asyncio.run(ipc.async_request(cfg, "interact_and_watch", steps=[{"timeout_s": 150}]*2))
    assert 300 < client.call_args.kwargs["timeout"] < 330


def test_board_metrics(tmp_path):
    bus = EventBus(tmp_path, "one", "test", observer_queue_size=1)
    bus.subscribe(board_id="one")
    for name in ("one", "one", "two"):
        bus.emit(board_id=name, operation_id="test", channel="ssh", direction="meta",
                 event_type="transport_error" if name == "one" else "command_completed",
                 data={"error": "lost", "elapsed_s": 2})
    assert bus.metrics("one")["dropped_bytes"] > 0
    assert bus.metrics("two")["dropped_bytes"] == bus.metrics("two")["observers"] == 0
    assert bus.metrics("two")["last_error"] is None
    assert bus.metrics("one")["last_command_duration_s"] is None
    assert bus.metrics("two")["last_command_duration_s"] == 2


@pytest.mark.parametrize("command", ["push", "pull"])
def test_transfer_cli(command, tmp_path, monkeypatch):
    path = initialize_bench("linux-soc-ssh", tmp_path, "board-01") / "config.yaml"
    local = str(tmp_path / "model.bin")
    args = [local, "model.bin"]
    request = Mock(return_value={"operation": {}, "data": {"ok": True}})
    monkeypatch.setattr(cli, "request", request)
    monkeypatch.setattr(cli.Recorder, "append", lambda *_: None)
    assert cli.main([command, *(args if command == "push" else args[::-1]),
                     "--config", str(path), "--board", "board-01", "--timeout-s", "300"]) == 0
    assert request.call_args.args[1] == command
    assert request.call_args.kwargs == dict(local_path=local, remote_path="model.bin",
                                            board_id="board-01", timeout_s=300)


def test_snapshot_stale_and_lease_are_independent():
    from gnd.daemon.status import interface

    state = interface(True, connected=True, holder="agent-01", verified="2020-01-01T00:00:00+00:00")
    assert (state["health"], state["link"], state["lease"]) == ("stale", "connected", "busy")
    assert state["holder"] == "agent-01"
    assert interface(False, released=True)["lease"] == "idle"


def test_deadline_limit_and_margin(tmp_path):
    cfg = load_config(initialize_bench("linux-soc-ssh", tmp_path, "one") / "config.yaml")
    runtime = cfg.runtime.model_copy(update={"ipc_margin_s": 7, "max_operation_timeout_s": 350})
    cfg = cfg.model_copy(update={"runtime": runtime})
    assert ipc.ipc_timeout(cfg, "push", {"timeout_s": 300}) == 307
    with pytest.raises(ValueError, match="maximum"):
        ipc.ipc_timeout(cfg, "pull", {"timeout_s": 351})


def test_offline_daemon_status_marks_cached_state(tmp_path, capsys):
    cfg = load_config(initialize_bench("linux-soc-uart", tmp_path, "one") / "config.yaml")
    cfg.state_dir.mkdir()
    state = cfg.state_dir / "daemon-status.json"
    state.write_text('{"status":"running","summary":{"boards":{}}}')
    assert cli.main(["--config", str(cfg.config_path), "daemon", "status"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "unreachable" and result["cached"]
    assert result["summary"] == {"boards": {}}
