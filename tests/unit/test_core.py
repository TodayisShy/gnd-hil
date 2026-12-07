import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from gnd.build.builder import REQUIRED_FLAGS, check_flags, configure_command
from gnd.config import load_config
from gnd.harbor.task import validate_task_id
from gnd.harbor.timing import Operation, Recorder, Trajectory, make_trajectory
from gnd.verify.primitives import calculate_frequency, sample_window

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("hz", [1, 2, 5, 10, 15, 20])
def test_frequency(hz):
    assert calculate_frequency([2 + i / hz for i in range(6)]) == pytest.approx(hz)


def test_window_and_invalid_edges():
    assert [sample_window(hz) for hz in (1, 2, 20)] == [4.5, 2.25, 2.2]
    with pytest.raises(ValueError):
        calculate_frequency([1, 1, 2])


def test_command_and_flags(tmp_path):
    cfg = load_config(ROOT / "config.yaml")
    source, out = tmp_path / "src with spaces", tmp_path / "build with spaces"
    argv = configure_command(cfg, source, out)
    assert str(source) in argv
    assert str(out) in argv
    assert f"-DCMAKE_TOOLCHAIN_FILE={(source / 'cmake/arm-none-eabi.cmake').as_posix()}" in argv
    check_flags(list(REQUIRED_FLAGS))
    with pytest.raises(ValueError):
        check_flags([*REQUIRED_FLAGS, "-O0"])


def test_operation_observes_actual_time(tmp_path):
    recorder = Recorder(tmp_path / "events.jsonl", "offline")
    with recorder.span("measure", "verify"):
        pass
    with recorder.span("second", "verify"):
        pass
    rows = [json.loads(line) for line in recorder.path.read_text().splitlines()]
    first, second = [Operation.model_validate(row) for row in rows]
    assert first.started_at <= first.finished_at <= second.started_at
    assert first.tool_call_id != second.tool_call_id
    rows[0].pop("elapsed_sec")
    with pytest.raises(ValidationError):
        Operation.model_validate(rows[0])


def test_trajectory_validates_timing_and_rejects_unknown_step_fields(tmp_path):
    recorder = Recorder(tmp_path / "events.jsonl", "offline")
    with recorder.span("build", "build"):
        pass
    with recorder.span("SWD", "verify"):
        pass
    document = make_trajectory(recorder.read(), "test", "example-id", "fixture", {})
    payload = json.loads(document.model_dump_json())
    assert Trajectory.model_validate(payload).schema_version == "ATIF-v1.8"
    payload["steps"][0]["extra"].pop("elapsed_sec")
    with pytest.raises(ValidationError):
        Trajectory.model_validate(payload)
    payload = json.loads(document.model_dump_json())
    payload["steps"].reverse()
    with pytest.raises(ValidationError):
        Trajectory.model_validate(payload)


def test_build_key_changes_with_linker_flags_and_profile(tmp_path):
    from gnd.build.cache import cache_key

    ld = tmp_path / "board.ld"
    ld.write_text("flash = 1", encoding="ascii")
    key = cache_key(tmp_path, "gcc 14", REQUIRED_FLAGS, "pc13")
    assert cache_key(tmp_path, "gcc 15", REQUIRED_FLAGS, "pc13") != key
    assert cache_key(tmp_path, "gcc 14", (), "pc13") != key
    assert cache_key(tmp_path, "gcc 14", REQUIRED_FLAGS, "next") != key
    ld.write_text("flash = 2", encoding="ascii")
    assert cache_key(tmp_path, "gcc 14", REQUIRED_FLAGS, "pc13") != key


@pytest.mark.parametrize("bad", ["demo_harhor", "../bad", "UPPER", "harhor", "con", "ends-"])
def test_reject_invalid_task_directory(bad):
    with pytest.raises(ValueError):
        validate_task_id(bad)
