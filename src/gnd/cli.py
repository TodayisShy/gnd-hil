import argparse
import json
import sys
import time
from pathlib import Path
from urllib.error import URLError
from uuid import uuid4

from gnd.config import ConfigError, ROOT, load_config
from gnd.daemon.ipc import request
from gnd.init import PROFILES, initialize_bench
from gnd.timing import Recorder


def emit(payload):
    print(json.dumps(payload, ensure_ascii=True, allow_nan=False), flush=True)


def run(cfg, args, journal):
    command = args.command

    def remote(route, **data):
        response = request(cfg, route, **data)
        journal.append(response["operation"])
        return response["data"]

    if command in {"push", "pull"}:
        return remote(command, board_id=args.board, local_path=str(args.local_path.expanduser().absolute()),
                      remote_path=args.remote_path,
                      timeout_s=args.timeout_s if args.timeout_s is not None else cfg.runtime.max_operation_timeout_s)
    if command == "flash-elf":
        return remote("flash", board_id=args.board, elf=str(args.elf.expanduser().resolve()),
                      verify=args.verify, sector_erase=args.sector_erase)
    if command == "reset":
        return remote("reset", board_id=args.board, mode=args.mode)
    if command == "uart":
        return remote(args.action + "_uart", board_id=args.board)
    if command == "peek":
        if args.format == "u32" and args.length % 4:
            raise ValueError("u32 length must be a multiple of four bytes")
        result = remote("peek", board_id=args.board, addr=args.addr, length=args.length)
        if args.format == "u32":
            import struct
            block = bytes.fromhex(result.pop("hex"))
            result["u32"] = [word for word, in struct.iter_unpack("<I", block)]
        return result
    if command == "doctor":
        name = args.recipe or cfg.recipe
        if name != "mcu-cortex-m":
            from gnd.discovery import scan
            from gnd.recipes import validate_recipe

            return validate_recipe(cfg, name, discovery=scan(cfg))

        def mcu_checks():
            try:
                return remote("doctor")
            except (FileNotFoundError, URLError):
                from gnd.build.doctor import doctor
                from gnd.daemon.agent_tools import hardware_config

                return doctor(hardware_config(cfg), journal)

        if not args.recipe:
            return mcu_checks()

        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=1) as pool:
            checks = pool.submit(mcu_checks)
            from gnd.board.fact_gate import fact_gate

            gate = fact_gate(cfg, name)
            result = checks.result()
        return {**result, "recipe": name, "gate": gate, "ok": result["ok"] and gate["ok"]}
    if command == "scan":
        try:
            return remote("scan", probe=args.probe, check_ssh=args.check_ssh)
        except (FileNotFoundError, URLError):
            from gnd.discovery import scan

            return scan(cfg, probe=args.probe, check_ssh=args.check_ssh)
    if command == "facts":
        import yaml

        from gnd.board.fact_gate import fact_gate, set_fact

        if args.action == "set":
            path = set_fact(cfg, args.board_id, args.key, yaml.safe_load(args.value))
            return {"updated": str(path)}
        return fact_gate(cfg.for_board(args.board_id))
    if command == "daemon":
        action = "stop" if args.stop else (args.action or "start")
        if action == "stop":
            return remote("stop")
        if action == "status":
            try:
                return remote("status")
            except (FileNotFoundError, URLError, TimeoutError) as exc:
                state = cfg.state_dir / "daemon-status.json"
                if not state.is_file():
                    return {"status": "stopped", "config_path": str(cfg.config_path)}
                cached = json.loads(state.read_text(encoding="utf-8"))
                cached["cached"] = True
                if cached.get("status") != "stopped":
                    cached.update(status="unreachable", error=str(exc))
                return cached
        if action == "logs":
            logs = sorted(cfg.state_dir.glob("daemon-*.jsonl"), key=lambda path: path.stat().st_mtime)
            path = logs[-1] if logs else None
            return {"path": str(path) if path else None,
                    "text": "" if path is None else "\n".join(path.read_text(encoding="utf-8").splitlines()[-100:])}
        if action == "restart":
            try:
                remote("stop")
            except (FileNotFoundError, URLError, OSError):
                pass
            from gnd.daemon.ipc import _daemon_ready

            deadline = time.perf_counter() + 3
            while _daemon_ready(cfg) and time.perf_counter() < deadline:
                time.sleep(0.05)

        import asyncio

        from gnd.daemon.server import serve

        asyncio.run(serve(cfg, ready=emit))
        return {"stopped": True}
    if command == "watch":
        from gnd.daemon.events import CHANNELS
        from gnd.daemon.ipc import token_path
        from gnd.daemon.watch import format_event, iter_events

        channel = args.channel
        if channel != "all" and channel not in CHANNELS - {"system"}:
            raise ValueError("watch channel must be all, ssh, uart or agent")
        try:
            header = request(cfg, "status", board_id=args.board)["data"]
        except (OSError, RuntimeError):
            # Authentication retries and reconnects belong to the event stream.
            pass
        else:
            print(json.dumps(header, ensure_ascii=True), file=sys.stderr, flush=True)
        cursor = args.since
        auth_retries = 0
        while True:
            try:
                token = token_path(cfg).read_text(encoding="ascii").strip()
                for event in iter_events("127.0.0.1", cfg.runtime.event_port, token,
                                         since=cursor, channel=channel, board_id=args.board):
                    cursor = max(cursor, event["sequence"])
                    print(format_event(event), flush=True)
                time.sleep(0.1)
                auth_retries = 0
            except PermissionError as exc:
                if auth_retries == 0:
                    auth_retries += 1
                    time.sleep(0.1)
                    continue
                print(f"gnd watch authentication failed: {exc}", file=sys.stderr)
                return 1
            except (OSError, TimeoutError):
                time.sleep(0.1)
        return {"sequence": cursor}
    if command == "init":
        output = initialize_bench(args.profile, args.output, args.board_id, force=args.force)
        return {"output": str(output), "next": f"gnd --config {output / 'config.yaml'} daemon start"}
    if command == "build-and-flash":
        from gnd.build.builder import build

        elf = build(cfg, args.source, journal)
        return remote("flash", elf=str(elf))
    if command == "send-and-measure":
        return remote("measure", hz=args.hz)
    if command == "run-script":
        import yaml

        from gnd.uart.script import load_script

        if args.steps.stat().st_size > 65536:
            raise ValueError("UART script file exceeds 64 KiB")
        raw = yaml.safe_load(args.steps.read_text(encoding="utf-8-sig"))
        script = load_script({"steps": raw} if isinstance(raw, list) else raw)
        return remote("api/v1/uart/script", board_id=args.board, **script.model_dump())
    if command == "read-regs":
        return remote("registers")
    raise ValueError(command)


def main(argv=None):
    start = time.perf_counter()
    parser = argparse.ArgumentParser(prog="gnd")
    parser.add_argument("--config", type=Path, default=None)
    parser.add_argument("--journal", type=Path, help="Append CLI events to a named agent journal")
    subs = parser.add_subparsers(dest="command", required=True)
    subs.add_parser("doctor").add_argument("--recipe")
    discover = subs.add_parser("scan")
    discover.add_argument("--probe", action="store_true")
    discover.add_argument("--check-ssh", action="store_true")
    facts = subs.add_parser("facts").add_subparsers(dest="action", required=True)
    facts.add_parser("check").add_argument("board_id", nargs="?")
    set_parser = facts.add_parser("set")
    for arg in ("board_id", "key", "value"):
        set_parser.add_argument(arg)
    daemon = subs.add_parser("daemon")
    daemon.add_argument("action", choices=("start", "stop", "restart", "status", "logs"), nargs="?")
    daemon.add_argument("--stop", action="store_true")
    watch = subs.add_parser("watch")
    watch.add_argument("--board", required=True)
    watch.add_argument("--since", type=int, default=0)
    watch.add_argument("--channel", choices=("all", "ssh", "uart", "agent"), default="all")
    watch.add_argument("--config", dest="watch_config", type=Path, default=None)
    flash = subs.add_parser("flash-elf")
    flash.add_argument("elf", type=Path)
    flash.add_argument("--verify", action=argparse.BooleanOptionalAction, default=True)
    flash.add_argument("--sector-erase", action="store_true")
    reset = subs.add_parser("reset")
    reset.add_argument("--mode", choices=("auto", "sysresetreq", "nrst"), default="auto")
    peek = subs.add_parser("peek")
    peek.add_argument("addr", type=lambda s: int(s, 0))
    peek.add_argument("length", type=lambda s: int(s, 0))
    peek.add_argument("--format", choices=("hex", "u32", "raw"), default="hex")
    uart = subs.add_parser("uart")
    uart.add_argument("action", choices=("release", "acquire"))
    push = subs.add_parser("push")
    push.add_argument("local_path", type=Path)
    push.add_argument("remote_path")
    pull = subs.add_parser("pull")
    pull.add_argument("remote_path")
    pull.add_argument("local_path", type=Path)
    for transfer in (push, pull):
        transfer.add_argument("--timeout-s", type=float)
    for action in (flash, reset, peek, uart, push, pull):
        action.add_argument("--board")
        action.add_argument("--config", type=Path, default=argparse.SUPPRESS)
    init = subs.add_parser("init")
    init.add_argument("--force", action="store_true")
    init.add_argument("--profile", choices=sorted(PROFILES), required=True)
    init.add_argument("--output", type=Path, required=True)
    init.add_argument("--board-id", default="linux-board-01")
    firmware = subs.add_parser("build-and-flash")
    firmware.add_argument("source", type=Path)
    measure = subs.add_parser("send-and-measure")
    measure.add_argument("hz", type=int)
    subs.add_parser("read-regs")
    script = subs.add_parser("run-script")
    script.add_argument("steps", type=Path)
    script.add_argument("--board", help="logical board ID")
    args = parser.parse_args(argv)
    session_id = uuid4().hex
    try:
        if args.command == "init":
            emit(run(None, args, None))
            return 0
        cfg = load_config(getattr(args, "watch_config", None) or args.config)
        journal = Recorder(args.journal or cfg.root / ".gnd" / f"cli-{session_id}.jsonl", session_id)
        phase = {
            "doctor": "env_setup", "daemon": "env_setup",
            "build-and-flash": "build", "send-and-measure": "verify", "read-regs": "verify",
            "scan": "env_setup", "facts": "env_setup", "run-script": "agent_loop", "watch": "agent_loop",
            "push": "agent_loop", "pull": "agent_loop",
            "init": "env_setup", "flash-elf": "flash", "reset": "flash", "peek": "verify", "uart": "env_setup",
        }[args.command]
        if args.journal and args.command in {"build-and-flash", "send-and-measure", "read-regs"}:
            phase = "agent_loop"
        with journal.span(f"cli.{args.command}", phase) as operation:
            result = run(cfg, args, journal)
            operation.response_bytes = len(json.dumps(result, ensure_ascii=True).encode("utf-8"))
        if args.command == "peek" and args.format == "raw":
            sys.stdout.buffer.write(bytes.fromhex(result["hex"]))
            return 0
        result["operation"] = operation.operation.model_dump(mode="json")
        result["cli_elapsed_sec"] = time.perf_counter() - start
        emit(result)
        return int(result.get("ok") is False or result.get("status") == "unexpected_reward")
    except ConfigError as exc:
        try:
            payload = json.loads(str(exc))
        except json.JSONDecodeError:
            payload = {"error": str(exc), "expected_schema_snippet": exc.expected_schema_snippet}
        payload.update(ok=False, cli_elapsed_sec=time.perf_counter() - start)
        emit(payload)
        return 1
    except KeyboardInterrupt:
        if args.command == "watch":
            return 0
        emit({"ok": False, "error": "KeyboardInterrupt", "cli_elapsed_sec": time.perf_counter() - start})
        return 130
    except Exception as exc:
        emit({"ok": False, "error": f"{type(exc).__name__}: {exc}", "cli_elapsed_sec": time.perf_counter() - start})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
