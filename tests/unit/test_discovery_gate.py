from types import SimpleNamespace

import pytest

from gnd.config import load_config


def test_serial_binding_survives_com_change_and_reports_daemon_ownership(monkeypatch):
    from gnd.discovery import scan

    cfg = load_config()
    cfg = type(cfg).model_validate({**cfg.model_dump(), "binding": {"usb_serial": "UART-serial"}})
    port = SimpleNamespace(device="COM12", description="USB UART", vid=0x1A86, pid=0x7523,
                           serial_number="UART-serial", location="2-1.1")
    monkeypatch.setattr("gnd.discovery.list_ports.comports", lambda: [port])
    monkeypatch.setattr("gnd.discovery._connected_probes", lambda: [])
    result = scan(cfg, occupied_serial_ports={"com12"})
    assert result["boards"][cfg.board]["serial_port"] == "COM12"
    assert result["serial_ports"][0]["occupancy"] == "daemon"
    assert result["serial_ports"][0]["vid"] == 0x1A86
    assert "UART-serial" not in str(result)


def test_hashed_usb_binding_rejects_replacement_at_same_com(monkeypatch):
    from gnd.discovery import resolve_serial_port, scan

    cfg = load_config()
    cfg = type(cfg).model_validate({**cfg.model_dump(), "binding": {}})
    original = SimpleNamespace(device="COM11", description="USB UART", vid=0x10C4, pid=0xEA60,
                               serial_number="bench-adapter", location="2-1")
    monkeypatch.setattr("gnd.discovery.list_ports.comports", lambda: [original])
    monkeypatch.setattr("gnd.discovery._connected_probes", lambda: [])
    fingerprint = scan(cfg)["serial_ports"][0]["fingerprint"]
    bound = type(cfg).model_validate({**cfg.model_dump(), "binding": {"usb_fingerprint": fingerprint}})
    moved = SimpleNamespace(**{**vars(original), "device": "COM12", "location": "3-1"})
    replacement = SimpleNamespace(**{**vars(original), "serial_number": "replacement"})
    monkeypatch.setattr("gnd.discovery.list_ports.comports", lambda: [replacement, moved])
    assert resolve_serial_port(bound) == "COM12"
    monkeypatch.setattr("gnd.discovery.list_ports.comports", lambda: [replacement])
    assert resolve_serial_port(bound) is None


def test_scan_rejects_ambiguous_usb_binding(monkeypatch):
    from gnd.discovery import resolve_serial_port, scan

    cfg = load_config()
    cfg = type(cfg).model_validate({**cfg.model_dump(), "binding": {"usb_serial": "same"}})
    ports = [SimpleNamespace(device=name, description="UART", vid=None, pid=None,
                             serial_number="same", location=None) for name in ("COM3", "COM4")]
    monkeypatch.setattr("gnd.discovery.list_ports.comports", lambda: ports)
    monkeypatch.setattr("gnd.discovery._connected_probes", lambda: [])
    assert scan(cfg)["boards"][cfg.board]["serial_status"] == "ambiguous"
    assert resolve_serial_port(cfg) is None


def test_probe_metadata_skips_daemon_lease_and_omits_raw_uid(monkeypatch):
    from gnd.discovery import scan

    class LeasedProbe:
        unique_id = "private-probe-uid"
        description = f"ST-Link ({unique_id})"

        @property
        def associated_board_info(self):
            pytest.fail("probe metadata might touch daemon-owned USB handle")

    cfg = load_config()
    values = cfg.model_dump()
    values["probe"]["uid"] = values["binding"]["probe_uid"] = LeasedProbe.unique_id
    cfg = type(cfg).model_validate(values)
    monkeypatch.setattr("gnd.discovery.list_ports.comports", lambda: [])
    monkeypatch.setattr("gnd.discovery._connected_probes", lambda: [LeasedProbe()])
    result = scan(cfg, probe=True, leased_probe_uids={"PRIVATE-PROBE-UID"})
    assert result["probes"][0]["occupancy"] == "daemon"
    assert result["boards"][cfg.board]["probe_fingerprint"] == result["probes"][0]["fingerprint"]
    assert LeasedProbe.unique_id not in str(result)


def test_live_swd_identifies_leased_probe_hidden_from_usb_scan(monkeypatch):
    from gnd.discovery import scan

    cfg = load_config()
    monkeypatch.setattr("gnd.discovery.list_ports.comports", lambda: [])
    monkeypatch.setattr("gnd.discovery._connected_probes", lambda: [])
    leases = {"leased_probe_uids": [cfg.probe.uid]}
    assert scan(cfg, **leases)["boards"][cfg.board]["probe_status"] == "missing"
    result = scan(cfg, swd_verified_probe_uids=[cfg.probe.uid], **leases)
    bound = result["boards"][cfg.board]
    assert bound["probe_status"] == "matched" and bound["swd_verified"]
    assert result["probes"][0]["metadata_status"] == "live_swd"
    assert cfg.probe.uid not in str(result)


def test_linux_board_separates_uart_and_ssh_from_primary_board(monkeypatch):
    from gnd.discovery import scan

    phase_one = load_config()
    cfg = type(phase_one).model_validate({**phase_one.model_dump(), "boards": {
        "soc": {"recipe": "linux-soc-ssh", "serial": {"port": "COM8", "baudrate": 57600, "timeout_s": 0.02},
                 "ssh": {"alias": "linux-lab", "host": "lab.example", "port": 2222}},
    }})
    assert cfg.for_board("soc").serial.port == "COM8"
    assert cfg.for_board("soc").probe is None
    assert cfg.for_board(phase_one.board).probe.target == phase_one.probe.target
    monkeypatch.setattr("gnd.discovery.list_ports.comports", lambda: [])
    monkeypatch.setattr("gnd.discovery._connected_probes", lambda: [])

    def connect(address, *, timeout):
        assert address == ("lab.example", 2222)
        assert timeout <= 2
        return SimpleNamespace(close=lambda: None)

    monkeypatch.setattr("gnd.discovery.socket.create_connection", connect)
    result = scan(cfg, check_ssh=True)
    assert result["boards"]["soc"]["ssh"]["reachable"] is True
    assert result["boards"]["soc"]["ssh"]["alias"] == "linux-lab"


def test_selected_board_keeps_original_board_available():
    original = load_config()
    cfg = type(original).model_validate({**original.model_dump(), "boards": {"other": {"recipe": "jtag-generic"}}})
    selected = cfg.for_board("other")
    assert selected.board_ids == ("other", original.board)
    assert selected.for_board(original.board).serial == original.serial


def test_board_probe_binding_must_match_mcu_transport():
    cfg = load_config()
    with pytest.raises(ValueError, match="probe UID"):
        type(cfg).model_validate({**cfg.model_dump(), "binding": {"probe_uid": "wrong-probe"}})


@pytest.mark.parametrize("alias", ["192.0.2.1", "lab.example", "12345"])
def test_ssh_config_requires_an_alias_separate_from_discovery_host(alias):
    from gnd.config import SSHConfig

    with pytest.raises(ValueError):
        SSHConfig(alias=alias, host="lab.example")


def test_generic_jtag_recipe_requires_probe_binding(tmp_path):
    from gnd.board.fact_gate import fact_gate, write_facts

    original = load_config()
    cfg = type(original).model_validate({**original.model_dump(), "boards": {"jtag": {"recipe": "jtag-generic"}}})
    cfg._root = tmp_path
    write_facts(cfg, {"target": "example", "probe_interface": "jtag", "tools": {"openocd": "0.12"},
                      "safety": {"mass_erase_allowed": False}},
                board_id="jtag")
    report = fact_gate(cfg.for_board("jtag"), discovery={"tools": {"openocd": {"available": True}}})
    assert report["missing_facts"] == ["runtime.probe"]


def test_gate_reports_only_missing_facts_and_how_to_confirm_them(tmp_path):
    from gnd.board.fact_gate import fact_gate, set_fact

    cfg = load_config()
    cfg._root = tmp_path
    set_fact(cfg, cfg.board, "mcu", "STM32H743VGT6")
    result = fact_gate(cfg)
    assert result["status"] == "NEEDS_DEVELOPER_INPUT"
    assert result["verified_facts"]["mcu"] == "STM32H743VGT6"
    assert "mcu" not in result["missing_facts"]
    assert "clock_hz" in result["missing_facts"]
    assert all({"field", "reason", "how_to_check"} <= q.keys() for q in result["developer_questions"])


def test_fact_update_preserves_prior_document_on_invalid_input(tmp_path):
    from gnd.board.fact_gate import load_facts, set_fact

    cfg = load_config()
    cfg._root = tmp_path
    path = set_fact(cfg, cfg.board, "memory.flash", {"base": 0x08000000, "size": 1048576})
    before = path.read_bytes()
    with pytest.raises(ValueError):
        set_fact(cfg, cfg.board, "memory.flash.size", 0)
    assert path.read_bytes() == before
    assert load_facts(cfg).memory["flash"].size == 1048576


def test_shipped_facts_preserve_phase_one_and_cover_d2_sram():
    from gnd.board.fact_gate import fact_gate
    from gnd.board.facts import load_board

    cfg = load_config()
    facts, profile = load_board(cfg)
    assert profile.input_register in facts.registers
    assert facts.memory["d2_sram"].base == 0x30000000
    assert facts.memory["d2_sram"].size == 294912
    report = fact_gate(cfg)
    assert report["safety_redlines"]["protected_pins"] == ["PA13", "PA14"]
    assert report["safety_redlines"]["forbidden_writes"] == ["PWR_CR3"]


def test_recipe_requires_selected_probe_and_tool_when_discovery_supplied():
    from gnd.recipes import get_recipe, validate_recipe

    cfg = load_config()
    assert get_recipe("jtag-generic").id == "jtag-generic"
    result = validate_recipe(cfg, discovery={"tools": {"pyocd": {"available": False}},
                                             "boards": {cfg.board: {"probe_status": "missing"}}})
    assert result["ok"] is False
    assert {"runtime.probe", "tools.pyocd"} <= set(result["missing_facts"])
