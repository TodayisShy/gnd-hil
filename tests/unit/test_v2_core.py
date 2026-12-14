from pathlib import Path
import asyncio
import json

import pytest

def test_hygiene_persists_full_clean_log_and_caps_utf8(tmp_path):
    from gnd.hygiene import clean_output

    result = clean_output("\x1b[31mHEAD\x1b[0m" + "调试" * 4000 + "TAIL", tmp_path)
    assert result["truncated"]
    assert len(result["text"].encode()) <= 8192
    assert result["text"].startswith("HEAD") and result["text"].endswith("TAIL")
    assert Path(result["log_path"]).read_text(encoding="utf-8") == "HEAD" + "调试" * 4000 + "TAIL"


def test_parse_windows_compiler_and_cmake_locations():
    from gnd.hygiene import compiler_diagnostics

    result = compiler_diagnostics(
        "X:/fixture workspace/main.c:8:11: fatal error: missing header\n"
        "CMake Error at CMakeLists.txt:24 (target_link_libraries):\n  invalid target\n"
    )
    assert result == [
        {"file": "X:/fixture workspace/main.c", "line": 8, "col": 11, "severity": "fatal error",
         "message": "missing header"},
        {"file": "CMakeLists.txt", "line": 24, "col": None, "severity": "error",
         "message": "invalid target"},
    ]


def test_probe_uid_redaction_is_stable_and_idempotent():
    from gnd.hygiene import probe_alias, redact

    uid = "ABC123"
    sample = {"probe_uid": uid, "text": "probe abc123 attached"}
    masked = redact(sample, (uid,))
    assert masked["probe_uid"] == probe_alias(uid)
    assert masked["text"] == "probe " + probe_alias(uid) + " attached"
    assert redact(masked, (uid,)) == masked


def test_silent_mcu_fault_is_classified_from_live_swd():
    from gnd.daemon.boot import classify_mcu

    snapshot = {"registers": {"PC": 0x08001000, "xPSR": 0x01000003, "CFSR": 0x8200}}
    assert classify_mcu([snapshot]) == "MCU_HARDFAULT"


def test_identical_live_pc_without_instruction_does_not_prove_loop():
    from gnd.daemon.boot import classify_mcu

    snapshot = {"registers": {"PC": 0x08001000, "xPSR": 0x01000000, "CFSR": 0}}
    assert classify_mcu([snapshot, snapshot]) == "TIMEOUT_SILENT"


def test_mcp_tools_have_board_aware_schemas_and_forward():
    pytest.importorskip("mcp")
    from gnd.mcp import create_server

    async def dispatch(cfg, route, **data):
        assert cfg == "fixture"
        return {"data": {"route": route, **data}}

    async def scenario():
        server = create_server("fixture", dispatch)
        tools = {tool.name: tool.inputSchema for tool in await server.list_tools()}
        assert set(tools) == {
                "inspect_bench", "build_and_deploy", "release_uart", "acquire_uart",
                "interact_and_watch", "diagnose_target", "verify_gate",
        }
        assert tools["build_and_deploy"]["required"] == ["board_id", "source_dir"]
        assert tools["verify_gate"]["required"] == ["board_id", "spec"]
        call = await server.call_tool("interact_and_watch", {
            "board_id": "lab", "channel": "uart", "command": "SET_HZ 5",
            "wait_pattern": "OK HZ=5",
        })
        output = call[1] if isinstance(call, tuple) else json.loads(call[0].text)
        assert output["route"] == "interact_and_watch"
        assert output["wait_pattern"] == "OK HZ=5"

    asyncio.run(scenario())
