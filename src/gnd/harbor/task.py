import difflib
import os
import re
import shutil
import tomllib
from pathlib import Path
from tempfile import TemporaryDirectory

from gnd.build.cache import source_files
from gnd.verify.dma_task import DMA_TASK_ID, stage_dma_task

TASK_ID = "stm32h743-pc13-led-freq-002"
BASELINE_REWARD = {"nop": 0, "oracle": 1, "agent": 1}
BOARD_HEADER = Path("Core/Inc/board_config.h")
VERIFIER_EDITABLE_FILES = (Path("Core/Src/main.c"), BOARD_HEADER)
WINDOWS_DEVICES = {"con", "prn", "aux", "nul", *(f"{p}{i}" for p in ("com", "lpt") for i in range(1, 10))}


def validate_task_id(value: str) -> str:
    if (not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", value)
            or len(value) > 96 or value in WINDOWS_DEVICES or "harhor" in value.split("-")):
        raise ValueError(f"invalid task_id: {value!r}")
    return value


def task_path(config, task_id):
    return config.root / "tasks" / validate_task_id(task_id)


def load_task(config, task_id: str) -> Path:
    task = task_path(config, task_id)
    metadata = tomllib.loads((task / "task.toml").read_text(encoding="utf-8"))["metadata"]
    if metadata["task_id"] != task.name or metadata["board"] != config.board:
        raise ValueError("task directory, task_id and board metadata must match")
    return task


def copy_sources(source: Path, dest: Path):
    files = list(source_files(source))
    if Path(source, "CMakeLists.txt") not in files:
        raise ValueError("no source project found")
    for src in files:
        dst = dest / src.relative_to(source)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)


def copy_verifier_sources(config, candidate: Path, dest: Path):
    template = config.root / "templates/stm32h743-base-template"
    copy_sources(template, dest)
    for relative in VERIFIER_EDITABLE_FILES:
        source = candidate / relative
        if source.resolve(strict=True) != source or not source.is_file():
            raise ValueError(f"invalid candidate firmware source: {relative}")
        shutil.copyfile(source, dest / relative)


def apply_solution_patch(source: Path, patch: Path, recorder, *, check_only: bool = False):
    # Git treats paths relative to its worktree if it discovers the parent GND repo.
    env = {k: v for k, v in os.environ.items() if k.upper() not in {
        "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
    }}
    env["GIT_CEILING_DIRECTORIES"] = str(source.resolve().parent)
    flags = ["--check"] if check_only else []
    recorder.run(["git", "apply", *flags, "--", str(patch.resolve())],
                 "task_authoring", cwd=source, env=env)


def set_transitions(source: Path, transitions: int) -> None:
    header = source / BOARD_HEADER
    content = header.read_text(encoding="utf-8")
    patched, count = re.subn(
        r"(?m)^(#define LED_TRANSITIONS_PER_PERIOD )\d+U$",
        lambda m: f"{m[1]}{transitions}U", content,
    )
    if count != 1:
        raise ValueError("expected exactly one timer divisor definition")
    header.write_text(patched, encoding="utf-8", newline="\n")


def new_task(config, task_id: str) -> Path:
    dest = task_path(config, task_id)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        raise FileExistsError(dest)
    template = config.root / "templates/stm32h743-base-template"
    with TemporaryDirectory(dir=dest.parent, prefix=".create-") as folder:
        stage = Path(folder) / task_id
        source = stage / "environment/repo"
        copy_sources(template, source)
        solution = stage / "solution"
        solution.mkdir()
        if task_id == DMA_TASK_ID:
            stage_dma_task(config.root, stage)
        else:
            set_transitions(source, 1)
            fixed = (template / BOARD_HEADER).read_text(encoding="utf-8")
            relative = BOARD_HEADER.as_posix()
            changes = difflib.unified_diff(
                (source / BOARD_HEADER).read_text(encoding="utf-8").splitlines(keepends=True),
                fixed.splitlines(keepends=True), fromfile=f"a/{relative}", tofile=f"b/{relative}",
            )
            (solution / "fix.patch").write_text("".join(changes), encoding="utf-8", newline="\n")
        (solution / "solve.sh").write_text(
            '#!/bin/sh\nset -eu\ncd "${GND_TASK_SOURCE:-/app}"\ngit apply /solution/fix.patch\n',
            encoding="ascii", newline="\n",
        )
        for name in ("task.toml", "instruction.md"):
            if (stage / name).exists():
                continue
            content = (config.root / "harbor" / f"{name}.j2").read_text(encoding="utf-8")
            for key, value in {"task_id": task_id, "board": config.board}.items():
                content = content.replace(f"{{{{ {key} }}}}", value)
            (stage / name).write_text(content, encoding="utf-8", newline="\n")
        (stage / "environment" / "Dockerfile").write_text(
            "FROM debian:bookworm-slim\nRUN apt-get update && apt-get install -y git cmake ninja-build gcc-arm-none-eabi\n"
            "WORKDIR /app\nCOPY repo/ /app/\n", encoding="ascii", newline="\n",
        )
        tests = stage / "tests"
        tests.mkdir()
        # The native host, not the agent's container, owns the hardware and reward.
        (tests / "test.sh").write_text(
            '#!/bin/sh\nset -eu\n'
            'test -n "${GND_NATIVE_HIL_REWARD:-}"\n'
            'mkdir -p /logs/verifier\n'
            'cp "$GND_NATIVE_HIL_REWARD" /logs/verifier/reward.txt\n',
            encoding="ascii", newline="\n",
        )
        (tests / "README.md").write_text(
            "Native HIL evaluation is run by gnd run-baseline on the provisioned host. "
            "The job adapter must mount its verifier-owned reward file read-only and set "
            "GND_NATIVE_HIL_REWARD. Keep it outside the agent workspace.\n",
            encoding="utf-8",
        )
        stage.rename(dest)
    return dest
