import shutil
from pathlib import Path
from zipfile import ZipFile

import pytest

from gnd.config import load_config
from gnd.harbor.export import BASELINE_REWARD, export_harbor, run_baseline
from gnd.harbor.task import TASK_ID, apply_solution_patch, copy_sources, new_task, set_transitions
from gnd.harbor.timing import Recorder, Trajectory

ROOT = Path(__file__).resolve().parents[2]


def test_task_patch_and_export_round_trip(tmp_path, monkeypatch):
    """Exercise format and gates in a temporary tree with explicit test doubles."""
    shutil.copyfile(ROOT / "config.yaml", tmp_path / "config.yaml")
    for directory in ("templates", "boards", "harbor"):
        shutil.copytree(ROOT / directory, tmp_path / directory)
    config = load_config(tmp_path / "config.yaml")
    task = new_task(config, TASK_ID)
    before = task / "environment/repo"
    patch = task / "solution/fix.patch"
    apply_solution_patch(before, patch, Recorder(tmp_path / "patch.jsonl", "test"), check_only=True)

    daemon = Recorder(tmp_path / "fixture-daemon.jsonl", "test-fixture")
    current = 0

    def fake_build(_cfg, source, _recorder, *, clean_dir):
        nonlocal current
        clean_dir.mkdir()
        elf = clean_dir / "app.elf"
        elf.write_bytes(b"test fixture only")
        header = (source / "Core/Inc/board_config.h").read_text(encoding="utf-8")
        current = 1 if "PERIOD 1U" in header else 2
        return elf

    def fake_request(_cfg, route, **_data):
        with daemon.span(f"daemon.{route}", "verify") as handle:
            session = {"session_id": "test-fixture"}
            result = session
            if route == "verify":
                rows = []
                for i, hz in enumerate((1, 2, 5, 10, 15, 20)):
                    measured = hz if current == 2 else hz / 2
                    rows.append({**session, "mode": "swd_idr", "target_hz": hz,
                                 "sample_rate_hz": 300.0, "error_pct": 100 * abs(hz - measured) / hz,
                                 "rising_ts": [i * 10, i * 10 + 1 / measured]})
                result = {"samples": rows, "flash": session, "registers": {}, "operations": []}
        return {"data": result, "operation": handle.operation.model_dump(mode="json")}

    monkeypatch.setattr("gnd.harbor.export.build", fake_build)
    monkeypatch.setattr("gnd.harbor.export.request", fake_request)
    agent_source = tmp_path / "agent"
    copy_sources(before, agent_source)
    set_transitions(agent_source, 2)
    journal = Recorder(tmp_path / "agent.jsonl", "agent-fixture")
    with journal.span("diagnose_test_fixture", "agent_loop"):
        pass
    ids = {}
    for mode, reward in BASELINE_REWARD.items():
        arguments = (agent_source, journal.path) if mode == "agent" else ()
        trial = run_baseline(config, TASK_ID, mode, *arguments)
        assert trial["trial"]["reward"] == reward
        ids[mode] = trial["trial"]["run_id"]

    result = export_harbor(config, TASK_ID, ids, Recorder(tmp_path / "export.jsonl", "export-fixture"))
    with ZipFile(result["package"]) as archive:
        assert f"tasks/{TASK_ID}/solution/fix.patch" in archive.namelist()
        for run_id in ids.values():
            trajectory = Trajectory.model_validate_json(archive.read(f"runs/{run_id}/agent/trajectory.json"))
            assert trajectory.final_metrics.extra["export_sec"] > 0
            assert len(trajectory.final_metrics.extra["point_gap_seconds"]) == 5
    with pytest.raises(FileExistsError):
        export_harbor(config, TASK_ID, ids, Recorder(tmp_path / "second.jsonl", "export-fixture"))
    Path(result["package"]).unlink()
