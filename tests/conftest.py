"""Make accidental hardware access fail closed in the offline suites."""
import pytest


@pytest.fixture(autouse=True)
def offline_guard(request, monkeypatch):
    if request.path.parent.name not in {"unit", "fake_probe"}:
        return
    from pyocd.core.helpers import ConnectHelper
    import serial
    from serial.tools import list_ports

    def forbidden(*args, **kwargs):
        pytest.fail("real hardware access is forbidden in offline tests")

    monkeypatch.setattr(ConnectHelper, "get_all_connected_probes", forbidden)
    monkeypatch.setattr(ConnectHelper, "session_with_chosen_probe", forbidden)
    monkeypatch.setattr(serial.Serial, "open", forbidden)
    monkeypatch.setattr(list_ports, "comports", forbidden)
