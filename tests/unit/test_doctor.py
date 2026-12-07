import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

from cmsis_pack_manager import Cache

from gnd.build.doctor import doctor
from gnd.config import load_config
from gnd.harbor.timing import Recorder


def test_daemon_doctor_runs_tool_again_after_executable_replacement(tmp_path, monkeypatch):
    @dataclass
    class LocalTools:
        arm_none_eabi_gcc: Path
        cmake: Path
        ninja: Path

    class TestRecorder(Recorder):
        def run(self, argv, *_args, **_kwargs):
            executable = Path(argv[0])
            invocations.append(executable.name)
            return SimpleNamespace(stdout=executable.read_text())

    class LocalCache(Cache):
        def __init__(self, silent, no_timeouts, json_path=None):
            super().__init__(silent, no_timeouts, json_path=json_path or tmp_path, data_path=tmp_path)

    def missing_probe(*_args, **_kwargs):
        raise AssertionError("USB enumeration cannot see a leased probe")

    monkeypatch.setattr("pyocd.core.helpers.ConnectHelper.get_all_connected_probes", missing_probe)
    monkeypatch.setattr("cmsis_pack_manager.Cache", LocalCache)
    pack_dir = tmp_path / "Keil" / "STM32H7xx_DFP"
    pack_dir.mkdir(parents=True)
    (pack_dir / "4.1.3.pack").touch()
    index = tmp_path / "index.json"
    index.write_text(json.dumps({
        "STM32H743VGTx": {"from_pack": {"vendor": "Keil", "pack": "STM32H7xx_DFP", "version": "4.1.3"}},
    }))
    tool_dir = tmp_path / "bin"
    tool_dir.mkdir()
    dll = tool_dir / "runtime.dll"
    dll.touch()
    executables = [tool_dir / name for name in ("gcc", "cmake", "ninja")]
    for executable in executables:
        executable.write_text("initial version")
    cfg = load_config().model_copy(update={"toolchain": LocalTools(*executables)})
    recorder = TestRecorder(tmp_path / "events.jsonl", "fake-daemon")
    invocations = []

    first = doctor(cfg, recorder, uart_status=True, probe_status=True)
    executables[1].write_text("updated CMake version")
    index.write_text("{}")
    second = doctor(cfg, recorder, uart_status=True, probe_status=False)

    assert first["checks"]["pack"]["ok"] is True
    assert second["checks"]["pack"]["ok"] is False
    assert first["checks"]["st_link"]["ok"] is True
    assert second["checks"]["st_link"]["ok"] is False
    assert first["checks"]["cmake"]["detail"] == "initial version"
    assert second["checks"]["cmake"]["detail"] == "updated CMake version"
    assert Counter(invocations) == {"cmake": 2, "gcc": 1, "ninja": 1}

    dll.unlink()
    doctor(cfg, recorder, uart_status=True, probe_status=True)
    assert Counter(invocations) == {"cmake": 3, "gcc": 2, "ninja": 2}
