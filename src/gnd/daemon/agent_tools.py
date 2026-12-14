import asyncio
import hashlib
import time
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

from gnd.board.fact_gate import fact_gate
from gnd.board.svd import decode_register
from gnd.build.builder import build
from gnd.build.doctor import doctor
from gnd.daemon.locks import finish_in_thread
from gnd.daemon.session import BoardSession
from gnd.daemon.locks import HardwareLease
from gnd.daemon.interaction import parse_steps
from gnd.daemon.events import EventBus
from gnd.diagnostics import (
    addr2line_for_gcc,
    analyze_map,
    inspect_dma_cache,
    read_fault_context,
    read_memory_crc,
)
from gnd.diagnostics.memory import region_for_span
from gnd.diagnostics.fault import symbolize_fault_context
from gnd.discovery import resolve_serial_port, scan
from gnd.harbor.task import copy_verifier_sources
from gnd.harbor.timing import Recorder
from gnd.hygiene import compiler_diagnostics
from gnd.probe.mailbox import prove_mailbox_symbol, swd_mailbox_write
from gnd.transport.pool import TransportPool
from gnd.transport.recovery import RecoveryController
from gnd.transport.ssh import SshAdapter, cross_build
from gnd.uart.client import UartClient
from gnd.uart.script import run_script_steps
from gnd.verify.evidence import write_json
from gnd.verify.dma_task import verify_dma_task

TOOLS = {"inspect_bench", "build_and_deploy", "interact_and_watch", "diagnose_target",
         "verify_gate", "recover", "swd_mailbox_write", "api/v1/uart/script"}


class UartOnlySession:
    def __init__(self, config, event_sink=None):
        self.config = config
        self.id = uuid4().hex
        self.recorder = Recorder(config.root / ".gnd" / f"uart-{self.id}.jsonl", self.id)
        self.uart = UartClient(config.serial, port_resolver=lambda: resolve_serial_port(config),
                                event_sink=event_sink, board_id=config.board, session_id=self.id)
        self.lease = HardwareLease()
        self.bus = asyncio.Lock()
        self._ssh_ok = False

    async def start(self):
        await self.uart.start()
        if getattr(self.config, "uart_init_cols", None):
            try:
                await self.uart.write(f"stty cols {self.config.uart_init_cols}\n".encode("ascii"))
            except (OSError, RuntimeError):
                pass

    async def close(self):
        await self.uart.close()

    async def release_uart(self):
        await self.uart.close()
        return self.status()

    async def acquire_uart(self):
        await self.uart.start()
        return self.status()

    def status(self):
        return {"session_id": self.id, "board_id": self.config.board,
                "uart_connected": self.uart.connection is not None,
                "uart_port": self.uart.active_port, "uart_disconnections": self.uart.disconnections,
                "uart_last_error": self.uart.last_error}


def hardware_config(cfg):
    if cfg.serial is None:
        return cfg
    port = resolve_serial_port(cfg)
    if port is None:
        raise ValueError(f"no unique serial device matched board {cfg.board}")
    return cfg.model_copy(update={"serial": cfg.serial.model_copy(update={"port": port})})


class AgentBench:
    def __init__(self, board):
        self.primary = board
        self.cfg = board.config
        self.events = EventBus(self.cfg.root, self.cfg.board, getattr(board, "id", uuid4().hex))
        if hasattr(board, "uart"):
            board.uart.event_sink = lambda operation_id, event_type, direction, data: self.events.emit(
                operation_id=operation_id, channel="uart", direction=direction,
                event_type=event_type, data=data, board_id=self.cfg.board,
                session_id=getattr(board, "id", self.events.session_id))
        self.artifacts = self.cfg.root / ".gnd" / "linux-build"
        self.claimed_ports = {}
        self.claimed_probes = {}
        self.primary_mcu = self.cfg.recipe == "mcu-cortex-m"
        if self.primary_mcu and self.cfg.serial:
            self.claimed_ports[self.cfg.serial.port.casefold()] = self.cfg.board
        if self.primary_mcu and self.cfg.probe:
            self.claimed_probes[self.cfg.probe.uid.casefold()] = self.cfg.board
        self.pool = TransportPool({
            board_id: lambda board_id=board_id: self._make_transport(board_id)
            for board_id in self.cfg.board_ids if board_id != self.cfg.board or not self.primary_mcu
        })
        self.build_lock = asyncio.Lock()
        self.requests = {board_id: asyncio.Lock() for board_id in self.cfg.board_ids}
        self.lease_holders: dict[str, str] = {}

    @asynccontextmanager
    async def request_lease(self, board_id, deadline, holder=None):
        # asyncio.Lock grants contended acquisitions in arrival order.
        async with asyncio.timeout_at(deadline), self.requests[board_id]:
            if holder is not None:
                self.lease_holders[board_id] = holder
            try:
                yield
            finally:
                if holder is not None:
                    self.lease_holders.pop(board_id, None)

    def status_summary(self, board_id=None):
        if self.primary_mcu and (board_id is None or board_id == self.cfg.board):
            result = self.primary.status()
            result["events"] = self.events.metrics()
            return result
        boards = self.pool.snapshot()
        for name, details in boards.items():
            details["lease_holder"] = self.lease_holders.get(name)
            details["events"] = self.events.metrics()
        if board_id is not None:
            try:
                return boards[board_id]
            except KeyError as exc:
                raise ValueError(f"unknown board: {board_id!r}") from exc
        return {"boards": boards}

    def _make_transport(self, board_id):
        cfg = hardware_config(self.cfg.for_board(board_id))
        if cfg.serial is None:
            raise ValueError(f"{board_id} requires a configured UART")
        if self.claimed_ports.get(cfg.serial.port.casefold(), board_id) != board_id:
            raise ValueError("configured UART is already bound to another board")
        if cfg.probe and self.claimed_probes.get(cfg.probe.uid.casefold(), board_id) != board_id:
            raise ValueError("configured probe is already bound to another board")
        event_sink = lambda operation_id, event_type, direction, data: self.events.emit(
            operation_id=operation_id, channel="uart", direction=direction,
                event_type=event_type, data=data, board_id=cfg.board)
        if cfg.recipe == "linux-soc-ssh" and cfg.ssh:
            uart = UartClient(cfg.serial, port_resolver=lambda: resolve_serial_port(cfg),
                              event_sink=event_sink, board_id=cfg.board, session_id=self.events.session_id)
            known_hosts = cfg.ssh.known_hosts or cfg.root / ".gnd" / f"known_hosts_{board_id}"
            device = SshAdapter.from_config(cfg.ssh.model_copy(update={"known_hosts": known_hosts}), uart,
                                             artifact_root=self.artifacts,
                                             uart_init_cols=cfg.uart_init_cols,
                                             event_sink=lambda operation_id, event_type, direction, data:
                                             self.events.emit(operation_id=operation_id, channel="ssh",
                                                              direction=direction, event_type=event_type, data=data,
                                                              board_id=cfg.board))
        elif cfg.recipe == "linux-soc-uart":
            device = UartOnlySession(cfg, event_sink=event_sink)
        elif cfg.recipe == "mcu-cortex-m" and cfg.probe:
            device = BoardSession(cfg)
        else:
            raise ValueError(f"{cfg.recipe} requires a configured runnable backend")
        self.claimed_ports[cfg.serial.port.casefold()] = board_id
        if cfg.probe:
            self.claimed_probes[cfg.probe.uid.casefold()] = board_id
        return device

    @asynccontextmanager
    async def device(self, board_id):
        if board_id == self.cfg.board and self.primary_mcu:
            await self.primary.start()
            yield self.primary
        else:
            async with self.pool.lease(board_id) as device:
                yield device

    async def discover(self, *, probe=False, check_ssh=False):
        verified = ()
        occupied_ports = self.claimed_ports.copy()
        if isinstance(self.primary, BoardSession):
            occupied_ports.pop(self.cfg.serial.port.casefold(), None)
            if self.primary.uart.connection is not None and self.primary.uart.active_port:
                occupied_ports[self.primary.uart.active_port.casefold()] = self.cfg.board
        if isinstance(self.primary, BoardSession) and await self.primary.probe_healthy():
            verified = (self.primary.config.probe.uid,)
        return await asyncio.to_thread(
            scan, self.cfg, probe=probe, check_ssh=check_ssh,
            occupied_serial_ports=occupied_ports, leased_probe_uids=self.claimed_probes,
            swd_verified_probe_uids=verified,
        )

    async def inspect(self, board_id=None, recipe=None):
        cfg = self.cfg.for_board(board_id)
        topology = await self.discover()
        gate = fact_gate(cfg, recipe, discovery=topology)
        checks = None
        if (recipe or cfg.recipe) == "mcu-cortex-m" and cfg.board == self.cfg.board:
            checks = await asyncio.to_thread(doctor, cfg, self.primary.recorder,
                                             uart_status=self.primary.uart.connection is not None,
                                             probe_status=topology["boards"][cfg.board].get("swd_verified", False))
        return {"board_id": cfg.board, "topology": topology, "gate": gate, "doctor": checks}

    def _source(self, name, *, directory=True):
        path = (self.cfg.root / name).resolve(strict=True)
        if not path.is_relative_to(self.cfg.root) or (path.is_dir() if directory else path.is_file()) is False:
            raise ValueError("source must be inside the configured repository")
        return path

    async def _deploy(self, cfg, device, data):
        start = time.perf_counter()
        if isinstance(device, SshAdapter):
            source = self._source(data["source_dir"], directory=False)
            artifact = self.artifacts / cfg.board / uuid4().hex / source.stem
            if cfg.ssh.cross_compiler is None:
                raise ValueError("configure the Linux cross compiler")
            await cross_build(cfg.ssh.cross_compiler, source, artifact)
            return await device.deploy(artifact)
        source = self._source(data["source_dir"])
        try:
            async with self.build_lock:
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

    async def _interact(self, device, data):
        steps, batch = parse_steps(data)
        prompt = getattr(device.config, "shell_prompt", None)
        if prompt is None and getattr(device.config, "recipe", "").startswith("linux-soc"):
            prompt = "__gnd_default_shell_prompt__"
        if prompt is not None:
            steps = [step.model_copy(update={"wait_pattern": prompt})
                     if step.channel == "uart" and step.wait_pattern is None else step
                     for step in steps]
        if isinstance(device, SshAdapter):
            if any(step.channel == "swd_mailbox" for step in steps):
                raise ValueError("this adapter does not support the SWD mailbox")
            if any(step.channel == "uart" and not SshAdapter.allowed_uart_command(
                    step.command, ssh_reachable=device._ssh_ok is True) for step in steps):
                raise ValueError("use an approved Linux console diagnostic command")
            return await self._interact_steps(device, steps, batch, data.get("operation_id"))
        if any(step.channel == "ssh" for step in steps):
            raise ValueError("this adapter does not support SSH")
        async with device.lease.write(), device.bus:
            if any(step.channel == "swd_mailbox" for step in steps):
                await asyncio.to_thread(prove_mailbox_symbol, device.current_elf)
            return await self._interact_steps(device, steps, batch, data.get("operation_id"))

    async def _interact_steps(self, device, steps, batch, operation_id=None):
        start = time.perf_counter()
        observations = []
        for step in steps:
            if step.channel == "swd_mailbox":
                result = await device._probe_call(
                    lambda: swd_mailbox_write(device.probe, step.hz, timeout_s=step.timeout),
                    disconnect_on_error=False,
                )
            elif step.channel == "ssh":
                result = await device.run(step.command, timeout=step.timeout, operation_id=operation_id)
            else:
                result = await self._uart_window(device.uart, step.command, step.wait_pattern,
                                                 step.timeout, getattr(device, "protocol", None),
                                                 echo=getattr(device.config, "uart_echo", None))
            observations.append(result)
            if result.get("ok") is False or result.get("returncode", 0) != 0:
                break
            if step.wait_pattern is not None and not result["matched"]:
                break
        if not batch:
            result = observations[0]
            result.setdefault("timing_ms", {})["interaction"] = round((time.perf_counter() - start) * 1000, 3)
            return result
        elapsed = round((time.perf_counter() - start) * 1000, 3)
        last = observations[-1]
        passed = (len(observations) == len(steps) and last.get("ok") is not False
                  and last.get("returncode", 0) == 0
                  and (steps[-1].wait_pattern is None or last["matched"]))
        return {"ok": passed, "steps": observations, "elapsed_ms": elapsed}

    @staticmethod
    async def _uart_window(uart, command, pattern, timeout, protocol=None, *, collect=True, echo=None):
        cursor = uart.ring.cursor
        generation = uart.disconnections
        # Match simple ASCII lines using a compiled regular expression and bounded input.
        from gnd.uart.watch import compile_wait_pattern

        expression = compile_wait_pattern(pattern)
        start = time.perf_counter()
        matched = False
        match_latency_ms = None
        wrote = False
        echo_end = 0 if echo is False else None
        try:
            async with asyncio.timeout(timeout):
                await uart.write((command + "\n").encode("ascii"))
                wrote = True
                while expression or collect:
                    event = uart.line_changed if expression else uart.changed
                    event.clear()
                    if generation != uart.disconnections:
                        raise RuntimeError("UART generation changed during capture")
                    events = uart.ring.since(cursor)
                    if expression:
                        lines = [item for item in events if not protocol or item[2] != protocol.pulse][-8192:]
                        content = bytes(item[2] for item in lines)
                        limit = sum(item[0] < uart.completed_cursor for item in lines)
                        match_content = content[:limit]
                        if echo_end is None:
                            state, candidate = AgentBench._echo_boundary(match_content, command)
                            if state == "incomplete":
                                await event.wait()
                                continue
                            echo_end = candidate
                        if limit > echo_end and expression.search(match_content[echo_end:].replace(b"\r", b"")):
                            match_latency_ms = round((time.perf_counter() - uart.completed_at) * 1000, 3)
                            matched = True
                            break
                    await event.wait()
        except TimeoutError:
            if not wrote:
                raise TimeoutError("UART write exceeded the step deadline") from None
        if generation != uart.disconnections:
            raise RuntimeError("UART generation changed during capture")
        events = uart.ring.since(cursor)
        content = protocol.text(events) if protocol else bytes(event[2] for event in events)
        return {"cursor": uart.ring.cursor, "start_cursor": cursor,
                "text": content.decode("utf-8", "replace"), "matched": matched,
                "wake_ms": match_latency_ms, "elapsed_ms": round((time.perf_counter() - start) * 1000, 3)}

    @staticmethod
    def _echo_boundary(content: bytes, command: str):
        expected = command.encode("ascii")
        index = 0
        for character in expected:
            while index < len(content) and content[index] in b"\r\n":
                index += 1
            if index >= len(content):
                return "incomplete", None
            if content[index] != character:
                return "none", 0
            index += 1
        while index < len(content) and content[index] in b"\r\n":
            index += 1
        return "matched", index

    async def _script(self, device, script):
        if isinstance(device, SshAdapter) and any(
            step.send not in {"uname", "uptime", "free", "dmesg"} for step in script.steps
        ):
            raise ValueError("use an approved Linux console diagnostic command")

        async def execute(step):
            result = await self._uart_window(device.uart, step.send, step.expect_regex, step.timeout_s,
                                             getattr(device, "protocol", None), collect=False)
            result["ok"] = step.expect_regex is None or result["matched"]
            result["send"] = step.send
            encoded = result["text"].encode("utf-8")
            if len(encoded) > 1024:
                result["text"] = encoded[-1024:].decode("utf-8", "ignore")
                result["text_truncated"] = True
            return result

        if isinstance(device, BoardSession):
            async with device.lease.write(), device.bus:
                return await run_script_steps(script, execute)
        return await run_script_steps(script, execute)

    async def _diagnose(self, device, data):
        mode = data["mode"]
        if mode == "system_health" and isinstance(device, SshAdapter):
            return await device.system_health()
        if not isinstance(device, BoardSession):
            raise ValueError("diagnostic mode unavailable for this board")
        if mode == "map_summary":
            elf = device.current_elf
            if elf is None:
                raise ValueError("deploy a verified ELF before analyzing its map")
            return await asyncio.to_thread(analyze_map, elf.with_suffix(".map"), device.board.memory)
        if mode == "fault_context":
            def capture():
                was_halted = device.probe.is_halted()
                if not was_halted:
                    device.probe.halt()
                try:
                    return read_fault_context(device.probe, None, None, device.board.memory)
                finally:
                    if not was_halted:
                        device.probe.resume()

            async with device.lease.write(), device.bus:
                context = await device._probe_call(capture)
                elf = device.current_elf
            if elf is not None:
                context = await asyncio.to_thread(symbolize_fault_context, context, elf,
                    addr2line_for_gcc(device.config.toolchain.arm_none_eabi_gcc))
            reason = context["summary"]
            if context["cfsr"] & (1 << 9) and context["bfar"] is not None:
                reason = f"Precise data bus fault at 0x{context['bfar']:08x}. " + reason
            elif context["cfsr"] & (1 << 1) and context["mmfar"] is not None:
                reason = f"Memory protection fault at 0x{context['mmfar']:08x}. " + reason
            return {**context, "root_cause_summary": reason}
        async with device.lease.write(), device.bus:
            if mode == "dma_cache":
                return await device._probe_call(inspect_dma_cache, device.probe,
                                                data.get("controller", 1), data.get("stream", 0),
                                                device.board.memory)
            if mode == "regs_decode":
                name = data["register"]
                value = await device._probe_call(device.probe.read32, device.board.registers[name])
                return decode_register(device.board, name, value)
        raise ValueError(f"unknown diagnostic mode: {mode}")

    async def _verify(self, cfg, device, spec, *, compact=False):
        start = time.perf_counter()
        if not isinstance(device, BoardSession):
            raise ValueError("this verifier requires an MCU SWD session")
        if spec.get("kind", "pc13-frequency") not in {"pc13-frequency", "memory-crc32", "dma-cache-copy"}:
            raise ValueError("unknown verifier primitive")
        if spec.get("kind") == "memory-crc32":
            address, length, crc = (spec.get(key) for key in ("address", "length", "expected_crc32"))
            if (type(address) is not int or type(length) is not int or type(crc) is not int
                    or not 0 < length <= 65536 or not 0 <= crc <= 0xFFFFFFFF
                    or region_for_span(device.board.memory, address, length) is None):
                raise ValueError("memory CRC requires a valid board span of 1–65536 bytes and an expected CRC32")
        source = self._source(spec["source_dir"])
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

    async def dispatch(self, route, data):
        cfg = self.cfg.for_board(data.get("board_id"))
        operation_id = data.get("operation_id") or uuid4().hex
        self.events.emit(operation_id=operation_id, channel="agent", direction="in",
                         event_type="agent_request", data={"route": route, "board_id": cfg.board})
        if route == "inspect_bench":
            result = await self.inspect(cfg.board, data.get("recipe"))
            self.events.emit(operation_id=operation_id, channel="system", direction="meta",
                             event_type="command_completed", data={"route": route, "ok": True})
            return result
        gate = fact_gate(cfg)
        if not gate["ok"]:
            return gate
        async with self.device(cfg.board) as device:
            if hasattr(device.uart, "set_operation"):
                device.uart.set_operation(operation_id)
            try:
                if route in {"build_and_deploy", "verify_gate"} and not isinstance(device, (BoardSession, SshAdapter)):
                    raise ValueError(f"{route} is unavailable for the {cfg.recipe} recipe")
                if route == "build_and_deploy":
                    return await self._deploy(cfg, device, data)
                if route == "interact_and_watch":
                    return await self._interact(device, data)
                if route == "api/v1/uart/script":
                    return await self._script(device, data["script"])
                if route == "swd_mailbox_write":
                    return await self._interact(device, {"channel": "swd_mailbox", "hz": data["hz"],
                                                         "timeout_s": data.get("timeout_s")})
                if route == "diagnose_target":
                    return await self._diagnose(device, data)
                if route == "verify_gate":
                    return await self._verify(cfg, device, data["spec"], compact=data.get("compact") is True)
                if route == "recover" and isinstance(device, BoardSession):
                    class RecoveryAdapter:
                        async def sysresetreq(self):
                            await device._probe_call(device.probe.sysresetreq)

                        async def connect_under_reset(self):
                            await device._probe_call(device.probe.connect_under_reset)
                            device.probe_generation += 1

                    async with device.lease.write(), device.bus:
                        return await RecoveryController(RecoveryAdapter(), device.uart).recover(
                            data["level"], confirm=data.get("confirm_power_cycle") is True
                        )
            finally:
                if hasattr(device.uart, "set_operation"):
                    device.uart.set_operation(None)
        raise ValueError("operation unavailable for board")
