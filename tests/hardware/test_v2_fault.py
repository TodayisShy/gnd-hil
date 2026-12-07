import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from gnd.config import load_config
from gnd.daemon.server import request
from gnd.harbor.task import copy_sources

pytestmark = [
    pytest.mark.hardware,
    pytest.mark.skipif(os.environ.get("GND_RUN_HARDWARE") != "1", reason="opt in to board I/O"),
]


def test_silent_bus_fault_and_pc13_restore():
    config = load_config()
    board = config.board
    template = config.root / "templates/stm32h743-base-template"
    root = config.root / ".gnd"
    initial = request(config, "status")["data"]

    def call(tool, **kwargs):
        return request(config, tool, board_id=board, **kwargs)["data"]

    with TemporaryDirectory(prefix="v2-fault-", dir=root) as directory:
        source = Path(directory) / "source"
        copy_sources(template, source)
        main = source / "Core/Src/main.c"
        text = main.read_text(encoding="utf-8")
        marker = '    uart_write("[BOOT_OK] STM32H743_PC13_READY\\n");'
        assert text.count(marker) == 1
        # Read the first address beyond the configured H743 D2 SRAM range.
        fault = "    (void)*(volatile const uint32_t *)0x30048000UL;"
        text = text.replace(marker, fault + "\n" + marker)
        fault_line = text[:text.index(fault)].count("\n") + 1
        main.write_text(text, encoding="utf-8", newline="\n")
        try:
            boot = call("build_and_deploy", source_dir=str(source))
            assert boot["boot_state"] == "MCU_HARDFAULT", boot
            context = call("diagnose_target", mode="fault_context")
            assert context["cfsr"] & (1 << 9), context
            assert context["bfar"] == 0x30048000, context
            assert any(Path(frame["file"]).name == "main.c" and frame["line"] == fault_line
                       for frame in context["stack_frames"] if frame["file"]), context
            mapping = call("diagnose_target", mode="map_summary")
            dma = call("diagnose_target", mode="dma_cache", controller=1, stream=0)
            assert mapping["sections"] and {"flash", "dtcm", "axi_sram", "d2_sram"} <= set(mapping["regions"])
            assert {"CCR", "CR", "M0AR", "PAR", "NDTR"} <= set(dma["registers"])
            print("GND_FAULT_EVIDENCE " + json.dumps({
                "boot": boot, "fault": context, "regions": mapping["regions"], "dma": dma,
            }))
        finally:
            restored = call("build_and_deploy", source_dir=str(template))
            assert restored["boot_state"] == "MCU_RUNNING", restored
    result = call("verify_gate", spec={"source_dir": str(template)})
    assert result["passed"], result
    final = request(config, "status")["data"]
    assert final["session_id"] == initial["session_id"]
    assert final["probe_opens"] == initial["probe_opens"]
    assert final["uart_disconnections"] == initial["uart_disconnections"]
    print("GND_PC13_EVIDENCE " + json.dumps({
        "evidence_path": result["evidence_path"], "initial": initial, "final": final,
    }))
