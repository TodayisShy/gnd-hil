import asyncio
import hashlib
import re
import time
from pathlib import Path
from uuid import uuid4

from gnd.daemon.locks import finish_in_thread
from gnd.diagnostics import read_memory_crc
from gnd.diagnostics.memory import region_for_span
from gnd.harbor.task import copy_verifier_sources
from gnd.hygiene import compiler_diagnostics
from gnd.verify.assertions import swd_reg_assert
from gnd.verify.primitives import swd_gpio_freq
from gnd.verify.evidence import write_json
from gnd.verify.dma_task import verify_dma_task
from gnd.recipes.bench_build import build, validate_elf


class PC13Protocol:
    boot = re.compile(rb"\[BOOT_OK\] STM32H743_(?:PC13|DMA)_READY\r?\n")
    pulse = ord("!")

    @classmethod
    def text(cls, events: list[tuple[int, float, int]]) -> bytes:
        return bytes(byte for _, _, byte in events if byte != cls.pulse)

    @classmethod
    def pulses(cls, events: list[tuple[int, float, int]]) -> list[float]:
        return [timestamp for _, timestamp, byte in events if byte == cls.pulse]

    def request(self, hz: int) -> tuple[bytes, re.Pattern[bytes]]:
        if type(hz) is not int or not 1 <= hz <= 20:
            raise ValueError("PC13 frequency must be an integer from 1 to 20 Hz")
        return (f"SET_HZ {hz}\n".encode("ascii"),
                re.compile(fr"(?:^|\n)OK HZ={hz}\r?\n".encode("ascii")))


class BenchPolicy:
    require_readback = True
    build = staticmethod(build)

    def protocol(self, cfg):
        return PC13Protocol()

    def validate(self, cfg, elf, route):
        if route == "verify":
            valid = elf.is_relative_to(cfg.root / "runs") and elf.parent.name == "clean-build"
        else:
            valid = elf.is_relative_to(cfg.root / ".gnd" / "dev-build")
        if not valid or elf.name != "app.elf":
            raise ValueError("ELF is outside the allowed build directory for this operation")
        validate_elf(elf)

    @staticmethod
    async def deploy(bench, cfg, device, data):
        start = time.perf_counter()
        source = bench._source(data["source_dir"])
        try:
            async with bench.build_lock:
                key = hashlib.sha256(str(source).encode()).hexdigest()[:16]
                stage = cfg.root / ".gnd" / "agent-build-sources" / cfg.board / key
                await finish_in_thread(copy_verifier_sources, cfg, source, stage)
                elf = await finish_in_thread(build, cfg, stage, device.recorder)
        except (RuntimeError, ValueError) as exc:
            return {"status": "BUILD_FAILED", "diagnostics": compiler_diagnostics(str(exc)),
                    "build_log": str(exc)}
        flashed = await device.flash(elf, diagnose_silent=True)
        if data.get("compact") and flashed["boot_state"] == "MCU_RUNNING":
            return {"ok": True, "boot": flashed["boot_state"],
                    "flash_kb": round(elf.with_suffix(".bin").stat().st_size / 1024, 2),
                    "elapsed_s": round(time.perf_counter() - start, 3)}
        return {"elf": str(elf), **flashed}

    @staticmethod
    async def verify_gate(bench, cfg, device, spec, *, compact=False):
        start = time.perf_counter()
        if spec.get("kind", "pc13-frequency") not in {"pc13-frequency", "memory-crc32", "dma-cache-copy"}:
            raise ValueError("unknown verifier primitive")
        if spec.get("kind") == "memory-crc32":
            address, length, crc = (spec.get(key) for key in ("address", "length", "expected_crc32"))
            if (type(address) is not int or type(length) is not int or type(crc) is not int
                    or not 0 < length <= 65536 or not 0 <= crc <= 0xFFFFFFFF
                    or region_for_span(device.board.memory, address, length) is None):
                raise ValueError("memory CRC requires a valid board span of 1–65536 bytes and an expected CRC32")
        source = bench._source(spec["source_dir"])
        run = cfg.root / "runs" / "verify-gate" / uuid4().hex
        staged = run / "source"
        await finish_in_thread(copy_verifier_sources, cfg, source, staged)
        elf = await finish_in_thread(build, cfg, staged, device.recorder, clean_dir=run / "clean-build")
        if spec.get("kind") == "dma-cache-copy":
            async with device.lease.write(), device.bus:
                with device.recorder.span("verifier.dma.flash", "flash"):
                    flashed = await device._flash_locked(elf, device.uart.ring.cursor)
                with device.recorder.span("verifier.dma.readback", "verify"):
                    result = await device._probe_call(verify_dma_task, device.probe, device.board.memory)
                result["flash"] = flashed
                passed = result["passed"] and flashed["boot"].startswith("[BOOT_OK] STM32H743_DMA_READY")
        elif spec.get("kind") == "memory-crc32":
            async with device.lease.write(), device.bus:
                flashed = await device._flash_locked(elf, device.uart.ring.cursor)
                if flashed["boot_state"] != "MCU_RUNNING":
                    raise RuntimeError(f"verification target boot state: {flashed['boot_state']}")
                result = await device._probe_call(
                    lambda: read_memory_crc(device.probe, spec["address"], spec["length"],
                                            device.board.memory, expected_crc32=spec["expected_crc32"])
                )
                passed = result["pass"]
        else:
            result = await device.verify(elf)
            passed = all(
                sample["mode"] == "swd_idr"
                and sample["sample_rate_hz"] >= device.profile.min_sample_rate_hz
                and sample["error_pct"] is not None
                and sample["error_pct"] <= device.profile.error_limit_pct
                for sample in result["samples"]
            )
        path = run / "evidence.json"
        elf_sha256 = await asyncio.to_thread(lambda: hashlib.sha256(elf.read_bytes()).hexdigest())
        write_json(path, {"passed": bool(passed), "elf_sha256": elf_sha256, "reading": result,
                          "board": cfg.board, "session_id": device.id})
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if compact and passed:
            return {"ok": True, "passed": True, "run_id": run.name,
                    "elapsed_s": round(time.perf_counter() - start, 3)}
        return {"passed": bool(passed), "reading": result, "evidence_path": str(path),
                "evidence_sha256": digest, "elf_sha256": elf_sha256}

    @staticmethod
    def _measure(board, hz: int):
        registers = board.board.registers
        bit = board.profile.bit
        enr = board.probe.read32(registers["RCC_AHB4ENR"])
        moder = board.probe.read32(registers["GPIOC_MODER"])
        if not swd_reg_assert(enr, 4, 4) or not swd_reg_assert(moder, 3 << (bit * 2), 1 << (bit * 2)):
            raise RuntimeError("GPIOC clock or PC13 output mode precondition failed")
        address = registers[board.profile.input_register]
        return swd_gpio_freq(lambda: board.probe.read32(address), 1 << bit, hz)

    @staticmethod
    async def _measure_locked(board, hz: int):
        command, pattern = board.protocol.request(hz)
        cursor = board.uart.ring.cursor
        generation = board.uart.disconnections
        await board.uart.write(command)
        try:
            ack = await board.uart.wait(cursor, pattern, board.protocol, 2, generation)
        except TimeoutError as exc:
            text = board.protocol.text(board.uart.ring.since(cursor))[-256:]
            raise TimeoutError(f"SET_HZ {hz} did not receive its UART acknowledgement. Received {text!r}") from exc
        await asyncio.sleep(board.profile.settle_s)
        measured = await board._probe_call(BenchPolicy._measure, board, hz)
        if board.uart.disconnections != generation:
            raise RuntimeError("UART disconnected during measurement")
        return {**measured.result(), **board.status(), "response": ack,
                "command_cursor": cursor}

    @staticmethod
    async def measure(board, hz: int):
        async with board.lease.read(), board.bus:
            return await BenchPolicy._measure_locked(board, hz)

    @staticmethod
    async def verify(board, path: Path):
        initial_cursor = board.uart.ring.cursor
        samples = []
        rows = []
        async with board.lease.write(), board.bus:
            with board.recorder.span("verifier.flash", "flash") as span:
                flashed = await board._flash_locked(path, initial_cursor)
                if flashed["boot_state"] != "MCU_RUNNING":
                    raise RuntimeError(f"verification target boot state: {flashed['boot_state']}")
            rows.append(span.operation.model_dump(mode="json"))
            with board.recorder.span("verifier.registers", "verify") as span:
                snapshot = await board._probe_call(board._registers)
            rows.append(span.operation.model_dump(mode="json"))
            for hz in board.profile.frequencies:
                with board.recorder.span(f"verifier.measure.{hz}hz", "verify") as span:
                    samples.append(await BenchPolicy._measure_locked(board, hz))
                rows.append(span.operation.model_dump(mode="json"))
        return {"flash": flashed, "registers": snapshot.values, "samples": samples, "operations": rows}
