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
