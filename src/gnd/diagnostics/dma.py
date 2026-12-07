from gnd.probe.base import ProbeBackend

from .memory import Memory, memory_kind, region_for_span

_DMA_BASE = {1: 0x40020000, 2: 0x40020400}
_CCR = 0xE000ED14
_DCACHE_LINE = 32
_DIRECTION = {0: "peripheral_to_memory", 1: "memory_to_peripheral", 2: "memory_to_memory"}


def _buffer(memory: Memory, address: int, length: int | None, width: int | None,
            access: str | None, dcache_enabled: bool) -> dict:
    region = region_for_span(memory, address, length) if length is not None else None
    kind = memory_kind(memory[region].base) if region is not None else None
    access_supported = {"dtcm": False, "flash": None if access is None else access == "read",
                        "axi_sram": True, "d2_sram": True, "d3_sram": True}.get(kind)
    return {
        "address": address, "length": length, "region": region, "access": access,
        "dma_accessible": access_supported,
        "dcache_risk": (None if access_supported is None else access_supported and dcache_enabled),
        "cache_line_aligned": (None if length is None else
                               address % _DCACHE_LINE == length % _DCACHE_LINE == 0),
        "element_aligned": None if width is None else address % width == 0,
    }


def inspect_dma_cache(probe: ProbeBackend, controller: int | str, stream: int, memory: Memory) -> dict:
    """Inspect an STM32H743 DMA1/2 stream from a read-only register snapshot."""
    if isinstance(controller, str):
        controller = {"DMA1": 1, "DMA2": 2, "1": 1, "2": 2}.get(controller.upper())
    if type(controller) is not int or controller not in _DMA_BASE:
        raise ValueError("DMA controller must be DMA1 or DMA2")
    if type(stream) is not int or not 0 <= stream <= 7:
        raise ValueError("DMA stream must be 0..7")
    stream_base = _DMA_BASE[controller] + 0x10 + 0x18 * stream
    ccr = probe.read32(_CCR)
    registers = {name: probe.read32(stream_base + offset) for name, offset in
                 (("CR", 0), ("NDTR", 4), ("PAR", 8), ("M0AR", 12))}
    registers["CCR"] = ccr
    cr = registers["CR"]
    if cr & (1 << 18):
        registers["M1AR"] = probe.read32(stream_base + 16)
    count = registers["NDTR"] & 0xFFFF
    dcache_enabled = bool(ccr & (1 << 16))
    direction = _DIRECTION.get((cr >> 6) & 3)
    psize, msize = (cr >> 11) & 3, (cr >> 13) & 3
    pwidth = 1 << psize if psize != 3 else None
    mwidth = 1 << msize if msize != 3 else None
    buffers = {}
    findings = []

    if direction is None or pwidth is None or mwidth is None:
        findings.append("Stream uses a reserved direction or data-width encoding.")
    if not count:
        findings.append("NDTR is zero, so the register snapshot provides no remaining transfer span.")
    if cr & 1:
        findings.append("The active stream's NDTR is a remaining count sampled separately from its addresses.")

    memory_length = None
    if count and direction and mwidth and pwidth:
        if mwidth != pwidth:
            fcr = registers["FCR"] = probe.read32(stream_base + 20)
            # In direct mode hardware uses the peripheral width on both ports.
            if not fcr & (1 << 2):
                mwidth = pwidth
        if not cr & (1 << 10):
            memory_length = mwidth
        else:
            # Round the peripheral-side byte count to complete memory-side items when packed.
            memory_length = (count * pwidth + mwidth - 1) // mwidth * mwidth

    for name in ("M0AR", "M1AR"):
        if name in registers:
            access = None if direction is None else "read" if direction == "memory_to_peripheral" else "write"
            buffers[name] = _buffer(memory, registers[name], memory_length, mwidth, access, dcache_enabled)
    if direction == "memory_to_memory" or region_for_span(memory, registers["PAR"], 1) is not None:
        peripheral_length = None
        if count and pwidth:
            stride = 4 if cr & (1 << 15) else pwidth
            peripheral_length = (count - 1) * stride + pwidth if cr & (1 << 9) else pwidth
        access = "write" if direction == "memory_to_peripheral" else "read"
        buffers["PAR"] = _buffer(memory, registers["PAR"], peripheral_length, pwidth, access, dcache_enabled)

    for name, buffer in buffers.items():
        if buffer["dma_accessible"] is False:
            findings.append(f"{name} points to memory unavailable for DMA{controller} {buffer['access']} access.")
        if buffer["length"] is not None and buffer["region"] is None:
            findings.append(f"{name} span falls outside a single configured memory region.")
        if buffer["element_aligned"] is False:
            findings.append(f"{name} is unaligned for the configured transfer width.")
        if buffer["dcache_risk"]:
            findings.append(f"{name} may require D-cache maintenance if its region is cacheable.")
            if buffer["cache_line_aligned"] is False:
                findings.append(f"{name} span shares a 32-byte cache line with adjacent data.")

    return {
        "controller": f"DMA{controller}", "stream": stream,
        "registers": registers, "dcache_enabled": dcache_enabled, "cache_line_bytes": _DCACHE_LINE,
        "enabled": bool(cr & 1), "remaining_items": count, "direction": direction,
        "buffers": buffers, "findings": findings,
    }
