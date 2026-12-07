import json
import os
import subprocess
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Literal
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

Phase = Literal["env_setup", "task_authoring", "build", "flash", "verify", "agent_loop", "export"]
PHASES = ("env_setup", "task_authoring", "build", "flash", "verify", "agent_loop", "export")


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Operation(StrictModel):
    name: str
    phase: Phase
    started_at: AwareDatetime = Field(strict=False)
    finished_at: AwareDatetime = Field(strict=False)
    elapsed_sec: float = Field(ge=0)
    tool_call_id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    subprocess_id: int | None
    process_id: int
    status: Literal["ok", "error"]
    response_bytes: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def check_bounds(self):
        wall = (self.finished_at - self.started_at).total_seconds()
        if wall < 0 or abs(wall - self.elapsed_sec) > 0.1:
            raise ValueError("operation UTC bounds do not match elapsed time")
        return self


@dataclass
class Running:
    subprocess_id: int | None = None
    response_bytes: int | None = None
    operation: Operation | None = None


class Recorder:
    def __init__(self, path: Path, session_id: str):
        self.path = path
        self.session_id = session_id
        self.lock = Lock()

    @contextmanager
    def span(self, name: str, phase: Phase):
        started_at = datetime.now(timezone.utc)
        start = time.perf_counter()
        handle = Running()
        status = "error"
        try:
            yield handle
            status = "ok"
        finally:
            elapsed = time.perf_counter() - start
            handle.operation = Operation(
                name=name, phase=phase, started_at=started_at,
                finished_at=datetime.now(timezone.utc), elapsed_sec=elapsed,
                session_id=self.session_id, tool_call_id=uuid4().hex,
                subprocess_id=handle.subprocess_id, process_id=os.getpid(), status=status,
                response_bytes=handle.response_bytes,
            )
            self.append(handle.operation)

    def append(self, operation: Operation | dict):
        row = Operation.model_validate(operation)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock, self.path.open("a", encoding="utf-8") as stream:
            stream.write(row.model_dump_json() + "\n")

    def run(self, argv: list[str], phase: Phase, *, cwd=None, env=None, timeout=60, check=True):
        with self.span(Path(argv[0]).stem, phase) as span:
            with subprocess.Popen(
                argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace",
            ) as child:
                span.subprocess_id = child.pid
                try:
                    stdout, _ = child.communicate(timeout=timeout)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.communicate()
                    raise
                result = subprocess.CompletedProcess(argv, child.returncode, stdout)
                if check and result.returncode:
                    raise RuntimeError(f"{Path(argv[0]).name} exited {result.returncode}\n{stdout}")
                return result

    def read(self) -> list[Operation]:
        if not self.path.exists():
            return []
        return [Operation.model_validate_json(line) for line in self.path.read_text(
            encoding="utf-8"
        ).splitlines()]


class ToolCall(StrictModel):
    tool_call_id: str
    function_name: str
    arguments: dict


class Step(StrictModel):
    step_id: int = Field(ge=1)
    source: Literal["agent"] = "agent"
    timestamp: AwareDatetime = Field(strict=False)
    message: str
    llm_call_count: Literal[0] = 0
    tool_calls: list[ToolCall] = Field(min_length=1, max_length=1)
    extra: Operation

    @model_validator(mode="after")
    def verify_tool(self):
        if self.timestamp != self.extra.started_at:
            raise ValueError("step timestamp must match observed start")
        if self.tool_calls[0].tool_call_id != self.extra.tool_call_id:
            raise ValueError("step timing must reference its tool call")
        return self


class Agent(StrictModel):
    name: str
    version: str


class FinalMetrics(StrictModel):
    total_steps: int = Field(ge=1)
    extra: dict


class Trajectory(StrictModel):
    schema_version: Literal["ATIF-v1.8"] = "ATIF-v1.8"
    session_id: str
    agent: Agent
    steps: list[Step] = Field(min_length=1)
    final_metrics: FinalMetrics
    extra: dict

    @model_validator(mode="after")
    def check_order(self):
        ids = set()
        previous = self.steps[0].timestamp
        for i, step in enumerate(self.steps, 1):
            if step.step_id != i or step.timestamp < previous or step.extra.tool_call_id in ids:
                raise ValueError("steps must be sequential in observed start order with unique calls")
            previous = step.timestamp
            ids.add(step.extra.tool_call_id)
        if self.final_metrics.total_steps != len(self.steps):
            raise ValueError("incorrect total_steps")
        return self


def make_trajectory(operations: list[Operation], run_id: str, task_id: str,
                    actor: str, report: dict) -> Trajectory:
    unique = {item.tool_call_id: item for item in operations}
    steps = [
        Step(step_id=i, timestamp=item.started_at, message=item.name,
             tool_calls=[ToolCall(tool_call_id=item.tool_call_id,
                                  function_name=item.name, arguments={})], extra=item)
        for i, item in enumerate(sorted(unique.values(), key=lambda s: s.started_at), 1)
    ]
    return Trajectory(
        session_id=run_id, agent=Agent(name=actor, version="0.1.0"),
        steps=steps, final_metrics=FinalMetrics(total_steps=len(steps), extra=report),
        extra={"task_id": task_id},
    )
