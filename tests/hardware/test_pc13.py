import os

import pytest

from gnd.config import load_config
from gnd.daemon.server import request

pytestmark = [
    pytest.mark.hardware,
    pytest.mark.skipif(os.environ.get("GND_RUN_HARDWARE") != "1", reason="opt in to board I/O"),
]


def test_running_firmware_pc13_six_points():
    cfg = load_config()
    session_id = request(cfg, "status")["data"]["session_id"]
    for hz in (1, 2, 5, 10, 15, 20):
        point = request(cfg, "measure", hz=hz)["data"]
        assert point["session_id"] == session_id
        assert point["mode"] == "swd_idr"
        assert point["sample_rate_hz"] >= 100
        assert point["error_pct"] <= 3
