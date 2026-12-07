from struct import unpack_from

import pytest
from elftools.elf.elffile import ELFFile

from gnd.build.builder import build
from gnd.config import load_config
from gnd.harbor.timing import Recorder


@pytest.fixture(scope="module")
def firmware_elf(tmp_path_factory):
    config = load_config()
    tools = config.toolchain
    if tools is None or not all(path.is_file() for path in (
        tools.arm_none_eabi_gcc, tools.cmake, tools.ninja
    )):
        pytest.skip("configured STM32 build tools are unavailable")
    tmp = tmp_path_factory.mktemp("firmware-mailbox")
    source = config.root / "templates/stm32h743-base-template"
    path = build(config, source, Recorder(tmp / "build.jsonl", "offline"),
                 clean_dir=tmp / "build")
    with path.open("rb") as stream:
        yield ELFFile(stream)


def test_mailbox_reserves_one_uninitialized_axi_sram_cache_line(firmware_elf):
    elf = firmware_elf
    assert elf.little_endian
    symbols = elf.get_section_by_name(".symtab")
    matches = symbols.get_symbol_by_name("g_hil_ctrl")
    assert matches, "the host cannot resolve the firmware mailbox"
    symbol, = matches
    assert symbol["st_value"] == 0x24000000
    assert symbol["st_size"] == 28
    assert symbol["st_info"]["bind"] == "STB_GLOBAL"
    section = elf.get_section(symbol["st_shndx"])
    assert section["sh_type"] == "SHT_NOBITS"
    assert section["sh_addr"] == 0x24000000
    assert section["sh_addralign"] >= 32
    assert section["sh_size"] == 32


def test_usart1_and_tim6_use_their_hardware_interrupt_vectors(firmware_elf):
    elf = firmware_elf
    symbols = elf.get_section_by_name(".symtab")
    vectors = elf.get_section_by_name(".isr_vector").data()
    for irq, handler in ((37, "USART1_IRQHandler"), (54, "TIM6_DAC_IRQHandler")):
        matches = symbols.get_symbol_by_name(handler)
        assert matches, f"missing interrupt handler {handler}"
        symbol, = matches
        assert symbol["st_value"] & 1, "vector target must be a Thumb address"
        assert unpack_from("<I", vectors, (16 + irq) * 4)[0] == symbol["st_value"]
