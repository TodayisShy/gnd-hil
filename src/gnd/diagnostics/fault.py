import re
import struct
import subprocess
from pathlib import Path
from tempfile import TemporaryFile

from gnd.board.svd import CFSR_FIELDS, HFSR_FIELDS
from gnd.probe.base import ProbeBackend

from .memory import Memory, memory_kind, region_for_span

_CFSR = 0xE000ED28
_HFSR = 0xE000ED2C
_MMFAR = 0xE000ED34
_BFAR = 0xE000ED38
_THUMB = 1 << 24
_ALIGN_PADDING = 1 << 9
_STACK_FAULT_MASK = (1 << 3) | (1 << 4) | (1 << 5) | (1 << 11) | (1 << 12) | (1 << 13)
_EXC_RETURN = {0xFFFFFFE1, 0xFFFFFFE9, 0xFFFFFFED, 0xFFFFFFF1, 0xFFFFFFF9, 0xFFFFFFFD}
_FAULT_EXCEPTION = {3: "HardFault", 4: "MemManage", 5: "BusFault", 6: "UsageFault"}
_STACK_REGISTERS = ("r0", "r1", "r2", "r3", "r12", "lr", "pc", "xpsr")
_LOCATION = re.compile(r"^(.+):(\d+)(?:\s+\(discriminator \d+\))?$")
_ADDR2LINE_OUTPUT_LIMIT = 8192


def addr2line_for_gcc(gcc: Path) -> Path:
    suffix = ".exe" if gcc.suffix.lower() == ".exe" else ""
    return gcc.with_name(f"arm-none-eabi-addr2line{suffix}")


def _read_exception_frame(probe: ProbeBackend, memory: Memory, exc_return: int, cfsr: int) -> dict:
    if exc_return not in _EXC_RETURN:
        raise ValueError("live LR does not contain a Cortex-M7 EXC_RETURN value")
    if cfsr & _STACK_FAULT_MASK:
        raise ValueError("fault status indicates a stacking, unstacking, or lazy-stacking error")
    stack = "psp" if exc_return & 4 else "msp"
    address = probe.read_core_register(stack)
    extended = not bool(exc_return & 0x10)
    frame_size = 0x68 if extended else 0x20
    region = region_for_span(memory, address, frame_size)
    if address % 4 or region is None or memory_kind(memory[region].base) in (None, "flash"):
        raise ValueError(f"{stack.upper()} frame layout exceeds a configured RAM region or is unaligned")
    # On Armv7-M the integer register frame is the low 32 bytes of either layout.
    raw = bytes(probe.read_memory_block8(address, 0x20))
    if len(raw) != 0x20:
        raise ValueError("short SWD exception frame read")
    registers = dict(zip(_STACK_REGISTERS, struct.unpack("<8I", raw)))
    xpsr = registers["xpsr"]
    if not xpsr & _THUMB and not cfsr & (1 << 17):
        raise ValueError("saved xPSR does not have the Thumb state bit set")
    if bool(xpsr & 0x1FF) == bool(exc_return & 8):
        raise ValueError("saved xPSR exception number disagrees with EXC_RETURN mode")
    frame_size += 4 if xpsr & _ALIGN_PADDING else 0
    if region_for_span(memory, address, frame_size) != region:
        raise ValueError("stack alignment padding exceeds a configured RAM region")
    return {"stack": stack, "address": address, "region": region, "size": frame_size,
            "extended": extended, "registers": registers}


def _stack_frames(frame: dict, memory: Memory) -> list[dict]:
    registers = frame["registers"]
    pc, lr = registers["pc"], registers["lr"]
    frames = [{"kind": "stacked_pc", "address": pc, "lookup_address": pc & ~1}]
    if lr > 2 and lr & 1 and lr not in _EXC_RETURN:
        probe_address = (lr & ~1) - 2
        if region_for_span(memory, probe_address, 2) is not None:
            frames.append({"kind": "stacked_lr", "address": lr, "lookup_address": probe_address})
    for entry in frames:
        region = region_for_span(memory, entry["lookup_address"], 2)
        entry.update(region=region, function=None, file=None, line=None)
    return frames


def _symbolize(frames: list[dict], elf: str | Path, addr2line: str | Path) -> str | None:
    eligible = [frame for frame in frames if frame["region"] is not None]
    if not eligible:
        return None
    argv = [str(addr2line), "-f", "-C", "-e", str(elf),
            *(f"0x{frame['lookup_address']:08x}" for frame in eligible)]
    try:
        with TemporaryFile() as stdout:
            proc = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=stdout,
                                  stderr=subprocess.DEVNULL, timeout=3, check=False)
            stdout.seek(0)
            response = stdout.read(_ADDR2LINE_OUTPUT_LIMIT + 1)
    except subprocess.TimeoutExpired:
        return "addr2line timed out"
    except OSError as exc:
        return f"addr2line could not start ({exc.__class__.__name__})"
    if proc.returncode:
        return f"addr2line exited with status {proc.returncode}"
    if len(response) > _ADDR2LINE_OUTPUT_LIMIT:
        return f"addr2line output exceeded {_ADDR2LINE_OUTPUT_LIMIT} bytes"
    lines = response.decode("utf-8", errors="replace").splitlines()
    if len(lines) != 2 * len(eligible):
        return "addr2line returned an unexpected number of lines"
    for index, entry in enumerate(eligible):
        function, location = (line.strip() for line in lines[index * 2:index * 2 + 2])
        if function and function != "??":
            entry["function"] = function
        if match := _LOCATION.fullmatch(location):
            if match[1] != "??" and int(match[2]) > 0:
                entry["file"], entry["line"] = match[1], int(match[2])
    return None


def symbolize_fault_context(context: dict, elf: str | Path, addr2line: str | Path) -> dict:
    """Add source locations to previously collected fault evidence."""
    frames = [frame.copy() for frame in context["stack_frames"]]
    return {**context, "stack_frames": frames, "symbolization_error": _symbolize(frames, elf, addr2line)}


def read_fault_context(
    probe: ProbeBackend, elf: str | Path | None, addr2line: str | Path | None, memory: Memory,
) -> dict:
    """Capture Cortex-M7 fault evidence while the caller keeps the core halted."""
    cfsr = probe.read32(_CFSR)
    hfsr = probe.read32(_HFSR)
    mmfar = probe.read32(_MMFAR) if cfsr & (1 << 7) else None
    bfar = probe.read32(_BFAR) if cfsr & (1 << 15) else None
    cfsr_flags = [name for name, bit, _ in CFSR_FIELDS if cfsr & (1 << bit)]
    hfsr_flags = [name for name, bit, _ in HFSR_FIELDS if hfsr & (1 << bit)]
    live = {name: probe.read_core_register(name) for name in ("pc", "lr", "xpsr", "msp", "psp")}
    exception_number = live["xpsr"] & 0x1FF
    active_fault = _FAULT_EXCEPTION.get(exception_number)
    live_lr = live["lr"]
    frame = frame_error = None
    frames = []
    if active_fault:
        try:
            frame = _read_exception_frame(probe, memory, live_lr, cfsr)
        except ValueError as exc:
            frame_error = str(exc)
        else:
            frames = _stack_frames(frame, memory)
    else:
        frame_error = "no active Cortex-M7 fault handler in live xPSR"

    summary = [f"Active exception is {active_fault}." if active_fault else
               f"Live xPSR has exception number {exception_number} outside the fault handlers."]
    summary.append("Fault status flags are " + ", ".join(cfsr_flags + hfsr_flags) + "."
                   if cfsr_flags or hfsr_flags else "CFSR and HFSR have no decoded fault flags set.")
    if cfsr & (1 << 10):
        summary.append("An imprecise bus fault can report a PC after the faulting access.")
    if mmfar is not None:
        summary.append(f"MMFAR records 0x{mmfar:08x}.")
    if bfar is not None:
        summary.append(f"BFAR records 0x{bfar:08x}.")
    if frame_error:
        summary.append(f"Exception frame unavailable because {frame_error}.")
    elif frame["stack"] == "msp":
        summary.append("The MSP frame is inferred from the current stack pointer and can be obscured by handler code.")
    if len(frames) > 1:
        summary.append("The caller location is inferred from the stacked LR.")
    context = {
        "cfsr": cfsr, "hfsr": hfsr, "cfsr_flags": cfsr_flags, "hfsr_flags": hfsr_flags,
        "mmfsr": cfsr & 0xFF, "bfsr": (cfsr >> 8) & 0xFF, "ufsr": cfsr >> 16,
        "registers": live,
        "mmfar": mmfar, "bfar": bfar, "active_exception": active_fault,
        "exception_number": exception_number, "live_lr": live_lr,
        "exc_return": live_lr if active_fault and live_lr in _EXC_RETURN else None,
        "exception_frame": frame, "frame_error": frame_error, "stack_frames": frames,
        "symbolization_error": None, "summary": " ".join(summary),
    }
    return symbolize_fault_context(context, elf, addr2line) if elf is not None and addr2line is not None else context
