from pathlib import Path

import pytest

from gnd.board.facts import MemoryRange
from gnd.harbor.task import apply_solution_patch
from gnd.harbor.timing import Recorder


BOARD_MEMORY = {
    "dtcm": MemoryRange(base=0x20000000, size=0x20000),
    "axi_sram": MemoryRange(base=0x24000000, size=0x80000),
}
PAYLOAD = bytes(((index * 73) ^ (index >> 2) ^ 0xA5) & 0xFF for index in range(1024))


class DmaSnapshot:
    def __init__(self):
        self.registers = {
            0x20001000: 0x444D4131,  # CPU has published a fresh result.
            0x20001004: 0x1DEC340C,  # CRC from CPU reads of the destination.
            0xE000ED14: 1 << 16,
            0x40020000: 1 << 5,
            0x40020010: 0x680,
            0x40020014: 0,
            0x40020018: 0x24001000,
            0x4002001C: 0x24001400,
            0x40020024: 0x27,
        }
        self.contents = {0x24001400: PAYLOAD, 0x20002000: bytes(1024)}

    def read32(self, address):
        return self.registers[address]

    def read_memory_block8(self, address, length):
        return list(self.contents[address][:length])


def test_dma_uses_hardware_destination_and_independent_crc():
    from gnd.verify.dma_task import verify_dma_task

    evidence = verify_dma_task(DmaSnapshot(), BOARD_MEMORY)

    assert evidence["passed"] is True
    assert evidence["destination"]["address"] == 0x24001400
    assert evidence["destination"]["crc32"] == evidence["cpu_crc32"] == 0x1DEC340C


@pytest.mark.parametrize(("address", "broken", "check"), [
    (0x20001000, 0, "cpu_witness_ready"),
    (0x20001004, 0, "cpu_crc"),
    (0xE000ED14, 0, "dcache_enabled"),
    (0x40020000, 0x28, "transfer_complete"),
    (0x40020010, 0x280, "stream_configuration"),
    (0x40020024, 0x23, "stream_configuration"),
    (0x4002001C, 0x20002000, "axi_buffers"),
    (0x4002001C, 0x580244E0, "axi_buffers"),
])
def test_dma_rejects_missing_physical_evidence(address, broken, check):
    from gnd.verify.dma_task import verify_dma_task

    probe = DmaSnapshot()
    probe.registers[address] = broken

    evidence = verify_dma_task(probe, BOARD_MEMORY)

    assert evidence["passed"] is False
    assert evidence["checks"][check] is False


def test_dma_rejects_good_cpu_crc_when_swd_reads_stale_ram():
    from gnd.verify.dma_task import verify_dma_task

    probe = DmaSnapshot()
    probe.contents[0x24001400] = bytes(1024)

    evidence = verify_dma_task(probe, BOARD_MEMORY)

    assert evidence["passed"] is False
    assert evidence["checks"]["cpu_crc"] is True
    assert evidence["checks"]["destination_crc"] is False


@pytest.mark.parametrize("patch_name", ["access-only.patch", "fix.patch"])
def test_staged_dma_source_accepts_variant_patch(tmp_path, patch_name):
    from gnd.verify.dma_task import stage_dma_task

    root = Path(__file__).resolve().parents[2]
    source = tmp_path / "environment/repo"
    (source / "Core/Src").mkdir(parents=True)

    stage_dma_task(root, tmp_path)

    patch = (tmp_path / "solution/fix.patch" if patch_name == "fix.patch"
             else root / "challenges/stm32h743-dma-dcache-dtcm-001" / patch_name)
    original = (source / "Core/Src/main.c").read_bytes()
    apply_solution_patch(source, patch, Recorder(tmp_path / "ops.jsonl", "a" * 32))
    assert (source / "Core/Src/main.c").read_bytes() != original
    assert (tmp_path / "instruction.md").is_file()
