import hashlib
import json
import re
from pathlib import Path
from uuid import uuid4

MAX_TEXT_BYTES = 8192
ANSI = re.compile(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[ -/]*[@-Z\\-_])")
GCC = re.compile(r"^(.*?):(\d+)(?::(\d+))?: (fatal error|error|warning|note): (.*)$")
CMAKE = re.compile(r"^CMake (Error|Warning)(?: \(dev\))? (?:at|in) (.*?)(?::(\d+))?(?: \([^)]*\))?:\s*(.*)$")


def plain(text: str) -> str:
    return ANSI.sub("", text).replace("\r\n", "\n").replace("\r", "\n")


def probe_alias(uid: str) -> str:
    return "probe_" + hashlib.sha256(uid.casefold().encode()).hexdigest()[:8]


def redact(value, uids=()):
    if isinstance(value, str):
        for uid in uids:
            if uid:
                value = re.sub(re.escape(uid), probe_alias(uid), value, flags=re.IGNORECASE)
        return value
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            if key in {"probe_uid", "st_link_uid"} and isinstance(item, str):
                item = item if re.fullmatch(r"probe_[0-9a-f]{8}", item) else probe_alias(item)
            cleaned[redact(key, uids)] = redact(item, uids)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [redact(item, uids) for item in value]
    return value


def clean_output(text: str, log_dir: Path) -> dict:
    text = plain(text)
    data = text.encode("utf-8")
    if len(data) <= MAX_TEXT_BYTES:
        return {"text": text, "bytes": len(data), "truncated": False}
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_dir / f"{uuid4().hex}.log"
    path.write_bytes(data)
    separator = b"\n... output truncated ...\n"
    size = (MAX_TEXT_BYTES - len(separator)) // 2
    excerpt = data[:size].decode("utf-8", "ignore") + separator.decode() + data[-size:].decode("utf-8", "ignore")
    return {"text": excerpt, "bytes": len(data), "truncated": True, "log_path": str(path)}


def clean_payload(payload, log_dir: Path, uids=()) -> dict:
    def normalize(item):
        if isinstance(item, str):
            return plain(item)
        if isinstance(item, dict):
            return {key: normalize(value) for key, value in item.items()}
        if isinstance(item, (list, tuple)):
            return [normalize(value) for value in item]
        return item

    data = normalize(redact(payload, uids))
    serialized = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    if len(serialized.encode()) <= MAX_TEXT_BYTES:
        return data
    excerpt = clean_output(serialized, log_dir)
    if isinstance(data, dict):
        for key in ("ok", "passed", "elapsed_ms", "evidence_path", "evidence_sha256", "elf_sha256", "boot_state",
                    "status", "start_cursor", "cursor", "matched", "board_id", "snapshot"):
            if key in data:
                excerpt[key] = data[key]
        if isinstance(data.get("steps"), list):
            keys = ("ok", "hz", "seq", "ack_seq", "status", "elapsed_ms", "wake_ms", "matched",
                    "start_cursor", "cursor", "returncode")
            excerpt["steps"] = [{key: step[key] for key in keys if key in step}
                                for step in data["steps"]]
        if "gate" in data:
            gate = data["gate"]
            excerpt["gate"] = {key: gate[key] for key in
                               ("status", "recipe", "missing_facts", "developer_questions", "safety_redlines") if key in gate}
    text = excerpt["text"]
    # JSON escaping and metadata must fit inside the same budget.
    while len(json.dumps(excerpt, ensure_ascii=False).encode()) > MAX_TEXT_BYTES:
        size = len(text) * 4 // 5
        head = size // 2
        if not head:
            excerpt.pop("text", None)
            break
        excerpt["text"] = text[:head] + "\n...\n" + text[-head:]
        text = excerpt["text"]
    return excerpt


def compiler_diagnostics(text: str) -> list[dict]:
    result = []
    lines = plain(text).splitlines()
    for i, line in enumerate(lines):
        if match := GCC.match(line):
            file, line_no, column, severity, message = match.groups()
        elif match := CMAKE.match(line):
            severity, file, line_no, message = match.groups()
            column = None
            if not message and i + 1 < len(lines):
                message = lines[i + 1].strip()
        else:
            continue
        result.append({"file": file, "line": int(line_no) if line_no else None,
                       "col": int(column) if column else None, "severity": severity.lower(),
                       "message": message})
    return result
