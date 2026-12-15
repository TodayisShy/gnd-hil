import asyncio
import hmac
import json
import secrets
import os
import time
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from gnd.recipes import MCU_RECIPES
from gnd.build.doctor import doctor
from gnd.daemon.agent_tools import TOOLS, AgentBench
from gnd.daemon.ipc import HOST, authorized_bearer, token_path, operation_budget
from gnd.daemon.ipc import request as request
from gnd.daemon.locks import finish_in_thread
from gnd.daemon.session import BoardSession
from gnd.timing import Recorder
from gnd.hygiene import clean_payload, redact
from gnd.uart.client import Mirror
from gnd.uart.script import load_script

PRIMITIVES = {"flash", "peek", "reset"}
MAX_BODY = 65536


async def connected_request(reader, operation):
    work = asyncio.create_task(operation)
    disconnected = asyncio.create_task(reader.read(1))
    try:
        done, _ = await asyncio.wait((work, disconnected), return_when=asyncio.FIRST_COMPLETED)
        if work not in done:
            raise ConnectionError("IPC client closed or sent an extra request")
        return work.result()
    finally:
        for task in (work, disconnected):
            if not task.done():
                task.cancel()
        await asyncio.gather(work, disconnected, return_exceptions=True)


async def primitive(events, board, route, data):
    operation = data["operation_id"]

    def emit(kind, **details):
        events.emit(board_id=board.config.board, session_id=board.id, operation_id=operation,
                    channel="system", direction="meta", event_type=kind, data={"route": route, **details})

    emit("command_started")
    board.uart.set_operation(operation)
    try:
        result = await dispatch(board, route, data)
        if route == "flash":
            result["verified"] = data.get("verify", True)
            result["operation_id"] = operation
    except BaseException as exc:
        emit("transport_error", error=type(exc).__name__)
        emit("command_completed", ok=False)
        raise
    finally:
        board.uart.set_operation(None)
    emit("command_completed", ok=True, method=result.get("method"),
         verified=result.get("verified"), boot_state=result.get("boot_state"))
    return result


async def dispatch(board, route, data):
    cfg = board.config
    if route in {"flash", "verify"}:
        elf = Path(data["elf"]).resolve(strict=True)
        await asyncio.to_thread(board.policy.validate, cfg, elf, route)
        if route == "verify":
            return await board.verify(elf)
        verify, sector = data.get("verify", True), data.get("sector_erase", False)
        if type(verify) is not bool or type(sector) is not bool:
            raise ValueError("invalid flash flags")
        if not verify and board.policy.require_readback:
            raise ValueError("selected policy requires read-back")
        return await board.flash(elf, verify=verify, sector_erase=sector)
    if route == "peek":
        return await board.peek(data["addr"], data["length"])
    if route == "reset" and "mode" in data:
        return await board.reset(data["mode"])
    if route == "reset":
        return await board.flash(None)
    if route == "measure":
        return await board.measure(data["hz"])
    if route == "registers":
        return await board.registers()
    if route == "status":
        return board.status()
    if route == "cursor":
        events = board.uart.ring.since(data["cursor"])
        raw = board.protocol.text(events)
        return {**board.status(), "hex": raw.hex(), "text": raw.decode("utf-8", "replace"),
                "pulses": board.protocol.pulses(events)}
    if route == "doctor":
        probe_status = await board.probe_healthy() if isinstance(board, BoardSession) else None
        return await asyncio.to_thread(doctor, cfg, board.recorder,
                                       uart_status=board.uart.connection is not None,
                                       probe_status=probe_status)
    if route == "stop":
        return {"stopping": True}
    if route == "release_uart" and hasattr(board, "release_uart"):
        return await board.release_uart()
    if route == "acquire_uart" and hasattr(board, "acquire_uart"):
        return await board.acquire_uart()
    raise ValueError("unknown daemon route")


class DiscoveryEndpoint:
    def __init__(self, cfg):
        self.config = cfg
        self.id = uuid4().hex
        self.recorder = Recorder(cfg.root / ".gnd" / f"daemon-{self.id}.jsonl", self.id)
        self.uart = SimpleNamespace(mirror=Mirror(), connection=None)

    async def start(self):
        pass

    async def close(self):
        pass

    def status(self):
        return {"session_id": self.id, "board_id": self.config.board, "recipe": self.config.recipe}


async def serve(cfg, *, board=None, ready=None):
    selected = cfg.for_board()
    if board is None:
        board = (BoardSession(selected) if selected.recipe in MCU_RECIPES
                 else DiscoveryEndpoint(selected))
    bench = AgentBench(board)
    await bench.events.start()
    stopped = asyncio.Event()
    token = secrets.token_hex(32)
    clients = set()
    startup_error = None
    state_path = cfg.state_dir / "daemon-status.json"

    refresh = None
    previous = None

    def write_file(payload):
        temporary = state_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(state_path)

    async def write_state(status, error=None):
        nonlocal previous
        summary = bench.status_summary()
        current = summary["boards"][cfg.board]
        uart_status = current["status"]
        uart_connected = uart_status == "connected"
        uart_port = current["port"]
        lease_holder = current["lease_holder"]
        ssh_status = current["ssh_status"]
        last_error = current["last_error"]
        payload = {
            "status": status, "pid": os.getpid(), "config_path": str(cfg.config_path),
            "board_id": cfg.board, "recipe": cfg.recipe,
            "http_port": cfg.runtime.http_port, "mirror_port": cfg.runtime.mirror_port,
            "event_port": cfg.runtime.event_port,
            "uart_connected": uart_connected, "uart_status": uart_status,
            "uart_port": uart_port, "lease_holder": lease_holder,
            "ssh_status": ssh_status, "last_error": last_error,
            "summary": summary, "error": error,
        }
        if payload != previous:
            await finish_in_thread(write_file, payload)
            previous = payload

    async def refresh_state():
        while True:
            await asyncio.sleep(0.1)
            try:
                await write_state("running", startup_error)
            except OSError:
                # A busy file on Windows must not interrupt hardware operations.
                continue

    async def reply(reader, writer):
        task = asyncio.current_task()
        clients.add(task)
        route = ""
        status = "400 Bad Request"
        payload = {"error": "invalid request"}
        try:
            async with asyncio.timeout(3):
                raw = await reader.readuntil(b"\r\n\r\n")
                start, *header_lines = raw.decode("ascii").split("\r\n")
                method, path, protocol = start.split()
                headers = {name.strip().lower(): value.strip()
                           for name, value in (line.split(":", 1) for line in header_lines if line)}
                if method != "POST" or protocol not in {"HTTP/1.0", "HTTP/1.1"}:
                    raise ValueError("expected HTTP POST")
                # Header names are case-insensitive. The generated token is lower-case hex.
                if not authorized_bearer(headers.get("authorization", ""), token):
                    status = "401 Unauthorized"
                    raise ValueError("invalid IPC authorization")
                length = int(headers.get("content-length", "0"))
                if not 0 < length <= MAX_BODY:
                    raise ValueError("invalid body size")
                data = json.loads(await reader.readexactly(length))
                if not isinstance(data, dict):
                    raise ValueError("expected object body")
                route = path.removeprefix("/")
            phase = {"flash": "flash", "reset": "flash", "doctor": "env_setup",
                     "status": "env_setup", "stop": "env_setup",
                     "inspect_bench": "env_setup", "build_and_deploy": "build",
                     "recover": "flash", "interact_and_watch": "agent_loop",
                     "api/v1/uart/script": "agent_loop"}.get(route, "verify")
            with board.recorder.span(f"daemon.{route}", phase, persist=route != "status") as span:
                if route == "stop":
                    value = await dispatch(board, route, data)
                elif route == "status":
                    value = bench.status_summary(data.get("board_id"))
                elif route == "scan":
                    value = await bench.discover(probe=data.get("probe", False), check_ssh=data.get("check_ssh", False))
                elif route in {"release_uart", "acquire_uart"}:
                    board_id = cfg.for_board(data.get("board_id")).board
                    if not cfg.for_board(board_id).serial:
                        raise ValueError("UART not configured")
                    deadline = asyncio.get_running_loop().time() + min(10, cfg.runtime.max_operation_timeout_s)
                    holder = f"{route}:{uuid4().hex}"

                    async def change_uart_lease():
                        async with bench.request_lease(board_id, deadline, holder=holder):
                            bench.events.emit(board_id=board_id, operation_id=holder, channel="agent",
                                              direction="in", event_type="agent_request", data={"route": route})
                            async with bench.device(board_id) as device:
                                bench.active_channels[board_id] = {"uart"}
                                if route == "acquire_uart":
                                    bench.claim_uart(board_id)
                                try:
                                    value = await getattr(device, route)()
                                except Exception as exc:
                                    if route == "acquire_uart":
                                        bench.drop_uart_claim(board_id)
                                    bench.uart_errors[board_id] = str(exc)
                                    raise
                                if route == "release_uart":
                                    bench.drop_uart_claim(board_id)
                                    bench.released.add(board_id)
                                else:
                                    bench.released.discard(board_id)
                                bench.uart_errors.pop(board_id, None)
                                return value

                    value = await connected_request(reader, change_uart_lease())
                else:
                    board_id = cfg.for_board(data.get("board_id") if route in TOOLS | PRIMITIVES | {"push", "pull"} else None).board
                    budget = operation_budget(cfg, route, data)
                    if route == "api/v1/uart/script":
                        script = load_script({"steps": data.get("steps")})
                        data = {"board_id": board_id, "script": script}
                        budget = min(selected.runtime.max_operation_timeout_s, script.budget + 5)
                    deadline = asyncio.get_running_loop().time() + budget
                    holder = f"{route}:{uuid4().hex}"
                    async def execute():
                        async with bench.request_lease(board_id, deadline, holder=holder):
                            data["operation_id"] = holder
                            if route in {"push", "pull"}:
                                target = cfg.for_board(board_id)
                                if target.recipe != "linux-soc-ssh" or not target.ssh:
                                    raise ValueError("file transfer requires Linux SSH or NFS configuration")
                                channels = {"ssh"} if target.ssh.transfer_mode == "scp" else {"nfs"}
                                async with bench.device(board_id, channels) as device:
                                    transfer = device.push_file if route == "push" else device.pull_file
                                    return await transfer(local_path=Path(data["local_path"]),
                                                          remote_path=data["remote_path"],
                                                          timeout=budget, operation_id=holder)
                            if route in PRIMITIVES:
                                if cfg.for_board(board_id).recipe not in MCU_RECIPES:
                                    raise ValueError("MCU recipe required")
                                channels = {"swd"}
                                if route == "flash" and cfg.for_board(board_id).serial:
                                    channels.add("uart")
                                async with bench.device(board_id, channels) as device:
                                    return await primitive(bench.events, device, route, data)
                            if route in TOOLS:
                                dispatch_started = time.perf_counter()
                                value = await bench.dispatch(route, data)
                                if isinstance(value, dict):
                                    value.setdefault("timing_ms", {})["dispatch"] = round(
                                        (time.perf_counter() - dispatch_started) * 1000, 3)
                                ok = (value.get("ok", True) and value.get("passed", True)
                                      and value.get("returncode", 0) == 0)
                                bench.events.emit(board_id=board_id, operation_id=holder, channel="system",
                                                  direction="meta", event_type="command_completed",
                                                  data={"route": route, "ok": ok,
                                                        "elapsed_s": time.perf_counter() - dispatch_started})
                                return value
                            if startup_error and route in {"verify", "measure"}:
                                await board.start()
                            return await dispatch(board, route, data)

                    value = await connected_request(reader, execute())
                    if route == "api/v1/uart/script":
                        value = redact(value, bench.claimed_probes)
                    elif route in TOOLS:
                        value = clean_payload(value, cfg.root / ".gnd" / "context", bench.claimed_probes)
                if route in TOOLS:
                    span.response_bytes = len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            status = "200 OK"
            payload = {"data": value, "operation": span.operation.model_dump(mode="json")}
        except Exception as exc:
            detail = f"channel wait/execution timeout ({route})" if isinstance(exc, TimeoutError) else str(exc)
            message = redact(f"{type(exc).__name__}: {detail}", bench.claimed_probes)
            payload = {"error": message[:4096]}
        try:
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
            writer.write((f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
                          f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode() + body)
            await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()
            clients.discard(task)
            if route == "stop" and status == "200 OK":
                stopped.set()

    async def event_reply(reader, writer):
        subscription = None
        try:
            raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
            headers = {
                name.strip().lower(): value.strip()
                for name, value in (line.split(":", 1) for line in raw.decode("ascii").split("\r\n")[1:] if line)
            }
            if not authorized_bearer(headers.get("authorization", ""), token):
                writer.write(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
                raise ValueError("invalid event stream authorization")
            query = headers.get("x-gnd-since", "0")
            channels = headers.get("x-gnd-channel")
            board_filter = headers.get("x-gnd-board")
            query = query.strip()
            channels = channels.strip() if channels else channels
            selected = None if not channels or channels == "all" else set(channels.split(","))
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/x-ndjson\r\nConnection: close\r\n\r\n")
            await writer.drain()
            subscription = bench.events.subscribe(since=int(query), channels=selected, board_id=board_filter)
            for event in subscription.replay:
                writer.write(event.model_dump_json().encode() + b"\n")
            await asyncio.wait_for(writer.drain(), 1)
            while True:
                event = await subscription.get()
                if event is None:
                    break
                writer.write(event.model_dump_json().encode() + b"\n")
                await asyncio.wait_for(writer.drain(), 1)
        except (OSError, ValueError, asyncio.TimeoutError):
            pass
        except Exception:
            pass
        finally:
            if subscription is not None:
                subscription.close()
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    path = token_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    http = None
    events_http = None
    try:
        http = await asyncio.start_server(reply, HOST, cfg.runtime.http_port, start_serving=False)
        events_http = await asyncio.start_server(event_reply, HOST, cfg.runtime.event_port, start_serving=False)
        async with http:
            async with events_http:
                with board.recorder.span("daemon.start", "env_setup"):
                    try:
                        if isinstance(board, BoardSession):
                            if selected.serial:
                                await board.ensure_uart()
                        else:
                            await board.start()
                    except (OSError, RuntimeError, ValueError) as exc:
                        startup_error = str(exc)
                    uart_mirror = getattr(board.uart, "mirror", Mirror())
                    mirror = await asyncio.start_server(uart_mirror.handle, HOST, cfg.runtime.mirror_port)
                    path.write_text(token, encoding="ascii")
                    await http.start_serving()
                    await events_http.start_serving()
                async with mirror:
                    await write_state("running", startup_error)
                    refresh = asyncio.create_task(refresh_state())
                    if ready is not None:
                        details = board.status()
                        if startup_error:
                            details["startup_error"] = redact(startup_error, bench.claimed_probes)
                        ready(details)
                    await stopped.wait()
    finally:
        if refresh:
            refresh.cancel()
            await asyncio.gather(refresh, return_exceptions=True)
        if http is not None and events_http is None:
            http.close()
            await http.wait_closed()
        try:
            if path.read_text(encoding="ascii").strip() == token:
                path.unlink(missing_ok=True)
        except (FileNotFoundError, OSError, UnicodeError):
            pass
        if clients:
            await asyncio.gather(*clients, return_exceptions=True)
        try:
            await bench.pool.close()
        finally:
            try:
                await board.close()
            finally:
                await bench.events.close()
                bench.released.update(name for name in cfg.board_ids if cfg.for_board(name).serial)
                await write_state("stopped", startup_error)
