"""Compatibility commands supplied by the bundled benchmark package."""
from pathlib import Path

from gnd.harbor.task import BASELINE_REWARD, TASK_ID


def register(subs):
    task = subs.add_parser("new-task")
    task.add_argument("task_id", nargs="?", default=TASK_ID)
    baseline = subs.add_parser("run-baseline")
    baseline.add_argument("mode", choices=BASELINE_REWARD)
    baseline.add_argument("--task-id", default=TASK_ID)
    baseline.add_argument("--agent-source", type=Path)
    baseline.add_argument("--agent-journal", type=Path)
    export = subs.add_parser("export-harbor")
    export.add_argument("--task-id", default=TASK_ID)
    for mode in BASELINE_REWARD:
        export.add_argument(f"--{mode}", required=True)
