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

    def push(self, source: Path, remote_path: str, *, operation_id="system", deadline=None):
        return self._copy(source, _safe_target(self.root, remote_path), "push", remote_path,
                          operation_id, deadline)

    def pull(self, remote_path: str, destination: Path, *, operation_id="system", deadline=None):
        return self._copy(_safe_target(self.root, remote_path), destination, "pull", remote_path,
                          operation_id, deadline)

    def _copy(self, source, target, direction, remote, operation_id, deadline):
        started = time.monotonic()
        temporary = target.parent / f".gnd-{uuid4().hex}"
        info = {"operation_id": operation_id, "mode": "nfs", "direction": direction,
                "destination": str(target) if direction == "pull" else remote}
        try:
            size = source.stat().st_size
            self._event("file_transfer", {**info, "bytes": size})
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, temporary)
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("NFS transfer execution timeout")
            os.replace(temporary, target)
        except BaseException as exc:
            temporary.unlink(missing_ok=True)
            self._event("transport_error", {**info, "error": str(exc),
                                            "elapsed_s": time.monotonic() - started})
            raise
        result = {**info, "atomic": True, "bytes": size, "elapsed_s": time.monotonic() - started}
        self._event("command_completed", result)
        return result
