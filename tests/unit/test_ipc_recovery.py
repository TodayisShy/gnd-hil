import asyncio


def test_ensure_daemon_starts_once_when_ipc_token_is_missing(monkeypatch, tmp_path):
    from gnd.daemon import ipc
    from pathlib import Path
    from types import SimpleNamespace

    calls = []
    ready = iter((False, True))
    config = SimpleNamespace(
        state_dir=tmp_path,
        runtime=SimpleNamespace(http_port=18765),
    )
    monkeypatch.setattr(ipc, "_daemon_ready", lambda cfg: next(ready))
    monkeypatch.setattr(ipc, "_spawn_daemon", lambda cfg: calls.append(cfg))

    asyncio.run(ipc._ensure_daemon(config))

    assert len(calls) == 1


def test_uart_lease_routes_are_exposed_by_mcp():
    import asyncio
    import gnd.mcp

    calls = []

    async def dispatch(cfg, route, **data):
        calls.append((route, data))
        return {"data": {"route": route}}

    server = gnd.mcp.create_server(object(), dispatch=dispatch)
    tools = asyncio.run(server.list_tools())
    names = {tool.name for tool in tools}
    assert {"release_uart", "acquire_uart"}.issubset(names)


def test_uart_only_session_can_be_constructed():
    from pathlib import Path

    from gnd.config import load_config
    from gnd.daemon.agent_tools import UartOnlySession

    config = load_config(Path(__file__).resolve().parents[2] / "config.yaml")
    values = config.model_dump()
    values["recipe"] = "linux-soc-uart"
    values["probe"] = None
    values["toolchain"] = None
    values["ssh"] = None
    session = UartOnlySession(type(config).model_validate(values))
    assert session.status()["board_id"] == config.board
