import asyncio
from pathlib import Path
from uuid import uuid4

from gnd.board.facts import load_board
from gnd.daemon.boot import classify_mcu
from gnd.daemon.locks import HardwareLease, finish_in_thread
from gnd.discovery import resolve_serial_port
from gnd.harbor.timing import Recorder
from gnd.hygiene import probe_alias
from gnd.probe import BACKENDS
from gnd.uart.client import UartClient
from gnd.uart.protocol import PC13Protocol
from gnd.verify.assertions import swd_reg_assert
from gnd.verify.evidence import RegisterSnapshot
from gnd.verify.primitives import swd_gpio_freq


class BoardSession:
    def __init__(self, config, probe=None, uart=None):
        self.config = config
        self.board, self.profile = load_board(config)
        self.id = uuid4().hex
        self.recorder = Recorder(config.root / ".gnd" / f"daemon-{self.id}.jsonl", self.id)
        self.probe = probe or BACKENDS[config.probe.backend](config, self.recorder)
        self.uart = uart or UartClient(config.serial, port_resolver=lambda: resolve_serial_port(config))
        self.protocol = PC13Protocol()
        self.lease = HardwareLease()
        self.bus = asyncio.Lock()
        self.lifecycle = asyncio.Lock()
        self.connected = False
        self.probe_generation = 0
        self.current_elf: Path | None = None

    async def _open(self):
        if not self.connected:
            await finish_in_thread(self._connect_probe)

    def _connect_probe(self):
        self.probe.open()
        self.connected = True
        self.probe_generation += 1

    async def start(self):
        async with self.lifecycle:
            if self.uart.connection is None and getattr(self.uart, "reader", None) is None:
                await self.uart.start()
            try:
                await self._open()
            except Exception:
                await self.uart.close()
                raise

    async def close(self):
        try:
            if self.connected:
                await asyncio.to_thread(self.probe.close)
        finally:
            self.connected = False
            await self.uart.close()

    async def release_uart(self):
        async with self.lifecycle, self.lease.write(), self.bus:
            await self.uart.close()
        return self.status()

    async def acquire_uart(self):
        async with self.lifecycle, self.lease.write(), self.bus:
            await self.uart.start()
        return self.status()

    async def _probe_call(self, func, *args, disconnect_on_error=True):
        await self._open()
        worker = asyncio.create_task(asyncio.to_thread(func, *args))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            await asyncio.gather(worker, return_exceptions=True)
            raise
        except Exception:
            if disconnect_on_error:
                self.connected = False
                await asyncio.to_thread(self.probe.close)
            raise

    def status(self):
        return {
            "session_id": self.id, "probe_generation": self.probe_generation,
            "probe_opens": getattr(self.probe, "open_count", None),
            "cursor": self.uart.ring.cursor,
            "uart_connected": self.uart.connection is not None,
            "uart_port": getattr(self.uart, "active_port", None),
            "uart_disconnections": self.uart.disconnections,
            "probe_uid": probe_alias(self.config.probe.uid),
        }

    async def probe_healthy(self) -> bool:
        async with self.lease.read(), self.bus:
            if not self.connected:
                return False
            try:
                cpuid = await self._probe_call(
                    self.probe.read32, 0xE000ED00, disconnect_on_error=False,  # SCB CPUID
                )
            except Exception:
                return False
            return cpuid not in (0, 0xFFFFFFFF)

    def _boot_snapshot(self):
        was_halted = self.probe.is_halted()
        if not was_halted:
            self.probe.halt()
        try:
            pc = self.probe.read_core_register("pc") & ~1
            instruction = None
            flash = self.board.memory.get("flash")
            if flash and flash.base <= pc <= flash.base + flash.size - 2:
                instruction = int.from_bytes(bytes(self.probe.read_memory_block8(pc, 2)), "little")
            return {"registers": {"PC": pc, "xPSR": self.probe.read_core_register("xpsr"),
                                  "CFSR": self.probe.read32(0xE000ED28)},
                    "thumb_self_branch": instruction == 0xE7FE}
        finally:
            if not was_halted:
                self.probe.resume()

    async def _flash_locked(self, path: Path | None, initial_cursor: int, boot_timeout=6.0,
                            diagnose_silent=False):
        cursor = self.uart.ring.cursor
        generation = self.uart.disconnections
        if self.uart.connection is None:
            raise RuntimeError("UART must be open before flash/reset")
        if path is None:
            await self._probe_call(self.probe.reset)
            method = "reset"
        else:
            self.current_elf = None
            method = await self._probe_call(self.probe.flash, path)
            self.current_elf = path
        try:
            boot = await self.uart.wait(cursor, self.protocol.boot, self.protocol, boot_timeout, generation)
        except TimeoutError as exc:
            if not diagnose_silent:
                text = self.protocol.text(self.uart.ring.since(cursor))[-256:]
                raise TimeoutError(f"{method} did not produce BOOT_OK on UART. Received {text!r}") from exc
            samples = [await self._probe_call(self._boot_snapshot)]
            if classify_mcu(samples) == "TIMEOUT_SILENT":
                await asyncio.sleep(0.015)
                samples.append(await self._probe_call(self._boot_snapshot))
            return {**self.status(), "boot_state": classify_mcu(samples), "swd": samples,
                    "boot_cursor": cursor, "method": method}
        return {**self.status(), "boot": boot, "boot_state": "MCU_RUNNING", "request_cursor": initial_cursor,
                "boot_cursor": cursor, "method": method}

    async def flash(self, path: Path | None, *, diagnose_silent=False):
        initial_cursor = self.uart.ring.cursor
        async with self.lease.write(), self.bus:
            return await self._flash_locked(path, initial_cursor, 1.0 if diagnose_silent else 6.0,
                                            diagnose_silent)

    def _registers(self):
        return RegisterSnapshot({name: self.probe.read32(address)
                                 for name, address in self.board.registers.items()})

    async def registers(self):
        async with self.lease.read(), self.bus:
            snapshot = await self._probe_call(self._registers)
            return {**self.status(), "registers": snapshot.values}

    def _measure(self, hz: int):
        registers = self.board.registers
        bit = self.profile.bit
        enr = self.probe.read32(registers["RCC_AHB4ENR"])
        moder = self.probe.read32(registers["GPIOC_MODER"])
        if not swd_reg_assert(enr, 4, 4) or not swd_reg_assert(moder, 3 << (bit * 2), 1 << (bit * 2)):
            raise RuntimeError("GPIOC clock or PC13 output mode precondition failed")
        address = registers[self.profile.input_register]
        return swd_gpio_freq(lambda: self.probe.read32(address), 1 << bit, hz)

    async def _measure_locked(self, hz: int):
        command, pattern = self.protocol.request(hz)
        cursor = self.uart.ring.cursor
        generation = self.uart.disconnections
        await self.uart.write(command)
        try:
            ack = await self.uart.wait(cursor, pattern, self.protocol, 2, generation)
        except TimeoutError as exc:
            text = self.protocol.text(self.uart.ring.since(cursor))[-256:]
            raise TimeoutError(f"SET_HZ {hz} did not receive its UART acknowledgement. Received {text!r}") from exc
        await asyncio.sleep(self.profile.settle_s)
        measured = await self._probe_call(self._measure, hz)
        if self.uart.disconnections != generation:
            raise RuntimeError("UART disconnected during measurement")
        return {**measured.result(), **self.status(), "response": ack,
                "command_cursor": cursor}

    async def measure(self, hz: int):
        async with self.lease.read(), self.bus:
            return await self._measure_locked(hz)

    async def verify(self, path: Path):
        initial_cursor = self.uart.ring.cursor
        samples = []
        rows = []
        async with self.lease.write(), self.bus:
            with self.recorder.span("verifier.flash", "flash") as span:
                flashed = await self._flash_locked(path, initial_cursor)
                if flashed["boot_state"] != "MCU_RUNNING":
                    raise RuntimeError(f"verification target boot state: {flashed['boot_state']}")
            rows.append(span.operation.model_dump(mode="json"))
            with self.recorder.span("verifier.registers", "verify") as span:
                snapshot = await self._probe_call(self._registers)
            rows.append(span.operation.model_dump(mode="json"))
            for hz in self.profile.frequencies:
                with self.recorder.span(f"verifier.measure.{hz}hz", "verify") as span:
                    samples.append(await self._measure_locked(hz))
                rows.append(span.operation.model_dump(mode="json"))
        return {"flash": flashed, "registers": snapshot.values, "samples": samples, "operations": rows}
