import subprocess
import sys
from pathlib import Path

from gnd.board.fact_gate import fact_gate
from gnd.config import load_config


def test_help_does_not_load_hardware_dependencies():
    result = subprocess.run(
        [sys.executable, "-c", """
import sys

sys.modules["pyocd"] = None
from gnd.cli import main

main(["--help"])
"""],
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "usage: gnd" in result.stdout


def test_mcu_gate_does_not_search_for_tools_outside_its_recipe(monkeypatch):
    def unexpected_path_search(command):
        raise AssertionError(f"unexpected PATH search for {command}")

    monkeypatch.setattr("gnd.discovery.shutil.which", unexpected_path_search)
    cfg = load_config(Path(__file__).resolve().parents[2] / "config.yaml")
    gate = fact_gate(cfg, "mcu-cortex-m")

    assert gate["recipe"] == "mcu-cortex-m"


def test_kernel_cli_is_independent_of_evaluation_packages():
    result = subprocess.run([sys.executable, "-c", """
import sys
sys.modules["gnd.harbor"] = None
from gnd.daemon import server
from gnd.cli import main
main(["--help"])
"""], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert "flash-elf" in result.stdout and "watch" in result.stdout
    for command in ("new-task", "export-harbor", "run-baseline"):
        assert command not in result.stdout
