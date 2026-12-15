"""Make accidental hardware access fail closed in the offline suites."""
import pytest


@pytest.fixture(autouse=True)
def offline_guard(request, monkeypatch):
    if request.path.parent.name not in {"unit", "fake_probe"}:
        return
    from pyocd.core.helpers import ConnectHelper
    import serial
    import subprocess
    import socket
    from pathlib import Path
    from serial.tools import list_ports

    def forbidden(*args, **kwargs):
        pytest.fail("real hardware access is forbidden in offline tests")

    monkeypatch.setattr(ConnectHelper, "get_all_connected_probes", forbidden)
    monkeypatch.setattr(ConnectHelper, "session_with_chosen_probe", forbidden)
    monkeypatch.setattr(serial.Serial, "open", forbidden)
    monkeypatch.setattr(list_ports, "comports", forbidden)

    previous = subprocess.Popen.__init__
    connect = socket.socket.connect

    def guarded_process(self, argv, *args, **kwargs):
        command = argv[0] if isinstance(argv, (tuple, list)) else str(argv).split()[0]
        if Path(command).stem.lower() in {"ssh", "scp", "sftp"}:
            forbidden()
        return previous(self, argv, *args, **kwargs)

    def local_only(sock, address):
        if isinstance(address, tuple) and address[0] not in {"localhost", "127.0.0.1", "::1"}:
            forbidden()
        return connect(sock, address)

    monkeypatch.setattr(subprocess.Popen, "__init__", guarded_process)
    monkeypatch.setattr(socket.socket, "connect", local_only)
