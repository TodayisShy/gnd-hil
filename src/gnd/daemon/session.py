import asyncio
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from gnd.board.facts import load_board
from gnd.daemon.boot import classify_mcu
from gnd.daemon.locks import HardwareLease, finish_in_thread
from gnd.discovery import resolve_serial_port
from gnd.timing import Recorder
from gnd.hygiene import probe_alias
from gnd.probe import BACKENDS
from gnd.uart.client import UartClient
from gnd.recipes.policy import policy_for
from gnd.verify.evidence import RegisterSnapshot


class BoardSession:
    def __init__(self, config, probe=None, uart=None):
        self.config = config
        self.board, self.profile = load_board(config)
        self.id = uuid4().hex
        self.recorder = Recorder(config.root / ".gnd" / f"daemon-{self.id}.jsonl", self.id)
        self.probe = probe
        if self.probe is None and config.probe:
            self.probe = BACKENDS[config.probe.backend](config, self.recorder)
        self.swd_verified_at = self.swd_error = None
        self.uart = uart or UartClient(config.serial, port_resolver=lambda: resolve_serial_port(config))
        self.policy = policy_for(config)
        self.protocol = self.policy.protocol(config)
        self.lease = HardwareLease()
        self.bus = asyncio.Lock()
        self.lifecycle = asyncio.Lock()
        self.uart_released = False
        self.connected = False
        self.probe_generation = 0
        self.current_elf: Path | None = None

    async def _open(self):
        if not self.connected:
            if self.probe is None:
                raise ValueError("SWD probe is not configured")
            try:
                await finish_in_thread(self._connect_probe)
            except Exception as exc:
                self.swd_error = str(exc)
                raise

    def _connect_probe(self):
        self.probe.open()
        self.connected = True
        self.probe_generation += 1

    async def ensure_uart(self):
        if not self.config.serial or self.uart_released:
            raise ValueError("UART not configured or released")
        async with self.lifecycle:
            if self.uart.connection is None and getattr(self.uart, "reader", None) is None:
                await self.uart.start()

    async def start(self):
        if self.config.serial and not self.uart_released:
            await self.ensure_uart()
        if self.probe:
            await self._open()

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
            self.uart_released = True
        return self.status()

    async def acquire_uart(self):
        async with self.lifecycle, self.lease.write(), self.bus:
            await self.uart.start()
            self.uart_released = False
        return self.status()

    async def _probe_call(self, func, *args, disconnect_on_error=True):
        await self._open()
        worker = asyncio.create_task(asyncio.to_thread(func, *args))
        try:
            result = await asyncio.shield(worker)
            self.swd_verified_at = datetime.now(timezone.utc).isoformat()
            self.swd_error = None
            return result
        except asyncio.CancelledError:
            await asyncio.gather(worker, return_exceptions=True)
            raise
        except Exception as exc:
            self.swd_error = str(exc)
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
            "uart_verified_at": getattr(self.uart, "last_verified_at", None),
            "uart_disconnections": self.uart.disconnections,
            "probe_uid": probe_alias(self.config.probe.uid) if self.config.probe else None,
            "swd_connected": self.connected, "swd_last_error": self.swd_error,
            "swd_verified_at": self.swd_verified_at,
            "swd_verified": bool(self.connected and self.swd_verified_at and not self.swd_error),
            "uart_released": self.uart_released, "uart_last_error": getattr(self.uart, "last_error", None),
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
            if cpuid in (0, 0xFFFFFFFF):
                self.swd_verified_at = None
                self.swd_error = "invalid SWD CPUID"
                return False
            return True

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
                            diagnose_silent=False, verify=True, sector_erase=False):
        cursor = self.uart.ring.cursor
        generation = self.uart.disconnections
        if self.uart.connection is None and (self.config.serial or self.protocol.boot):
            raise RuntimeError("UART must be open for configured boot capture")
        if path is None:
            await self._probe_call(self.probe.reset)
            method = "reset"
        else:
            self.current_elf = None
            if verify and not sector_erase:
                method = await self._probe_call(self.probe.flash, path)
            else:
                method = await self._probe_call(lambda: self.probe.flash(
                    path, verify=verify, sector_erase=sector_erase))
            self.current_elf = path
        if self.protocol.boot is None:
            return {**self.status(), "boot": None, "boot_state": "UNOBSERVED",
                    "request_cursor": initial_cursor, "boot_cursor": cursor, "method": method}
        try:
            boot = await self.uart.wait(cursor, self.protocol.boot, self.protocol, boot_timeout, generation)
        except TimeoutError as exc:
            if not diagnose_silent:
                text = self.protocol.text(self.uart.ring.since(cursor))[-256:]
                raise TimeoutError(f"{method} did not match the configured boot pattern on UART. Received {text!r}") from exc
            samples = [await self._probe_call(self._boot_snapshot)]
            if classify_mcu(samples) == "TIMEOUT_SILENT":
                await asyncio.sleep(0.015)
                samples.append(await self._probe_call(self._boot_snapshot))
            return {**self.status(), "boot_state": classify_mcu(samples), "swd": samples,
                    "boot_cursor": cursor, "method": method}
        return {**self.status(), "boot": boot, "boot_state": "MCU_RUNNING", "request_cursor": initial_cursor,
                "boot_cursor": cursor, "method": method}

    async def flash(self, path: Path | None, *, diagnose_silent=False, verify=True, sector_erase=False):
        initial_cursor = self.uart.ring.cursor
        async with self.lease.write(), self.bus:
            return await self._flash_locked(path, initial_cursor, 1.0 if diagnose_silent else 6.0,
                                            diagnose_silent, verify, sector_erase)

    def _registers(self):
        return RegisterSnapshot({name: self.probe.read32(address)
                                 for name, address in self.board.registers.items()})

    async def registers(self):
        async with self.lease.read(), self.bus:
            snapshot = await self._probe_call(self._registers)
            return {**self.status(), "registers": snapshot.values}

    async def measure(self, hz):
        return await self.policy.measure(self, hz)

    async def verify(self, path):
        return await self.policy.verify(self, path)

    async def peek(self, addr, length):
        if (type(addr) is not int or type(length) is not int or not 1 <= length <= 65536
                or not 0 <= addr <= 2**32 - length):
            raise ValueError("expected a 32-bit address and 1..65536 bytes")
        async with self.lease.read(), self.bus:
            block = bytes(await self._probe_call(self.probe.read_memory_block8, addr, length))
            if len(block) != length:
                raise RuntimeError("short SWD read")
            return {"addr": addr, "length": length, "hex": block.hex()}

    async def reset(self, mode):
        async with self.lease.write(), self.bus:
            cursor = self.uart.ring.cursor
            actual = await self._probe_call(self.probe.reset, mode)
            return {**self.status(), "mode": actual, "boot_cursor": cursor}
