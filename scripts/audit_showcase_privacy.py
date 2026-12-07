"""Scan public GND files for machine identifiers without printing the matches."""

import argparse
import getpass
import re
from pathlib import Path

from PIL import Image


ROOT = Path(__file__).resolve().parents[1]
PATTERNS = {
    "absolute drive path": re.compile(r"(?i)(?<![\w:])[a-z]:[\\/]"),
    "file URL": re.compile(r"(?i)\bfile://"),
    "home directory": re.compile(r"(?i)(?:/(?:home|Users)/)[\w.-]+"),
    "raw hardware identifier": re.compile(r"(?i)(?<![\w])[\da-f]{16,32}(?![\w])"),
    "credential assignment": re.compile(
        r"""(?im)^\s*(?:api[_-]?key|password|secret|token|serial_number|usb_serial)\s*[:=]\s*["']?(?!<)[A-Z0-9][^\s]*"""
    ),
}


def private_literals(root, reference_dirs):
    values = {getpass.getuser()}
    local_config = root / "config.yaml"
    if local_config.is_file():
        values.update(re.findall(
            r"""(?im)^\s*(?:uid|probe_uid|usb_serial|usb_fingerprint|port)\s*:\s*["']?([\w.-]{4,})""",
            local_config.read_text(encoding="utf-8"),
        ))
    for directory in reference_dirs:
        for path in directory.iterdir():
            if path.is_file():
                values.update((path.name, path.stem))
    return tuple(re.compile(r"(?i)(?<!\w)" + re.escape(value) + r"(?!\w)")
                 for value in sorted(values) if len(value) >= 4)


def public_files(root):
    for name in ("README.md", "README_zh.md", "CHANGELOG.md", "config.example.yaml"):
        path = root / name
        if not path.is_file():
            raise FileNotFoundError(path)
        yield path
    yield from sorted(path for path in (root / "docs").rglob("*") if path.is_file())


def audit(root, reference_dirs):
    private = private_literals(root, reference_dirs)
    findings = []
    count = 0
    for path in public_files(root):
        count += 1
        relative = path.relative_to(root).as_posix()
        if any(pattern.search(relative) for pattern in (*PATTERNS.values(), *private)):
            relative = f"Public file #{count}"
            findings.append((relative, None, "private filename"))
        if path.suffix.casefold() == ".png":
            with Image.open(path) as image:
                content = "\n".join(f"{key}={value}" for key, value in image.info.items())
        else:
            content = path.read_text(encoding="utf-8-sig")
        for label, pattern in PATTERNS.items():
            if match := pattern.search(content):
                findings.append((relative, content.count("\n", 0, match.start()) + 1, label))
        if any(pattern.search(content) for pattern in private):
            findings.append((relative, None, "local identifier or private reference"))
    return count, findings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference-dir", type=Path, action="append", default=[],
                        help="include filenames from a private directory in the deny list")
    args = parser.parse_args()
    count, findings = audit(ROOT, args.reference_dir)
    for path, line, label in findings:
        print(f"{path}{f':{line}' if line else ''}: {label}")
    print(f"{count} public files checked, {len(findings)} privacy findings")
    return int(bool(findings))


if __name__ == "__main__":
    raise SystemExit(main())
