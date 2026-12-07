from pathlib import Path
from shutil import copyfile

from gnd.diagnostics.memory import Memory, memory_kind, read_memory_crc, region_for_span
from gnd.probe.base import ProbeBackend

DMA_TASK_ID = "stm32h743-dma-dcache-dtcm-001"
DMA_BOOT_PATTERN = rb"\[BOOT_OK\] STM32H743_DMA_READY\r?\n"
TRANSFER_BYTES = 1024
EXPECTED_CRC32 = 0x1DEC340C

_CPU_WITNESS = 0x20001000
_CPU_READY = 0x444D4131
_DMA_REGISTERS = {
    "CCR": 0xE000ED14,
    "LISR": 0x40020000,
    "CR": 0x40020010,
    "NDTR": 0x40020014,
    "PAR": 0x40020018,
    "M0AR": 0x4002001C,
    "FCR": 0x40020024,
}


def stage_dma_task(root: Path, stage: Path) -> None:
    fixture = root / "challenges" / DMA_TASK_ID
    source = stage / "environment/repo/Core/Src/main.c"
    solution = stage / "solution/fix.patch"
    solution.parent.mkdir(parents=True, exist_ok=True)
    copyfile(fixture / "main.c", source)
    copyfile(fixture / "fix.patch", solution)
    copyfile(fixture / "instruction.md", stage / "instruction.md")


def verify_dma_task(probe: ProbeBackend, memory: Memory) -> dict:
    """Capture DMA1 Stream 0 and CPU results after the daemon has observed boot."""
    registers = {name: probe.read32(address) for name, address in _DMA_REGISTERS.items()}
    signature = probe.read32(_CPU_WITNESS)
    cpu_crc = probe.read32(_CPU_WITNESS + 4)
    src, dest = registers["PAR"], registers["M0AR"]
    src_region, dest_region = (region_for_span(memory, addr, TRANSFER_BYTES) for addr in (src, dest))
    src_kind, dest_kind = (memory_kind(memory[region].base) if region is not None else None
                           for region in (src_region, dest_region))
    destination = None
    if dest_kind in {"axi_sram", "dtcm", "d2_sram", "d3_sram"}:
        destination = read_memory_crc(probe, dest, TRANSFER_BYTES, memory,
                                      expected_crc32=EXPECTED_CRC32)

    cr, fcr = registers["CR"], registers["FCR"]
    # Stream disabled, memory-to-memory, both addresses increment and FIFO enabled.
    # Circular, peripheral-address offset and double-buffer modes are excluded.
    mode_mask = (1 << 18) | (1 << 15) | (3 << 9) | (1 << 8) | (3 << 6) | 1
    psize, msize = (cr >> 11) & 3, (cr >> 13) & 3
    checks = {
        "dcache_enabled": bool(registers["CCR"] & (1 << 16)),
        "stream_configuration": ((cr & mode_mask) == 0x680 and psize == msize < 3
                                 and bool(fcr & (1 << 2))),
        "transfer_complete": (registers["LISR"] & 0x2D) == 0x20,
        "axi_buffers": (src_kind == dest_kind == "axi_sram" and src % 32 == dest % 32 == 0
                        and abs(src - dest) >= TRANSFER_BYTES and min(src, dest) >= 0x24000020),
        "destination_crc": destination is not None and destination["pass"] is True,
        "cpu_witness_ready": signature == _CPU_READY,
        "cpu_crc": cpu_crc == EXPECTED_CRC32,
    }
    return {
        "mode": "swd_dma_crc",
        "controller": "DMA1",
        "stream": 0,
        "registers": registers,
        "destination": destination,
        "cpu_witness": {"address": _CPU_WITNESS, "signature": signature},
        "cpu_crc32": cpu_crc,
        "expected_crc32": EXPECTED_CRC32,
        "checks": checks,
        "passed": all(checks.values()),
    }
