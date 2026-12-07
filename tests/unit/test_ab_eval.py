import importlib.util
import hashlib
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


SCRIPT = Path(__file__).resolve().parents[2] / "scripts/run_ab_eval.py"
MODULE_SPEC = importlib.util.spec_from_file_location("run_ab_eval", SCRIPT)
ab_eval = importlib.util.module_from_spec(MODULE_SPEC)
MODULE_SPEC.loader.exec_module(ab_eval)


def fixture_event(elapsed, kind, **fields):
    return {"elapsed_sec": elapsed, "timestamp": "2026-12-05T00:00:00+00:00",
            "event": {"type": kind, **fields}}


def test_trace_records_real_calls_usage_and_overlapping_tool_spans():
    shell = {"type": "command_execution", "id": "item_0", "command": "compile"}
    mcp = {"type": "mcp_tool_call", "id": "item_1", "server": "gnd",
           "tool": "diagnose_target", "arguments": {"board_id": "bench"}}
    message = {"type": "agent_message", "id": "item_2", "text": "Fixed firmware."}
    usage = {"input_tokens": 110, "cached_input_tokens": 37, "output_tokens": 28}
    records = [
        fixture_event(0, "thread.started", thread_id="live-thread"),
        fixture_event(1, "turn.started"),
        fixture_event(3, "item.started", item=shell),
        fixture_event(4, "item.started", item=mcp),
        fixture_event(5, "item.completed", item={**shell, "aggregated_output": "修复", "exit_code": 0}),
        fixture_event(7, "item.completed", item={**mcp, "result": {"content": [{"type": "text", "text": "abc"}]}}),
        fixture_event(8, "item.completed", item=message),
        fixture_event(9, "turn.completed", usage=usage),
    ]

    trace, timing = ab_eval.convert_trace(records, "task-id", "test-model", "gnd_mcp")

    assert trace["session_id"] == "live-thread"
    assert trace["schema_version"] == "ATIF-v1.8"
    assert trace["final_metrics"]["total_prompt_tokens"] == 110
    assert trace["final_metrics"]["total_cached_tokens"] == 37
    assert trace["final_metrics"]["total_completion_tokens"] == 28
    assert [call["function_name"] for step in trace["steps"] for call in step.get("tool_calls", [])] == [
        "shell.command_execution", "daemon.diagnose_target"
    ]
    assert trace["steps"][0]["extra"]["response_bytes"] == 6
    assert trace["steps"][2]["message"] == "Fixed firmware."
    assert timing == {"turn_observed_sec": 8, "tool_observed_sec": 4, "turn_outside_tools_sec": 4}


def test_trace_leaves_timing_and_usage_unavailable_when_turn_fails():
    records = [fixture_event(0, "thread.started", thread_id="failed-thread"),
               fixture_event(1, "turn.started"), fixture_event(2, "turn.failed", error={"message": "auth"})]

    trace, timing = ab_eval.convert_trace(records, "task-id", "test-model", "baseline_raw_cli")

    assert timing["turn_observed_sec"] is None
    assert timing["turn_outside_tools_sec"] is None
    assert not any(key.endswith("tokens") for key in trace["final_metrics"])


def test_auth_preflight_accepts_custom_provider_when_login_status_is_not_logged_in(tmp_path, monkeypatch):
    provider_config = tmp_path / "config.toml"
    provider_config.write_text(
        'model_provider = "custom"\n[model_providers.custom]\n'
        'requires_openai_auth = false\nbase_url = "https://relay.example"\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(ab_eval.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(
        returncode=1 if args[0][1:3] == ["login", "status"] else 0,
        stdout=b"codex 0.174.0", stderr=b"Not logged in"))
    result = ab_eval.auth_preflight("codex", config_path=provider_config)
    assert result["provider_configured"] is True
    assert result["login_status"] == "not_logged_in"


def test_run_codex_passes_a_copy_of_current_environment(tmp_path, monkeypatch):
    captured = {}

    class Process:
        pid = 1
        returncode = 0
        stdout = []

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def wait(self, timeout):
            return None

        def poll(self):
            return self.returncode

    def popen(command, **kwargs):
        captured["env"] = kwargs["env"]
        captured["command"] = command
        return Process()

    monkeypatch.setattr(ab_eval.subprocess, "Popen", popen)
    monkeypatch.setattr(ab_eval, "capture_events", lambda *_args: None)
    monkeypatch.setenv("RELAY_BASE_URL", "https://relay.example")
    code, records, wall = ab_eval.run_codex(["codex", "exec"], tmp_path, tmp_path, "prompt", 1)
    assert code == 0
    assert captured["env"]["RELAY_BASE_URL"] == "https://relay.example"
    assert captured["env"] is not os.environ


def test_same_model_invocation_only_enables_gnd_on_treatment(tmp_path):
    dev_build = tmp_path / "dev-build"
    oracle = tmp_path / "task oracle"
    baseline = ab_eval.codex_command("codex", "same-model", "high", tmp_path / "a",
                                    dev_build=dev_build, private_paths=[oracle])
    treatment = ab_eval.codex_command("codex", "same-model", "high", tmp_path / "b",
                                     "bench python.exe", dev_build=dev_build, private_paths=[oracle])

    assert all({"--ephemeral", "--json", "same-model",
                'model_reasoning_effort="high"', 'default_permissions="hil-ab"'} <= set(command)
               for command in (baseline, treatment))
    assert "--ignore-user-config" not in baseline
    for command, workspace in ((baseline, tmp_path / "a"), (treatment, tmp_path / "b")):
        filesystem = next(arg for arg in command if arg.startswith("permissions.hil-ab.filesystem="))
        assert f'{json.dumps(oracle.as_posix())}="deny"' in filesystem
        assert f'{json.dumps(dev_build.as_posix())}="write"' in filesystem
        assert f'{json.dumps(workspace.as_posix())}="write"' in filesystem
    assert 'mcp_servers.gnd={command="python",args=["-c","pass"],enabled=false}' in baseline
    assert not any(item.startswith("mcp_servers.gnd.command=") for item in baseline)
    assert 'mcp_servers.gnd.command="bench python.exe"' in treatment
    assert 'mcp_servers.gnd.args=["-m","gnd.mcp"]' in treatment
    assert 'mcp_servers.gnd.default_tools_approval_mode="approve"' in treatment
    tool_setting = next(item for item in treatment if item.startswith("mcp_servers.gnd.enabled_tools="))
    assert set(json.loads(tool_setting.split("=", 1)[1])) == ab_eval.HIL_MCP_TOOLS
    assert baseline[-1] == treatment[-1] == "-"


def test_submission_patch_rejects_non_firmware_changes(tmp_path):
    original, edited = tmp_path / "original", tmp_path / "edited"
    for root in original, edited:
        (root / "Core/Src").mkdir(parents=True)
        (root / "CMakeLists.txt").write_text("valid", encoding="utf-8")
        (root / "Core/Src/main.c").write_text("before\n", encoding="utf-8")
    (edited / "Core/Src/main.c").write_text("after\n", encoding="utf-8")

    assert "-before\n+after\n" in ab_eval.submission_patch(original, edited)

    (edited / "CMakeLists.txt").write_text("modified build", encoding="utf-8")
    with pytest.raises(ValueError, match="CMakeLists.txt"):
        ab_eval.submission_patch(original, edited)


def test_runner_captures_jsonl_from_subprocess(tmp_path):
    child = [
        sys.executable, "-c",
        "import json, sys; print(json.dumps({'type': 'fixture', 'text': sys.stdin.read()}), flush=True)",
    ]
    exit_code, records, wall = ab_eval.run_codex(child, tmp_path, tmp_path, "prompt contents", 15)

    assert exit_code == 0
    assert records[0]["event"] == {"type": "fixture", "text": "prompt contents"}
    assert 0 <= records[0]["elapsed_sec"] <= wall
    assert json.loads((tmp_path / "events.jsonl").read_text(encoding="utf-8")) == records[0]


@pytest.mark.parametrize("invalid_baseline", [False, True])
def test_live_runner_seeds_identical_sources_and_verifies_each_candidate(tmp_path, monkeypatch, invalid_baseline):
    import gnd.config
    import gnd.daemon.ipc

    challenge = tmp_path / "tasks" / "fixture-task"
    (tmp_path / "boards").mkdir()
    (tmp_path / "templates").mkdir()
    source = challenge / "environment/repo"
    (source / "Core/Src").mkdir(parents=True)
    (source / "Core/Src/main.c").write_text("broken\n", encoding="utf-8")
    (source / "CMakeLists.txt").write_text("fixture\n", encoding="utf-8")
    (challenge / "instruction.md").write_text("Task prompt", encoding="utf-8")
    (challenge / "solution").mkdir()
    (challenge / "solution/fix.patch").write_text("private oracle", encoding="utf-8")
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    cfg = SimpleNamespace(root=tmp_path, board="fixture-board",
                          runtime=SimpleNamespace(mirror_port=5000, python_executable=sys.executable))
    history = []

    def fake_verify(config, route, *, board_id, spec, compact=False):
        assert config is cfg
        assert route == "verify_gate"
        assert board_id == cfg.board
        assert compact is False
        candidate = Path(spec["source_dir"])
        content = (candidate / "Core/Src/main.c").read_text(encoding="utf-8")
        history.append((candidate.parent.name, content.strip()))
        evidence_dir = tmp_path / "runs/verify-gate" / str(len(history))
        evidence_dir.mkdir(parents=True, exist_ok=True)
        evidence_path = evidence_dir / "evidence.json"
        evidence = {"passed": content != "broken\n", "reading": {"mode": "fixture"}}
        evidence_path.write_text(json.dumps(evidence), encoding="utf-8")
        return {"data": {**evidence, "evidence_path": str(evidence_path),
                         "evidence_sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest()}}

    def fake_codex(command, workspace, _agent_dir, prompt, _timeout):
        assert "Task prompt" in prompt
        assert "private oracle" not in prompt
        assert not (workspace / "solution").exists()
        assert not (workspace / ".git").exists()
        assert (workspace / "AGENTS.md").is_file() == (workspace.parent.name == "gnd_mcp")
        assert (workspace / ".agents/skills/hil-routing-guard/SKILL.md").is_file() == (
            workspace.parent.name == "gnd_mcp"
        )
        assert sum("mcp_servers.gnd.command" in arg for arg in command) == (workspace.parent.name == "gnd_mcp")
        profile = next(arg for arg in command if arg.startswith("permissions.hil-ab.filesystem="))
        assert f'{json.dumps(challenge.as_posix())}="deny"' in profile
        assert f'{json.dumps(git_dir.as_posix())}="deny"' in profile
        if workspace.parent.name == "baseline_raw_cli":
            assert "--journal raw-cli.jsonl" in prompt
            assert "'fixture-config.yaml'" in prompt or "fixture-config.yaml'" in prompt
            if invalid_baseline:
                (workspace / "CMakeLists.txt").write_text("invalid build edit\n", encoding="utf-8")
        (workspace / "Core/Src/main.c").write_text(f"{workspace.parent.name}\n", encoding="utf-8")
        return 0, [fixture_event(0, "thread.started", thread_id=workspace.parent.name),
                   fixture_event(1, "turn.started"), fixture_event(2, "turn.completed", usage={})], 2.4

    def fake_cli(command, **_kwargs):
        assert command[1:] in (["login", "status"], ["--version"])
        return SimpleNamespace(returncode=0, stdout=b"codex fixture", stderr=b"")

    monkeypatch.setattr(gnd.config, "load_config", lambda _path: cfg)
    monkeypatch.setattr(gnd.daemon.ipc, "request", fake_verify)
    monkeypatch.setattr(ab_eval.subprocess, "run", fake_cli)
    monkeypatch.setattr(ab_eval, "check_windows_profile", lambda *_args: None)
    monkeypatch.setattr(ab_eval.shutil, "which", lambda name: name if name == "fixture-codex" else None)
    monkeypatch.setattr(ab_eval, "run_codex", fake_codex)
    run_dir = tmp_path / "runs" / "ab"
    args = SimpleNamespace(codex="fixture-codex", config=tmp_path / "fixture-config.yaml", task_dir=challenge,
                           run_dir=run_dir, raw_guide=None, mcp_guide=None, verify_spec=None,
                           model="same-model", reasoning_effort="high", timeout=30)

    ab_eval.run_live(args)

    expected = [("baseline_raw_cli", "broken")]
    if not invalid_baseline:
        expected.append(("baseline_raw_cli", "baseline_raw_cli"))
    assert history == [*expected, ("gnd_mcp", "broken"), ("gnd_mcp", "gnd_mcp")]
    baseline_rate = "Unavailable" if invalid_baseline else "1.000"
    assert f"| pass_rate | {baseline_rate} | 1.000 |" in (run_dir / "report.md").read_text(encoding="utf-8")
    for group in ab_eval.GROUPS:
        if group == "baseline_raw_cli" and invalid_baseline:
            result = json.loads((run_dir / group / "result.json").read_text(encoding="utf-8"))
            assert result["status"] == "invalid_submission"
            assert result["physical"] is False
            continue
        evidence = json.loads((run_dir / group / "verifier/hw_evidence.json").read_text(encoding="utf-8"))
        assert evidence == {"passed": True, "reading": {"mode": "fixture"}}


def test_isolated_copy_preserves_original_git_deny_path(tmp_path):
    root = tmp_path / "original"
    root.mkdir()
    (root / ".git").mkdir()
    (root / "boards").mkdir()
    (root / "templates").mkdir()
    cfg = root / "config.yaml"
    cfg.write_text("board: test\n", encoding="utf-8")
    task = root / "tasks" / ab_eval.DMA_TASK
    source = task / "environment/repo"
    source.mkdir(parents=True)
    (source / "CMakeLists.txt").write_text("test\n", encoding="utf-8")
    (task / "instruction.md").write_text("Task prompt\n", encoding="utf-8")
    (task / "solution").mkdir()
    (task / "solution/fix.patch").write_text("private oracle", encoding="utf-8")
    destination = tmp_path / "isolated"
    assert ab_eval.prepare_isolated(cfg, destination) == destination / "config.yaml"
    assert root / ".git" in ab_eval.original_private_paths(destination)
    assert not (destination / ".git").exists()
    assert not (destination / "tasks" / ab_eval.DMA_TASK / "solution").exists()
