import struct
import subprocess
from pathlib import Path

import pytest

from gnd.board.facts import MemoryRange, load_board
from gnd.config import load_config


@pytest.fixture
def memory():
    return {
        "flash": MemoryRange(base=0x08000000, size=0x100000),
        "dtcm": MemoryRange(base=0x20000000, size=0x20000),
        "axi_sram": MemoryRange(base=0x24000000, size=0x80000),
        "d2_sram": MemoryRange(base=0x30000000, size=0x48000),
    }


class FakeProbe:
    def __init__(self, words=None, registers=None, blocks=None):
        self.words = words or {}
        self.registers = {"pc": 0x08000200, "msp": 0x20010000, "psp": 0x20010000, **(registers or {})}
        self.blocks = blocks or {}
        self.reads = []

    def read32(self, address):
        self.reads.append((address, 4))
        return self.words[address]

    def read_core_register(self, name):
        return self.registers[name]

    def read_memory_block8(self, address, size):
        self.reads.append((address, size))
        return self.blocks[address]


def test_linker_map_tracks_vma_and_flash_lma_without_counting_noload(tmp_path, memory):
    from gnd.diagnostics import analyze_map

    path = tmp_path / "app.map"
    path.write_text(
        "Discarded input sections\n"
        " .text.discarded 0x0 0x20 test.o\n"
        "Memory Configuration\n\n"
        "Name Origin Length Attributes\n"
        "FLASH  0x08000000 0x00100000 xr\n"
        "Linker script and memory map\n"
        ".text 0x08000000 0x20\n"
        " .text.delay_loop\n"
        "                 0x08000000 0x20 main.c.obj\n"
        "                 0x08000000 delay_loop\n"
        ".data 0x20000000 0x10 load address 0x08000020\n"
        " .data.table 0x20000000 0x10 main.c.obj\n"
        ".bss 0x24000000 0x50 load address 0x08000030\n"
        " .bss.samples 0x24000000 0x50 main.c.obj\n"
        ".dma_buffer\n"
        "                 0x30000000 0x40\n"
        " .dma_buffer 0x30000000 0x40 main.c.obj\n"
        ".debug_info 0x0 0x1000\n",
        encoding="utf-8",
    )

    result = analyze_map(path, memory, limit=3)

    assert result["regions"]["flash"]["used_bytes"] == 48
    assert result["regions"]["dtcm"]["used_bytes"] == 16
    assert result["regions"]["axi_sram"]["used_bytes"] == 80
    assert result["regions"]["d2_sram"]["used_bytes"] == 64
    assert [(row["name"], row["size"]) for row in result["top_symbols"]] == [
        ("samples", 80), ("delay_loop", 32), ("table", 16)
    ]


@pytest.mark.parametrize("symbolize_after_capture", [False, True])
def test_fault_symbolization_uses_psp_and_only_valid_address_register(
    tmp_path, memory, monkeypatch, symbolize_after_capture,
):
    from gnd.diagnostics import read_fault_context

    psp = 0x20000100
    probe = FakeProbe(
        words={0xE000ED28: 0x8200, 0xE000ED2C: 1 << 30, 0xE000ED38: 0x30000200},
        registers={"lr": 0xFFFFFFFD, "psp": psp, "msp": 0x20000200, "xpsr": 0x01000003},
        blocks={psp: struct.pack("<8I", 1, 2, 3, 4, 12, 0x08000205, 0x08000100, 1 << 24)},
    )
    elf = tmp_path / "app.elf"
    elf.touch()
    tool = tmp_path / "arm-none-eabi-addr2line.exe"

    def addr2line(argv, **kwargs):
        assert argv[0] == str(tool)
        assert argv[-2:] == ["0x08000100", "0x08000202"]
        assert 0 < kwargs["timeout"] <= 5
        kwargs["stdout"].write(b"fault_here\nC:/src/main.c:42\ncaller\nC:/src/main.c:81\n")
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", addr2line)
    if symbolize_after_capture:
        from gnd.diagnostics import symbolize_fault_context

        captured = read_fault_context(probe, None, None, memory)
        result = symbolize_fault_context(captured, elf, tool)
        assert captured["stack_frames"][0]["function"] is None
    else:
        result = read_fault_context(probe, elf, tool, memory)

    assert result["bfar"] == 0x30000200
    assert result["mmfar"] is None
    assert 0xE000ED34 not in [address for address, _ in probe.reads]
    assert result["cfsr_flags"] == ["PRECISERR", "BFARVALID"]
    assert result["hfsr_flags"] == ["FORCED"]
    assert result["exception_frame"]["stack"] == "psp"
    assert result["exception_frame"]["registers"]["pc"] == 0x08000100
    assert [(frame["kind"], frame["function"], frame["line"]) for frame in result["stack_frames"]] == [
        ("stacked_pc", "fault_here", 42), ("stacked_lr", "caller", 81)
    ]


@pytest.mark.parametrize("lr,sp,cfsr", [
    (0xFFFFFFF5, 0x20000100, 0),
    (0xFFFFFFED, 0x2001FFC0, 0),
    (0xFFFFFFFD, 0x20000100, 1 << 12),
])
def test_fault_refuses_invalid_or_out_of_bounds_exception_frame(memory, lr, sp, cfsr):
    from gnd.diagnostics import read_fault_context

    probe = FakeProbe(
        words={0xE000ED28: cfsr, 0xE000ED2C: 1 << 30},
        registers={"lr": lr, "psp": sp, "msp": sp, "xpsr": 0x01000003},
    )

    result = read_fault_context(probe, None, None, memory)

    assert result["exception_frame"] is None
    assert result["stack_frames"] == []
    assert result["frame_error"]
    assert probe.reads == [(0xE000ED28, 4), (0xE000ED2C, 4)]


def test_fault_keeps_numeric_frames_when_addr2line_times_out(tmp_path, memory, monkeypatch):
    from gnd.diagnostics import read_fault_context

    msp = 0x20000100
    probe = FakeProbe(
        words={0xE000ED28: 1 << 25, 0xE000ED2C: 0},
        registers={"lr": 0xFFFFFFE9, "msp": msp, "xpsr": 0x01000006},
        blocks={msp: struct.pack("<8I", 0, 0, 0, 0, 0, 0xFFFFFFF1, 0x08000300, 1 << 24)},
    )
    elf = tmp_path / "app.elf"
    elf.touch()

    def timeout(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", timeout)
    result = read_fault_context(probe, elf, Path("addr2line.exe"), memory)

    assert result["exception_frame"]["extended"] is True
    assert len(result["stack_frames"]) == 1
    assert result["stack_frames"][0]["address"] == 0x08000300
    assert result["stack_frames"][0]["function"] is None
    assert result["symbolization_error"]
    assert result["cfsr_flags"] == ["DIVBYZERO"]


@pytest.mark.parametrize("start,domain,accessible,cache_risk", [
    (0x20000104, "dtcm", False, False),
    (0x24000104, "axi_sram", True, True),
    (0x30047FF0, None, None, None),
])
def test_dma_uses_full_incrementing_memory_span(memory, start, domain, accessible, cache_risk):
    from gnd.diagnostics import inspect_dma_cache

    probe = FakeProbe(words={
        0xE000ED14: 1 << 16,
        0x40020440: (2 << 13) | (2 << 11) | (1 << 10) | 1,
        0x40020444: 16,
        0x40020448: 0x40001024,
        0x4002044C: start,
    })

    result = inspect_dma_cache(probe, "DMA2", 2, memory)

    assert result["registers"]["NDTR"] == 16
    buffer = result["buffers"]["M0AR"]
    assert buffer["length"] == 64
    assert buffer["region"] == domain
    assert buffer["dma_accessible"] is accessible
    assert buffer["dcache_risk"] is cache_risk
    assert buffer["cache_line_aligned"] is False


def test_dma_nonincrementing_buffer_touches_one_width(memory):
    from gnd.diagnostics import inspect_dma_cache

    probe = FakeProbe(words={
        0xE000ED14: 0,
        0x40020010: 1 << 11 | 1 << 13 | 1 << 6,
        0x40020014: 300,
        0x40020018: 0x40001024,
        0x4002001C: 0x30047FFE,
    })

    result = inspect_dma_cache(probe, 1, 0, memory)

    assert result["buffers"]["M0AR"]["length"] == 2
    assert result["buffers"]["M0AR"]["region"] == "d2_sram"
    assert result["buffers"]["M0AR"]["dcache_risk"] is False


@pytest.mark.parametrize("fifo,length,aligned", [(False, 12, True), (True, 12, False)])
def test_dma_uses_peripheral_width_in_direct_mode_and_packs_with_fifo(memory, fifo, length, aligned):
    from gnd.diagnostics import inspect_dma_cache

    probe = FakeProbe(words={
        0xE000ED14: 1 << 16,
        0x40020010: (2 << 13) | (1 << 11) | (1 << 10),
        0x40020014: 6,
        0x40020018: 0x40001024,
        0x4002001C: 0x30000102,
        0x40020024: (1 << 2) if fifo else 0,
    })

    result = inspect_dma_cache(probe, 1, 0, memory)

    assert result["buffers"]["M0AR"]["length"] == length
    assert result["buffers"]["M0AR"]["element_aligned"] is aligned


def test_memory_crc_checks_expected_value_and_rejects_boundary_crossing(memory):
    from gnd.diagnostics import read_memory_crc

    probe = FakeProbe(blocks={0x20000004: b"123456789"})

    result = read_memory_crc(probe, 0x20000004, 9, memory, expected_crc32=0xCBF43926)

    assert result["crc32"] == 0xCBF43926
    assert result["pass"] is True
    with pytest.raises(ValueError):
        read_memory_crc(probe, 0x2001FFFC, 5, memory)
    assert probe.reads == [(0x20000004, 9)]


def test_memory_crc_rejects_short_reads(memory):
    from gnd.diagnostics import read_memory_crc

    probe = FakeProbe(blocks={0x20000004: b"123"})
    with pytest.raises(RuntimeError, match="short SWD read"):
        read_memory_crc(probe, 0x20000004, 4, memory)


def test_svd_decode_uses_measured_bits_and_exact_address():
    from gnd.board.svd import decode_register

    board, _ = load_board(load_config(Path(__file__).parents[2] / "config.yaml"))
    result = decode_register(board, 0x58020800, 1 << 26 | 2 << 12)

    assert result["name"] == "GPIOC_MODER"
    assert result["value"] == 1 << 26 | 2 << 12
    assert result["fields"]["MODE13"] == 1
    assert result["fields"]["MODE6"] == 2
    assert result["fields"]["MODE5"] == 0
    with pytest.raises(KeyError):
        decode_register(board, 0x58020801, 0)
