import json

import pytest
from pydantic import ValidationError

from gnd.timing import Operation, Recorder
from gnd.verify.primitives import calculate_frequency, sample_window


@pytest.mark.parametrize("hz", [1, 2, 5, 10, 15, 20])
def test_frequency(hz):
    assert calculate_frequency([2 + i / hz for i in range(6)]) == pytest.approx(hz)


def test_window_and_invalid_edges():
    assert [sample_window(hz) for hz in (1, 2, 20)] == [4.5, 2.25, 2.2]
    with pytest.raises(ValueError):
        calculate_frequency([1, 1, 2])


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


def test_build_key_changes_with_linker_flags_and_profile(tmp_path):
    from gnd.build.cache import cache_key

    ld = tmp_path / "board.ld"
    ld.write_text("flash = 1", encoding="ascii")
    key = cache_key(tmp_path, "gcc 14", ("-O2",), "base")
    assert cache_key(tmp_path, "gcc 15", ("-O2",), "base") != key
    assert cache_key(tmp_path, "gcc 14", (), "base") != key
    assert cache_key(tmp_path, "gcc 14", ("-O2",), "next") != key
    ld.write_text("flash = 2", encoding="ascii")
    assert cache_key(tmp_path, "gcc 14", ("-O2",), "base") != key
