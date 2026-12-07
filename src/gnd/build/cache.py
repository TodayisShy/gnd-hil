import hashlib
from collections.abc import Iterable
from pathlib import Path


def source_files(source: Path):
    """Enumerate the standalone template's supported source tree."""
    candidates = [source / "CMakeLists.txt", *source.glob("*.ld")]
    for directory in ("Core", "cmake"):
        candidates.extend((source / directory).rglob("*"))
    for path in sorted(candidates):
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            raise ValueError(f"symlink or junction in source tree: {path}")
        if path.is_file():
            yield path


def cache_key(source: Path, compiler: str, flags: Iterable[str], profile: str) -> str:
    digest = hashlib.sha256()
    for value in (str(source.resolve()), compiler, profile, *flags):
        digest.update(value.encode("utf-8") + b"\0")
    for path in source_files(source):
        digest.update(path.relative_to(source).as_posix().encode("utf-8") + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()[:24]
