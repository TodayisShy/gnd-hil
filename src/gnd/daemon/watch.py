from __future__ import annotations

import json
import sys
from datetime import datetime
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def format_event(event: dict) -> str:
    timestamp = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00")).astimezone()
    clock = timestamp.strftime("%H:%M:%S")
    labels = {"agent": "AGENT", "ssh": "SSH", "uart": "UART", "system": "DONE"}
    label = labels[event["channel"]]
    if event.get("event_type") == "command_started":
        label = "START"
    elif event.get("event_type") == "transport_error":
        label = "ERROR"
    if event["channel"] == "uart":
        label = "UART>" if event.get("direction") == "tx" else "UART<"
    data = event.get("data")
    if isinstance(data, dict):
        if "chunk" in data:
            summary = str(data["chunk"]).replace("\r", "")
            return "\n".join(f"{clock} {label:<5} {line}" for line in summary.splitlines() or [""])
        elif "operation" in data:
            summary = f"operation={data['operation']}"
        elif "returncode" in data:
            summary = f"returncode={data['returncode']}"
        else:
            summary = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    else:
        summary = str(data)
    return f"{clock} {label:<5} {summary}"


def iter_events(host: str, port: int, token: str, *, since: int = 0, channel: str = "all",
                board_id: str | None = None):
    headers = {"Authorization": f"Bearer {token}", "X-GND-Since": str(since), "X-GND-Channel": channel}
    if board_id is not None:
        headers["X-GND-Board"] = board_id
    request = Request(f"http://{host}:{port}/events", headers=headers)
    try:
        with urlopen(request, timeout=30) as response:
            for line in response:
                if line.strip():
                    yield json.loads(line)
    except HTTPError as exc:
        if exc.code == 401:
            raise PermissionError("event stream authentication failed") from exc
        raise
