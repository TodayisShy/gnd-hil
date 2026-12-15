"""Trusted gnd-hil McuPolicy plugin for STM32H743 TinyIMU-Edge INT8 Q31i STREAM."""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import struct
import subprocess
import time
from pathlib import Path

from elftools.elf.elffile import ELFFile

from gnd.daemon.boot import classify_mcu
from gnd.daemon.locks import finish_in_thread
from gnd.diagnostics import addr2line_for_gcc, read_fault_context
from gnd.diagnostics.fault import symbolize_fault_context
from gnd.recipes.policy import ExternalElfPolicy

SCB_CCR = 0xE000ED14
SCB_CFSR = 0xE000ED28
E211_MAGIC = 0x45323131
E216_MAGIC = 0x45323136
SYSCLK_HZ = 75_000_000
TIS1_MAGIC = b"TIS1"
TIS1_VERSION = 1


def _elf_symbol_addr(elf: Path, symbol: str) -> int | None:
    with elf.open("rb") as stream:
        image = ELFFile(stream)
        symtab = image.get_section_by_name(".symtab")
        if symtab is None:
            return None
        matches = symtab.get_symbol_by_name(symbol)
        if not matches:
            return None
        return int(matches[0].entry["st_value"])


def _crc16_ccitt_false(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if (crc & 0x8000) else (crc << 1) & 0xFFFF
    return crc


def _pack_tis1(seq: int, xyz6: list[float] | tuple[float, ...]) -> bytes:
    body = struct.pack("<4sBI6f", TIS1_MAGIC, TIS1_VERSION, seq & 0xFFFFFFFF, *[float(v) for v in xyz6])
    return body + struct.pack("<H", _crc16_ccitt_false(body))


def _decode_e211(blob: bytes) -> dict:
    if len(blob) < 56:
        raise ValueError(f"short E211 read: {len(blob)} < 56")
    fields = struct.unpack_from("<14I", blob, 0)
    names = (
        "magic",
        "backend",
        "opt_level",
        "diag",
        "q31i_ready",
        "sysclk",
        "infer_stack_cfg",
        "input_stack_cfg",
        "log_stack_cfg",
        "hb_stack_cfg",
        "infer_stack_min_rem",
        "input_stack_min_rem",
        "log_stack_min_rem",
        "hb_stack_min_rem",
    )
    return {k: int(v) for k, v in zip(names, fields)}


def _decode_e216_header(blob: bytes) -> dict:
    if len(blob) < 100:
        raise ValueError(f"short E216 read: {len(blob)}")
    hdr = struct.unpack_from("<10I", blob, 0)
    infer_ok_hop = list(struct.unpack_from("<2I", blob, 40))
    cls_raw_hop = list(struct.unpack_from("<2i", blob, 48))
    cls_ema_hop = list(struct.unpack_from("<2i", blob, 56))
    cls_raw_iso = list(struct.unpack_from("<3i", blob, 64))
    raw_crc_hop = list(struct.unpack_from("<2I", blob, 76))
    raw_crc_iso = list(struct.unpack_from("<3I", blob, 84))
    return {
        "magic": int(hdr[0]),
        "n_hop": int(hdr[1]),
        "n_iso": int(hdr[2]),
        "backend": int(hdr[3]),
        "opt_level": int(hdr[4]),
        "cnn_int8_diag": int(hdr[5]),
        "e216_diag": int(hdr[6]),
        "q31i_ready": int(hdr[7]),
        "fft_backend": int(hdr[8]),
        "sysclk": int(hdr[9]),
        "infer_ok_hop": infer_ok_hop,
        "cls_raw_hop": cls_raw_hop,
        "cls_ema_hop": cls_ema_hop,
        "cls_raw_iso": cls_raw_iso,
        "raw_crc_hop": raw_crc_hop,
        "raw_crc_iso": raw_crc_iso,
    }


def _resolve_tool(configured: Path | None, name: str) -> str:
    if configured is not None and configured.exists():
        return str(configured)
    found = shutil.which(name)
    if found is None:
        raise FileNotFoundError(f"required toolchain binary not found: {name}")
    return found


class TinyImuPolicy(ExternalElfPolicy):
    """CMake/Ninja + SWD/UART policy for STM32H743 TinyIMU-Edge firmware."""

    require_readback = True

    def validate(self, cfg, elf: Path, route: str) -> None:
        super().validate(cfg, elf, route)
        with elf.open("rb") as stream:
            image = ELFFile(stream)
            names = {sec.name for sec in image.iter_sections()}
            types = {sec.header["sh_type"] for sec in image.iter_sections()}
            if ".debug_info" not in names:
                raise ValueError("ELF missing .debug_info section (-g3 required)")
            if "SHT_ARM_EXIDX" not in types and ".ARM.exidx" not in names and ".ARM" not in names:
                raise ValueError("ELF missing ARM unwind index (.ARM / ARM_EXIDX)")

    def build(self, cfg, source, recorder, *, clean_dir=None) -> Path:
        src = Path(source).resolve(strict=True)
        if src.is_file() and src.suffix.lower() == ".elf":
            self.validate(cfg, src, "flash")
            return src
        if not src.is_dir() or not (src / "CMakeLists.txt").is_file():
            raise ValueError(f"expected CMake source directory or .elf file: {src}")

        tc = getattr(cfg, "toolchain", None)
        gcc = _resolve_tool(tc.arm_none_eabi_gcc if tc else None, "arm-none-eabi-gcc")
        cmake = _resolve_tool(tc.cmake if tc else None, "cmake")
        ninja = _resolve_tool(tc.ninja if tc else None, "ninja")
        build_dir = Path(clean_dir).resolve() if clean_dir else (src / "build")

        env = os.environ.copy()
        extra_paths = [str(Path(gcc).resolve().parent), str(Path(ninja).resolve().parent)]
        env["PATH"] = os.pathsep.join(extra_paths) + os.pathsep + env.get("PATH", "")

        toolchain_file = src / "cmake" / "arm-none-eabi.cmake"
        cfg_cmd = [cmake, "-S", str(src), "-B", str(build_dir), "-G", "Ninja", f"-DCMAKE_MAKE_PROGRAM={ninja}"]
        if toolchain_file.is_file():
            cfg_cmd.append(f"-DCMAKE_TOOLCHAIN_FILE={toolchain_file}")

        for cmd in (cfg_cmd, [cmake, "--build", str(build_dir)]):
            proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120, check=False)
            if proc.returncode != 0:
                raise RuntimeError(f"TinyIMU build failed ({' '.join(cmd)}):\n{proc.stdout}\n{proc.stderr}")

        elf = build_dir / "app.elf"
        self.validate(cfg, elf, "flash")
        return elf

    async def deploy(self, bench, cfg, device, data) -> dict:
        elf = await finish_in_thread(self.build, cfg, data["source_dir"], device.recorder)
        res = await device.flash(elf, diagnose_silent=True)
        out = {"elf": str(elf), **res}
        if res.get("boot_state") != "MCU_RUNNING":
            async with device.lease.write(), device.bus:
                def capture():
                    was_halted = device.probe.is_halted()
                    if not was_halted:
                        device.probe.halt()
                    try:
                        return read_fault_context(device.probe, None, None, device.board.memory)
                    finally:
                        if not was_halted:
                            device.probe.resume()

                ctx = await device._probe_call(capture)
            if getattr(cfg, "toolchain", None):
                ctx = await asyncio.to_thread(
                    symbolize_fault_context, ctx, elf, addr2line_for_gcc(cfg.toolchain.arm_none_eabi_gcc)
                )
            out["fault_context"] = ctx
        return out

    async def verify_gate(self, bench, cfg, device, spec, *, compact=False) -> dict:
        kind = spec.get("kind")
        if kind == "memory-crc32":
            return await super().verify_gate(bench, cfg, device, spec, compact=compact)
        if kind != "tinyimu-e216-e211":
            raise ValueError(f"unsupported verify_gate kind for TinyImuPolicy: {kind}")
        if device.current_elf is None or not Path(device.current_elf).is_file():
            raise ValueError("deploy firmware before running tinyimu-e216-e211 verify_gate")

        elf = Path(device.current_elf)
        e211_addr = _elf_symbol_addr(elf, "g_tinyimu_e211_id")
        e216_addr = _elf_symbol_addr(elf, "g_tinyimu_e216_id")
        if e211_addr is None or e216_addr is None:
            raise ValueError("ELF missing g_tinyimu_e211_id or g_tinyimu_e216_id symbols")

        await asyncio.sleep(0.5)
        async with device.lease.read(), device.bus:
            def read_swd():
                ccr = int(device.probe.read32(SCB_CCR))
                cfsr = int(device.probe.read32(SCB_CFSR))
                b_e211 = bytes(device.probe.read_memory_block8(e211_addr, 56))
                b_e216 = bytes(device.probe.read_memory_block8(e216_addr, 100))
                return ccr, cfsr, _decode_e211(b_e211), _decode_e216_header(b_e216)

            ccr, cfsr, e211, e216 = await device._probe_call(read_swd)

        cache_ok = bool(ccr & (1 << 17)) and bool(ccr & (1 << 16))
        e211_ok = (
            e211["magic"] == E211_MAGIC
            and e211["backend"] == 1
            and e211["opt_level"] == 2
            and e211["diag"] == 0
            and e211["q31i_ready"] == 1
            and e211["sysclk"] == SYSCLK_HZ
        )
        e216_ok = (
            e216["magic"] == E216_MAGIC
            and e216["q31i_ready"] == 1
            and e216["sysclk"] == SYSCLK_HZ
            and e216["infer_ok_hop"] == [1, 1]
            and e216["cls_raw_hop"] == [5, 7]
            and e216["cls_ema_hop"] == [5, 5]
            and e216["cls_raw_iso"] == [5, 7, 1]
        )

        # Optional live UART hop384 excitation if samples provided
        uart_res = None
        hop_raw = spec.get("hop_raw_f32")
        if hop_raw is not None and len(hop_raw) == 2:
            # Build continuous 384x6 samples: hop[0] (256) + hop[1][128:] (128)
            stream_samples = []
            for t in range(256):
                stream_samples.append([hop_raw[0][c][t] for c in range(6)])
            for t in range(128, 256):
                stream_samples.append([hop_raw[1][c][t] for c in range(6)])
            async with device.lease.write(), device.bus:
                await device.uart.write(b"MODE STREAM\n")
                await asyncio.sleep(0.15)
                cursor = device.uart.ring.cursor
                buf = bytearray()
                t0 = time.perf_counter()
                for seq, sample in enumerate(stream_samples):
                    buf.extend(_pack_tis1(seq, sample))
                    if len(buf) >= 35 * 8 or seq == len(stream_samples) - 1:
                        await device.uart.write(bytes(buf))
                        buf.clear()
                    due = t0 + (seq + 1) * 0.010
                    rem = due - time.perf_counter()
                    if rem > 0:
                        await asyncio.sleep(rem)
                deadline = time.perf_counter() + 5.0
                text = ""
                i_lines = []
                while time.perf_counter() < deadline:
                    text = bytes(item[2] for item in device.uart.ring.since(cursor)).decode("utf-8", errors="replace")
                    i_lines = re.findall(r"I n=\d+ raw=(-?\d+) ema=(-?\d+)", text)
                    if len(i_lines) >= 2:
                        break
                    await asyncio.sleep(0.05)
                uart_res = {
                    "i_pairs": [[int(a), int(b)] for a, b in i_lines],
                    "pass": i_lines[:2] == [("5", "5"), ("7", "5")],
                    "raw_tail": text[-512:] if not compact else "",
                }

        passed = cache_ok and cfsr == 0 and e211_ok and e216_ok and (uart_res is None or uart_res["pass"])
        return {
            "passed": passed,
            "cache_ok": cache_ok,
            "scb_ccr": ccr,
            "cfsr": cfsr,
            "e211": e211,
            "e216_summary": e216,
            "uart": uart_res,
        }
