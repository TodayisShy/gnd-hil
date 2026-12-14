from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from uuid import uuid4


def _safe_target(root: Path, remote_path: str) -> Path:
    relative = remote_path.lstrip("/")
    target = (root / relative).resolve()
    if not target.is_relative_to(root.resolve()):
        raise ValueError("file path escapes the configured NFS root")
    return target


class NfsFileTransfer:
    def __init__(self, root: Path, *, event_sink=None):
        self.root = root.resolve()
        self.event_sink = event_sink

    def _event(self, event_type, data):
        if self.event_sink is not None:
            self.event_sink({"event_type": event_type, "data": data})

    def push(self, source: Path, remote_path: str, *, operation_id: str = "system") -> dict:
        source = source.resolve(strict=True)
        target = _safe_target(self.root, remote_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        started = time.perf_counter()
        size = source.stat().st_size
        self._event("file_transfer", {"operation_id": operation_id, "direction": "push",
                                       "bytes": size, "destination": remote_path})
        temporary = target.parent / f".gnd-{uuid4().hex}"
        try:
            shutil.copyfile(source, temporary)
            os.replace(temporary, target)
        except BaseException as exc:
            temporary.unlink(missing_ok=True)
            self._event("transport_error", {"operation_id": operation_id, "error": str(exc)})
            raise
        result = {"mode": "nfs", "atomic": True, "bytes": size,
                  "destination": remote_path, "elapsed_s": round(time.perf_counter() - started, 3)}
        self._event("command_completed", {"operation_id": operation_id, **result})
        return result

    def pull(self, remote_path: str, destination: Path, *, operation_id: str = "system") -> dict:
        source = _safe_target(self.root, remote_path)
        destination = destination.resolve()
        destination.parent.mkdir(parents=True, exist_ok=True)
        started = time.perf_counter()
        shutil.copyfile(source, destination)
        result = {"mode": "nfs", "bytes": destination.stat().st_size,
                  "source": remote_path, "destination": str(destination),
                  "elapsed_s": round(time.perf_counter() - started, 3)}
        self._event("command_completed", {"operation_id": operation_id, **result})
        return result
