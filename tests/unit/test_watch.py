from gnd.daemon.watch import format_event


def test_watch_formats_structured_timeline_lines():
    line = format_event({
        "timestamp": "2026-12-10T08:01:04Z",
        "channel": "ssh",
        "event_type": "ssh_stdout",
        "data": {"chunk": "up 2 days, 03:14, load average: 0.31\n"},
    })
    assert "SSH" in line
    assert "up 2 days, 03:14, load average: 0.31" in line


def test_watch_formats_completion_as_done():
    line = format_event({
        "timestamp": "2026-12-10T08:01:04Z",
        "channel": "system",
        "event_type": "command_completed",
        "data": {"returncode": 0},
    })
    assert line.endswith("returncode=0")
    assert "DONE" in line
