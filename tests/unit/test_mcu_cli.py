import pytest

from gnd import cli
from gnd.init import initialize_bench


@pytest.mark.parametrize("args,route,expected", [
    (["flash-elf", "firmware.elf", "--no-verify", "--sector-erase"], "flash",
     {"verify": False, "sector_erase": True}),
    (["reset", "--mode", "sysresetreq"], "reset", {"mode": "sysresetreq"}),
    (["peek", "0x20000000", "4", "--format", "u32"], "peek", {"addr": 0x20000000, "length": 4}),
    (["uart", "release"], "release_uart", {}),
    (["uart", "acquire"], "acquire_uart", {}),
])
@pytest.mark.parametrize("env", [False, True])
def test_cli_ipc(tmp_path, monkeypatch, args, route, expected, env):
    path = initialize_bench("generic-elf-uart", tmp_path, "board-01") / "config.yaml"
    calls = []

    def fake(cfg, name, **kwargs):
        assert cfg.config_path == path
        calls.append((name, kwargs))
        return {"operation": {}, "data": {"hex": "01000000"}}

    monkeypatch.setattr(cli, "request", fake)
    monkeypatch.setattr(cli.Recorder, "append", lambda *_: None)
    if env:
        monkeypatch.setenv("GND_CONFIG", str(path))
    assert cli.main([*args, "--board", "board-01", *([] if env else ["--config", str(path)])]) == 0
    assert calls[0][0] == route
    assert {**expected, "board_id": "board-01"}.items() <= calls[0][1].items()


def test_raw_stdout_and_bootstrap_without_config(tmp_path, monkeypatch, capsysbinary):
    monkeypatch.setenv("GND_CONFIG", str(tmp_path / "absent.yaml"))
    assert cli.main(["init", "--profile", "generic-elf-uart", "--output", str(tmp_path),
                     "--board-id", "board-01"]) == 0
    capsysbinary.readouterr()
    monkeypatch.setattr(cli, "request", lambda *a, **kw: {"operation": {}, "data": {"hex": "00ff"}})
    monkeypatch.setattr(cli.Recorder, "append", lambda *_: None)
    assert cli.main(["--config", str(tmp_path / "config.yaml"), "peek", "0", "2", "--format", "raw"]) == 0
    assert capsysbinary.readouterr().out == bytes([0, 255])
