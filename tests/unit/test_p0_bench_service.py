import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


def test_external_config_and_environment_choose_state_dir(tmp_path, monkeypatch):
    from gnd.config import load_config

    config = tmp_path / "bench" / "config.yaml"
    config.parent.mkdir()
    config.write_text(
        "schema_version: 1\nboard: linux-board-01\nrecipe: linux-soc-uart\n"
        "serial:\n  port: COM6\n  baudrate: 115200\n  timeout_s: 0.02\n"
        "runtime:\n  python_executable: python\n  http_port: 18765\n  mirror_port: 7777\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GND_CONFIG", str(config))
    loaded = load_config()
    assert loaded.config_path == config.resolve()
    assert loaded.root == config.parent.resolve()
    assert loaded.state_dir == config.parent / ".gnd"


def test_schema_error_contains_expected_yaml_snippet(tmp_path):
    from gnd.config import ConfigError, load_config

    path = tmp_path / "bad.yaml"
    path.write_text("schema_version: 9\nboard: bad board\n", encoding="utf-8")
    with pytest.raises(ConfigError) as exc:
        load_config(path)
    assert "expected_schema_snippet" in str(exc.value)
    assert "linux-board-01" in str(exc.value)


def test_readonly_gate_allows_linux_runtime_without_build_facts(tmp_path):
    from gnd.board.fact_gate import fact_gate
    from gnd.config import load_config

    source = Path(__file__).resolve().parents[2] / "config.example.yaml"
    config = load_config(source)
    values = config.model_dump()
    values["board"] = "linux-board-01"
    values["recipe"] = "linux-soc-uart"
    values["probe"] = None
    values["toolchain"] = None
    values["serial"] = {"port": "COM6", "baudrate": 115200, "timeout_s": 0.02}
    values["boards"] = {}
    config = type(config).model_validate(values)
    config._root = tmp_path
    (tmp_path / "boards/linux-board-01").mkdir(parents=True)
    (tmp_path / "boards/linux-board-01/board_facts.yaml").write_text(
        "schema_version: 2\ntarget: linux-board-01\narchitecture: arm64\n"
        "serial_console: console\ntiming: {boot_timeout_s: 5}\n"
        "tools: {ssh: openssh}\nsafety: {mass_erase_allowed: false}\n",
        encoding="utf-8",
    )
    discovery = {"boards": {config.board: {"serial_status": "matched"}},
                 "tools": {"pyocd": {"available": False}}}
    report = fact_gate(config, mode="readonly", discovery=discovery)
    assert report["ok"]


def test_linux_ssh_gate_allows_uart_bootstrap_when_network_is_unreachable(tmp_path):
    from gnd.board.fact_gate import fact_gate
    from gnd.config import load_config

    source = Path(__file__).resolve().parents[2] / "config.example.yaml"
    config = load_config(source)
    values = config.model_dump()
    values["board"] = "linux-board-01"
    values["recipe"] = "linux-soc-ssh"
    values["probe"] = None
    values["toolchain"] = None
    values["ssh"] = {"alias": "linux-lab", "host": "192.0.2.10"}
    values["serial"] = {"port": "COM6", "baudrate": 115200, "timeout_s": 0.02}
    values["boards"] = {}
    config = type(config).model_validate(values)
    config._root = tmp_path
    facts_dir = tmp_path / "boards/linux-board-01"
    facts_dir.mkdir(parents=True)
    (facts_dir / "board_facts.yaml").write_text(
        "schema_version: 2\ntarget: linux-board-01\narchitecture: arm64\n"
        "serial_console: COM6\ntiming: {boot_timeout_s: 5}\n"
        "deploy: ssh\ntools: {ssh: openssh}\nsafety: {mass_erase_allowed: false}\n",
        encoding="utf-8",
    )
    discovery = {"boards": {config.board: {
        "serial_status": "matched", "ssh": {"status": "unreachable"},
        "tools": {"ssh": {"available": False}},
    }}}

    report = fact_gate(config, discovery=discovery)

    assert report["ok"]
    assert report["missing_facts"] == []


def test_linux_ssh_runtime_gate_without_discovery_keeps_uart_escape_hatch(tmp_path):
    from gnd.board.fact_gate import fact_gate
    from gnd.config import load_config

    config = load_config(Path(__file__).resolve().parents[2] / "config.example.yaml")
    values = config.model_dump()
    values.update({"board": "linux-board-01", "recipe": "linux-soc-ssh",
                   "probe": None, "toolchain": None,
                   "ssh": {"alias": "linux-lab", "host": "192.0.2.10"},
                   "serial": {"port": "COM6", "baudrate": 115200, "timeout_s": 0.02},
                   "boards": {}})
    config = type(config).model_validate(values)
    config._root = tmp_path
    board_dir = tmp_path / "boards/linux-board-01"
    board_dir.mkdir(parents=True)
    (board_dir / "board_facts.yaml").write_text(
        "schema_version: 2\ntarget: linux-board-01\narchitecture: arm64\n"
        "serial_console: COM6\ntiming: {boot_timeout_s: 5}\ndeploy: ssh\n"
        "tools: {ssh: openssh}\nsafety: {mass_erase_allowed: false}\n",
        encoding="utf-8",
    )

    report = fact_gate(config)

    assert report["ok"]


def test_readonly_gate_does_not_require_cross_compiler(tmp_path):
    from gnd.board.fact_gate import fact_gate
    from gnd.config import load_config

    config = load_config(Path(__file__).resolve().parents[2] / "config.example.yaml")
    values = config.model_dump()
    values["board"] = "linux-board-01"
    values["recipe"] = "linux-soc-ssh"
    values["probe"] = None
    values["toolchain"] = None
    values["serial"] = {"port": "COM6", "baudrate": 115200, "timeout_s": 0.02}
    values["ssh"] = {"alias": "linux-lab", "host": "192.0.2.10"}
    config = type(config).model_validate(values)
    config._root = tmp_path
    facts = tmp_path / "boards/linux-board-01/board_facts.yaml"
    facts.parent.mkdir(parents=True)
    facts.write_text(
        "schema_version: 2\ntarget: linux-board-01\narchitecture: arm64\n"
        "serial_console: console\ndeploy: /tmp/gnd\n"
        "timing: {boot_timeout_s: 5}\ntools: {ssh: openssh}\n"
        "safety: {mass_erase_allowed: false}\n",
        encoding="utf-8",
    )
    report = fact_gate(config, mode="readonly", discovery={"boards": {config.board: {
        "serial_status": "matched", "ssh": {"status": "unreachable"}}},
        "tools": {"ssh": {"available": True}}})
    assert "runtime.ssh.cross_compiler" not in report["missing_facts"]


def test_linux_uart_allowlist_opens_bootstrap_commands_when_ssh_is_down():
    from gnd.transport.ssh import SshAdapter

    assert SshAdapter.allowed_uart_command("ifconfig", ssh_reachable=False)
    assert not SshAdapter.allowed_uart_command("ifconfig", ssh_reachable=True)
    assert SshAdapter.allowed_uart_command("uname", ssh_reachable=True)
