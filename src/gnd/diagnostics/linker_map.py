import re
from pathlib import Path

from .memory import Memory, region_for_span

_HEX = r"0x[0-9a-fA-F]+"
_SPAN = rf"({_HEX})\s+({_HEX})"
_OUTPUT_SECTION = re.compile(rf"^([\w.$/]+)(?:\s+{_SPAN}(?:\s+load address\s+({_HEX}))?)?\s*$")
_OUTPUT_CONTINUATION = re.compile(rf"^\s+{_SPAN}(?:\s+load address\s+({_HEX}))?\s*$")
_INPUT_SECTION = re.compile(rf"^\s+(\.[\w.$-]+|COMMON)(?:\s+{_SPAN}\s+(.+))?\s*$")
_INPUT_CONTINUATION = re.compile(rf"^\s+{_SPAN}\s+(.+)$")
_SYMBOL = re.compile(rf"^\s+({_HEX})\s+([\w$][\w.$@-]*)\s*$")
_SYMBOL_SECTION = re.compile(r"^\.(?:text|rodata|data|bss|sdata|sbss|tdata|tbss|noinit)(?:\.startup|\.hot|\.cold|\.unlikely)?\.(.+)$")
_NOLOAD = re.compile(r"^\.(?:bss|sbss|tbss|noinit|stack|heap|_user_heap_stack)(?:[._]|$)")


def _parse_map(path: Path) -> tuple[list[dict], list[dict]]:
    sections: list[dict] = []
    contributions: list[dict] = []
    pending_output = pending_input = current_input = None
    in_map = False
    with path.open(encoding="utf-8", errors="replace") as source:
        for line in source:
            line = line.rstrip()
            if not in_map:
                in_map = line.strip() == "Linker script and memory map"
                continue
            if not line:
                continue
            if not line[0].isspace():
                pending_output = pending_input = current_input = None
                match = _OUTPUT_SECTION.fullmatch(line)
                if match:
                    name, vma, size, lma = match.groups()
                    if vma:
                        sections.append(_section(name, vma, size, lma))
                    else:
                        pending_output = name
                continue
            if pending_output:
                match = _OUTPUT_CONTINUATION.fullmatch(line)
                if match:
                    sections.append(_section(pending_output, *match.groups()))
                pending_output = None
                if match:
                    continue
            if pending_input:
                match = _INPUT_CONTINUATION.fullmatch(line)
                if match:
                    current_input = _contribution(pending_input, *match.groups())
                    contributions.append(current_input)
                pending_input = None
                if match:
                    continue
            match = _INPUT_SECTION.fullmatch(line)
            if match:
                name, address, size, obj = match.groups()
                current_input = None
                if address:
                    current_input = _contribution(name, address, size, obj)
                    contributions.append(current_input)
                else:
                    pending_input = name
                continue
            if current_input and (match := _SYMBOL.fullmatch(line)):
                address, name = match.groups()
                current_input["symbols"].append((int(address, 16), name))
    if not in_map or not sections:
        raise ValueError(f"no GNU ld memory map sections found in {path}")
    return sections, contributions


def _section(name: str, vma: str, size: str, lma: str | None) -> dict:
    return {"name": name, "vma": int(vma, 16), "size": int(size, 16),
            "lma": None if _NOLOAD.match(name) else int(lma or vma, 16)}


def _contribution(name: str, address: str, size: str, obj: str) -> dict:
    return {"section": name, "address": int(address, 16), "size": int(size, 16),
            "object": obj, "symbols": []}


def _map_symbols(contributions: list[dict], memory: Memory) -> list[dict]:
    results = []
    for item in contributions:
        start = item["address"]
        end = start + item["size"]
        region = region_for_span(memory, start, item["size"])
        if region is None:
            continue
        symbols = {address: name for address, name in sorted(item["symbols"], reverse=True)
                   if start <= address < end}
        suffix = _SYMBOL_SECTION.fullmatch(item["section"])
        if suffix and start not in symbols:
            symbols[start] = suffix[1]
        addresses = sorted(symbols)
        for address, following in zip(addresses, addresses[1:] + [end]):
            results.append({"name": symbols[address], "address": address, "size": following - address,
                            "region": region, "object": item["object"],
                            "size_source": "input_section_extent"})
    return sorted(results, key=lambda row: (-row["size"], row["address"], row["name"]))


def _occupied_bytes(intervals: list[tuple[int, int]]) -> int:
    total = end = 0
    for start, stop in sorted(intervals):
        total += max(0, stop - max(start, end))
        end = max(end, stop)
    return total


def analyze_map(path: str | Path, memory: Memory, *, limit: int = 10) -> dict:
    """Report GNU ld section occupancy and map-derived symbol size estimates."""
    if not 1 <= limit <= 100:
        raise ValueError("map symbol limit must be 1..100")
    path = Path(path)
    sections, contributions = _parse_map(path)
    regions = {}
    for name, region in memory.items():
        occupied = {"vma": [], "lma": []}
        for section in sections:
            for kind, spans in occupied.items():
                if (address := section[kind]) is not None:
                    start = max(region.base, address)
                    end = min(region.base + region.size, address + section["size"])
                    if start < end:
                        spans.append((start, end))
        used = _occupied_bytes(occupied["vma"] + occupied["lma"])
        regions[name] = {
            "base": region.base, "size": region.size, "used_bytes": used,
            "free_bytes": region.size - used, "vma_bytes": _occupied_bytes(occupied["vma"]),
            "lma_bytes": _occupied_bytes(occupied["lma"]),
        }
    for section in sections:
        for kind in ("vma", "lma"):
            address = section[kind]
            section[f"{kind}_region"] = (None if address is None else
                                         region_for_span(memory, address, section["size"]))
    return {"map": str(path), "regions": regions, "sections": sections,
            "top_symbols": _map_symbols(contributions, memory)[:limit]}
