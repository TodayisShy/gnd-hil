import shlex
import subprocess
import sys
from pathlib import Path

from gnd.config import load_config


ROOT = Path(__file__).resolve().parents[2]


def test_skill_discovery_and_offline_commands(tmp_path):
    cfg = load_config(ROOT / "config.yaml")
    gcc = cfg.toolchain.arm_none_eabi_gcc
    source = tmp_path / "app.c"
    source.write_text("int main(void) { return 0; }\n", encoding="ascii")
    subprocess.run([str(gcc), "-g", "-nostdlib", "-Wl,-Ttext=0x08000000,-e,main",
                    str(source), "-o", "app.elf"], cwd=tmp_path, check=True, timeout=15)

    commands = []
    cards = sorted((ROOT / "skills").glob("*/SKILL.md"))
    assert len(cards) == 4
    for card in cards:
        lines = card.read_text(encoding="utf-8").splitlines()
        assert len(lines) < 90
        for directory in (".agents", ".claude"):
            discoverable = ROOT / directory / "skills" / card.parent.name / "SKILL.md"
            assert lines[1] in discoverable.read_text(encoding="utf-8")
        commands.extend(shlex.split(line) for line in lines if line.startswith(
            ("arm-none-eabi-", "python -m pyocd ")
        ))

    assert len(commands) == 5
    for program, *args in commands:
        path = sys.executable if program == "python" else str(gcc.with_name(program + gcc.suffix))
        result = subprocess.run([path, *args], cwd=tmp_path, capture_output=True, timeout=15)
        assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
