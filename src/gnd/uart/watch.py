import re


def compile_wait_pattern(pattern: str | None) -> re.Pattern[bytes] | None:
    if pattern is None:
        return None
    if pattern == "__gnd_default_shell_prompt__":
        return re.compile(rb"^[^\r\n]*[#$>]$", re.MULTILINE)
    if not isinstance(pattern, str) or len(pattern) > 160:
        raise ValueError("wait_pattern must be at most 160 ASCII characters")
    # Disallow grouping, backreferences, and unbounded repetition in the IPC regex.
    if re.search(r"(?<!\\)[()*+?{}]|\\[0-9]", pattern):
        raise ValueError("wait_pattern accepts literals, character classes, alternation and anchors")
    return re.compile(pattern.encode("ascii"), re.MULTILINE)
