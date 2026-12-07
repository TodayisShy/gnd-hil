"""Run a live Codex A/B pair or aggregate Harbor results and ATIF trajectories."""

import argparse
import difflib
import hashlib
import json
import os
import shlex
import signal
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean
from threading import Event, Thread


GROUPS = ("baseline_raw_cli", "gnd_mcp")
DMA_TASK = "stm32h743-dma-dcache-dtcm-001"
ORIGIN_RECEIPT = "ab-origin.json"
HIL_MCP_TOOLS = {"inspect_bench", "build_and_deploy", "interact_and_watch",
                 "diagnose_target", "verify_gate"}


def json_text(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _provider_configured(config_path: Path | None, environment: dict[str, str]) -> tuple[bool, str]:
    """Detect custom Codex provider configuration without reading secret values."""
    candidates = [config_path] if config_path else [Path.home() / ".codex" / "config.toml"]
    for candidate in candidates:
        if candidate and candidate.is_file():
            text = candidate.read_text(encoding="utf-8", errors="replace")
            if ("model_provider" in text and "[model_providers." in text) or "base_url" in text:
                return True, str(candidate)
    env_keys = {name.upper() for name in environment}
    if any(name.endswith("_API_KEY") or name in {"API_KEY", "BASE_URL", "OPENAI_BASE_URL"}
           for name in env_keys):
        return True, "environment"
    return False, ""


def auth_preflight(codex: str, *, config_path: Path | None = None) -> dict:
    """Check CLI availability and provider setup without requiring Codex login state."""
    executable = shutil.which(codex) or (codex if Path(codex).is_file() else None)
    if executable is None:
        raise RuntimeError(f"Codex CLI executable not found: {codex}")
    environment = os.environ.copy()
    if config_path is None:
        configured_home = environment.get("CODEX_HOME")
        config_path = ((Path(configured_home) if configured_home else Path.home() / ".codex") / "config.toml")
    configured, source = _provider_configured(config_path, environment)
    if not configured:
        raise RuntimeError(
            "No custom Codex provider configuration found. Configure ~/.codex/config.toml "
            "or an API_KEY/BASE_URL environment variable before running the A/B test."
        )
    login = subprocess.run([executable, "login", "status"], capture_output=True,
                           timeout=15, check=False, env=environment)
    output = (login.stdout + login.stderr).decode("utf-8", "replace").strip()
    if login.returncode == 0:
        login_status = "logged_in"
    elif "not logged in" in output.casefold():
        print("Codex login status is 'Not logged in'; continuing with configured custom provider.",
              file=sys.stderr, flush=True)
        login_status = "not_logged_in"
    else:
        print(f"Codex login status unavailable; continuing with configured custom provider: {output}",
              file=sys.stderr, flush=True)
        login_status = "unavailable"
    return {"executable": executable, "provider_configured": True,
            "provider_source": source, "login_status": login_status}


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def codex_command(codex, model, effort, workspace, mcp_python=None, config=None, *, dev_build, private_paths):
    filesystem = {":root": "read", workspace.as_posix(): "write", dev_build.as_posix(): "write"}
    filesystem.update({path.as_posix(): "deny" for path in private_paths})
    filesystem_toml = ", ".join(f"{json_text(path)}={json_text(mode)}" for path, mode in filesystem.items())
    command = [
        codex, "exec", "--ephemeral", "--json", "--skip-git-repo-check",
        "--color", "never", "--cd", str(workspace), "--model", model,
        "-c", 'default_permissions="hil-ab"', "-c", f"permissions.hil-ab.filesystem={{{filesystem_toml}}}",
        "-c", "permissions.hil-ab.network.enabled=true",
        "-c", 'approval_policy="never"', "-c", "project_doc_max_bytes=8192",
        "-c", 'shell_environment_policy.exclude=["*TOKEN","*API_KEY","*SECRET","*PASSWORD"]',
        "-c", f"model_reasoning_effort={json_text(effort)}",
    ]
    if os.name == "nt":
        command.extend(["-c", 'windows.sandbox="elevated"'])
    if mcp_python is not None:
        arguments = ["-m", "gnd.mcp"]
        if config is not None:
            script = (
                "from pathlib import Path; import sys; from gnd.config import load_config; "
                "from gnd.mcp import create_server; create_server(load_config(Path(sys.argv[1]))).run()"
            )
            arguments = ["-c", script, str(config.resolve())]
        command.extend([
            "-c", f"mcp_servers.gnd.command={json_text(str(mcp_python))}",
            "-c", f"mcp_servers.gnd.args={json_text(arguments)}",
            "-c", "mcp_servers.gnd.enabled=true",
            "-c", "mcp_servers.gnd.required=true",
            "-c", f"mcp_servers.gnd.enabled_tools={json_text(sorted(HIL_MCP_TOOLS))}",
            "-c", 'mcp_servers.gnd.default_tools_approval_mode="approve"',
        ])
    else:
        command.extend(["-c", 'mcp_servers.gnd={command="python",args=["-c","pass"],enabled=false}'])
    return [*command, "-"]


def mount_context(root: Path, workspace: Path, group: str) -> str:
    if group == "baseline_raw_cli":
        return ""
    docs = []
    for name in ("AGENTS.md", "CLAUDE.md"):
        source = root / name
        if source.is_file():
            shutil.copyfile(source, workspace / name)
            docs.append(source.read_text(encoding="utf-8").strip())
    skills = root / "skills"
    if skills.is_dir():
        shutil.copytree(skills, workspace / "skills")
        shutil.copytree(skills, workspace / ".agents/skills")
        shutil.copytree(skills, workspace / ".claude/skills")
    return "\n\n".join(docs)


def prepare_isolated(config_path: Path, destination: Path, task_dir: Path | None = None) -> Path:
    config_path = config_path.resolve(strict=True)
    root = config_path.parent
    destination = destination.resolve()
    if destination.is_relative_to(root):
        raise ValueError("the isolated bench root must be outside the original repository")
    task = (task_dir or root / "tasks" / DMA_TASK).resolve(strict=True)
    destination.mkdir(parents=True)
    for name in ("boards", "templates"):
        shutil.copytree(root / name, destination / name)
    shutil.copyfile(config_path, destination / "config.yaml")
    isolated_task = destination / "tasks" / task.name
    isolated_task.mkdir(parents=True)
    shutil.copyfile(task / "instruction.md", isolated_task / "instruction.md")
    from gnd.harbor.task import copy_sources

    copy_sources(task / "environment/repo", isolated_task / "environment/repo")
    (destination / "runs").mkdir()
    (destination / ".gnd").mkdir()
    write_json(destination / ORIGIN_RECEIPT, {"root": str(root), "task": str(task)})
    return destination / "config.yaml"


def original_private_paths(root: Path) -> list[Path]:
    receipt = root / ORIGIN_RECEIPT
    if not receipt.exists():
        return []
    original = json.loads(receipt.read_text(encoding="utf-8"))
    origin = Path(original["root"]).resolve(strict=True)
    return [origin / name for name in (".git", "tasks", "challenges", "exports", "runs", ".gnd")] + [
        Path(original["task"]).resolve(strict=True), receipt,
    ]


def check_windows_profile(command, workspace: Path) -> None:
    if os.name != "nt":
        return
    args = [command[0], "sandbox", "--permission-profile", "hil-ab", "--cd", str(workspace)]
    for index, item in enumerate(command):
        if item == "-c" and not command[index + 1].startswith("mcp_servers."):
            args.extend(("-c", command[index + 1]))
    args.extend(("--", sys.executable, "-c", "import os; print(os.getcwd())"))
    check = subprocess.run(args, capture_output=True, timeout=30)
    if check.returncode:
        detail = check.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"A/B Windows sandbox preflight failed. {detail}")


def submission_patch(original, edited):
    from gnd.build.cache import source_files
    from gnd.harbor.task import VERIFIER_EDITABLE_FILES

    before = {path.relative_to(original): path for path in source_files(original)}
    after = {path.relative_to(edited): path for path in source_files(edited)}
    diff = []
    for relative in sorted(before.keys() | after.keys()):
        old_file, new_file = before.get(relative), after.get(relative)
        if old_file and new_file and old_file.read_bytes() == new_file.read_bytes():
            continue
        name = relative.as_posix()
        if old_file is None or new_file is None or relative not in VERIFIER_EDITABLE_FILES:
            raise ValueError(f"submission may only edit firmware files accepted by the verifier: {name}")
        old_text = old_file.read_text(encoding="utf-8")
        new_text = new_file.read_text(encoding="utf-8")
        if old_text != new_text:
            diff.extend(difflib.unified_diff(old_text.splitlines(keepends=True),
                        new_text.splitlines(keepends=True), fromfile=f"a/{name}", tofile=f"b/{name}"))
    return "".join(diff)


def tool_observation(item):
    kind = item["type"]
    if kind == "command_execution":
        return ("shell.command_execution", {"command": item["command"]}, item.get("aggregated_output"))
    if kind == "mcp_tool_call":
        name = f"{item['server']}.{item['tool']}"
        if item["server"] == "gnd":
            name = f"daemon.{item['tool']}"
        result = item.get("result")
        if isinstance(result, dict):
            result = result.get("content") if "content" in result else result
        return (name, item.get("arguments") or {}, result if result is not None else item.get("error"))
    if kind in {"file_change", "web_search", "dynamic_tool_call", "collab_tool_call"}:
        arguments = {key: value for key, value in item.items() if key not in {
            "type", "id", "status", "result", "error",
        }}
        return (f"codex.{kind}", arguments, item.get("result", item.get("error")))
    return None


def span_union(intervals):
    total = 0.0
    right = float("-inf")
    for start, end in sorted(intervals):
        total += max(0, end - max(start, right))
        right = max(right, end)
    return total


def convert_trace(records, task_id, model, group):
    steps, started, intervals, metrics = [], {}, [], {}
    session = turn_start = turn_end = None
    duration = {"turn_observed_sec": None, "tool_observed_sec": None, "turn_outside_tools_sec": None}
    for record in records:
        event, elapsed = record["event"], record["elapsed_sec"]
        kind = event["type"]
        if kind == "thread.started":
            session = event["thread_id"]
        elif kind == "turn.started":
            turn_start = elapsed
        elif kind == "turn.completed":
            turn_end = elapsed
            usage = event.get("usage") or {}
            for raw, atif in (("input_tokens", "total_prompt_tokens"),
                              ("cached_input_tokens", "total_cached_tokens"),
                              ("output_tokens", "total_completion_tokens")):
                if raw in usage:
                    metrics[atif] = usage[raw]
        elif kind == "item.started":
            started[event["item"]["id"]] = record
        elif kind == "item.completed":
            item = event["item"]
            origin = started.pop(item["id"], None)
            step = {"source": "agent", "timestamp": record["timestamp"]}
            tool = tool_observation(item)
            if tool:
                name, arguments, output = tool
                step["message"] = name
                step["tool_calls"] = [{"tool_call_id": item["id"], "function_name": name, "arguments": arguments}]
                step["extra"] = {"codex_status": item.get("status"), "observed_end_sec": elapsed}
                if origin is not None:
                    start = origin["elapsed_sec"]
                    intervals.append((start, elapsed))
                    step["extra"].update(observed_start_sec=start, observed_elapsed_sec=elapsed - start)
                if output is not None:
                    response = output if isinstance(output, str) else json_text(output)
                    step["extra"]["response_bytes"] = len(response.encode("utf-8"))
                    step["observation"] = {"results": [{"source_call_id": item["id"], "content": response}]}
            elif item["type"] == "agent_message":
                step["message"] = item["text"]
            else:
                continue
            steps.append({"step_id": len(steps) + 1, **step})

    if turn_start is not None and turn_end is not None:
        duration["turn_observed_sec"] = turn_end - turn_start
        tools = [(max(start, turn_start), min(end, turn_end)) for start, end in intervals]
        tool_time = span_union((start, end) for start, end in tools if start <= end)
        duration["tool_observed_sec"] = tool_time
        duration["turn_outside_tools_sec"] = max(0, turn_end - turn_start - tool_time)
    return ({
        "schema_version": "ATIF-v1.8",
        "session_id": session,
        "agent": {"name": "codex", "version": "unknown", "model_name": model},
        "steps": steps,
        "final_metrics": {"total_steps": len(steps), **metrics},
        "extra": {"task_id": task_id, "group": group, "source": "codex-exec-jsonl"},
    }, duration)


def capture_events(stream, destination, started, records, errors):
    try:
        with destination.open("w", encoding="utf-8") as log:
            for line in stream:
                received = time.perf_counter() - started
                stamp = datetime.now(timezone.utc).isoformat()
                try:
                    event = json.loads(line)
                except ValueError:
                    event = None
                if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                    event = {"type": "stdout.unparsed", "text": line.rstrip("\n")}
                record = {"timestamp": stamp, "elapsed_sec": received, "event": event}
                records.append(record)
                log.write(json_text(record) + "\n")
                log.flush()
    except Exception as exc:
        errors.append(exc)


def stop_agent(process):
    if os.name == "nt":
        result = subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                                capture_output=True, timeout=10, check=False)
        if result.returncode and process.poll() is None:
            process.kill()
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait(timeout=10)


def follow_output(path: Path, finished: Event):
    with path.open("rb") as reader:
        while True:
            offset = reader.tell()
            line = reader.readline()
            if line.endswith(b"\n"):
                yield line.decode("utf-8", "replace")
            elif finished.wait(0.01):
                reader.seek(offset)
                yield from (row.decode("utf-8", "replace") for row in reader)
                return
            else:
                reader.seek(offset)


def run_codex(command, workspace, agent_dir, prompt, timeout):
    records, errors = [], []
    process_options = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
                       else {"start_new_session": True})
    prompt_path = agent_dir / "prompt.md"
    prompt_path.write_text(prompt, encoding="utf-8")
    started = time.perf_counter()
    stdout_path = agent_dir / "stdout.jsonl"
    finished = Event()
    with (prompt_path.open("rb") as stdin, stdout_path.open("wb") as stdout,
          (agent_dir / "stderr.log").open("wb") as stderr):
        with subprocess.Popen(
            command, cwd=workspace, stdin=stdin, stdout=stdout, stderr=stderr,
            env=os.environ.copy(), **process_options,
        ) as process:
            reader = Thread(target=capture_events, daemon=True, args=(
                follow_output(stdout_path, finished), agent_dir / "events.jsonl", started, records, errors,
            ))
            reader.start()
            timed_out = False
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                stop_agent(process)
            except BaseException:
                stop_agent(process)
                raise
            finally:
                finished.set()
                reader.join(timeout=10)
                if reader.is_alive():
                    raise RuntimeError("Codex event reader did not drain its output file")
    if errors:
        raise RuntimeError("unable to capture Codex events") from errors[0]
    return 124 if timed_out else process.returncode, records, time.perf_counter() - started


def read_verify_spec(path):
    if path is None:
        return {"kind": "dma-cache-copy"}
    spec = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(spec, dict) or "source_dir" in spec:
        raise ValueError("verification spec must be an object and leave source_dir to the runner")
    return spec


def default_guide(group, cfg, config_path):
    if os.name == "nt":
        quote = lambda value: "'" + str(value).replace("'", "''") + "'"
        python = "& " + quote(cfg.runtime.python_executable)
    else:
        quote = shlex.quote
        python = quote(str(cfg.runtime.python_executable))
    prefix = f"{python} -m gnd.cli --config {quote(str(config_path))}"
    if group == "baseline_raw_cli":
        prefix += " --journal raw-cli.jsonl"
        return (
            f"Use the raw lab shell workflow. Run `{prefix} build-and-flash .` and "
            f"`{prefix} read-regs`. "
            "Build-and-flash returns the UART boot line. For extra UART data the daemon offers a "
            f"read-only mirror on 127.0.0.1:{cfg.runtime.mirror_port}. Use a read timeout of at most two seconds. "
            "Use only shell tools for bench access and keep the existing daemon in charge of SWD and UART."
        )
    return (
        f"Use GND MCP with logical board ID `{cfg.board}`. Start with `inspect_bench` (details=false) "
        "and follow its gate, recipe and safety redlines. If facts are missing, report the "
        "developer questions. Call `build_and_deploy` with your absolute source directory, "
        "then use the returned boot state and `diagnose_target` as needed. For a silent MCU "
        "use `diagnose_target` in `fault_context` mode. Use `dma_cache` and `map_summary` "
        "when relevant. After your minimal edit, call `build_and_deploy` again and "
        "call `verify_gate` with spec kind `dma-cache-copy` and your source directory. "
        f"For fixed UART sequences use {prefix} --journal mcp-cli.jsonl run-script steps.yaml. "
        "Use the daemon as the sole owner of SWD and UART."
    )


def save_verifier_evidence(cfg, destination, response):
    evidence = response.get("data", {})
    if type(evidence.get("passed")) is not bool:
        raise RuntimeError("verifier returned no boolean outcome")
    path = Path(evidence["evidence_path"]).resolve(strict=True)
    if not path.is_relative_to(cfg.root / "runs/verify-gate"):
        raise RuntimeError("verifier evidence path is outside of the expected run directory")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != evidence["evidence_sha256"]:
        raise RuntimeError("verifier evidence digest mismatch")
    if json.loads(data).get("passed") is not evidence["passed"]:
        raise RuntimeError("verifier outcome disagrees with its evidence")
    destination.write_bytes(data)
    return evidence["passed"]


def score_candidate(cfg, trial, original, candidate, verify):
    try:
        patch = submission_patch(original, candidate)
    except (OSError, ValueError) as exc:
        return {"status": "invalid_submission", "error": str(exc), "reward": None, "physical": False}

    (trial / "agent/submission.patch").write_text(patch, encoding="utf-8", newline="\n")
    score = {"source_patch_sha256": hashlib.sha256(patch.encode("utf-8")).hexdigest()}
    verifier_dir = trial / "verifier"
    verifier_dir.mkdir()
    try:
        verification = verify(candidate)
    except RuntimeError as exc:
        return {**score, "status": "verification_error", "error": str(exc), "reward": None, "physical": False}

    write_json(verifier_dir / "receipt.json", verification)
    reward = int(save_verifier_evidence(cfg, verifier_dir / "hw_evidence.json", verification))
    (verifier_dir / "reward.txt").write_text(f"{reward}\n", encoding="ascii")
    return {**score, "status": "verified", "reward": reward, "physical": True}


def run_live(args):
    from gnd.config import ROOT, load_config
    from gnd.daemon.ipc import request
    from gnd.harbor.task import copy_sources, validate_task_id

    codex = str(args.codex)
    configured_home = os.environ.get("CODEX_HOME")
    provider_config = ((Path(configured_home) if configured_home else Path.home() / ".codex") / "config.toml")
    auth = auth_preflight(codex, config_path=provider_config)
    version = subprocess.run([auth["executable"], "--version"], capture_output=True,
                             timeout=15, check=True, env=os.environ.copy())
    codex_version = version.stdout.decode("utf-8", "replace").strip()
    config_path = (args.config or ROOT / "config.yaml").resolve()
    cfg = load_config(config_path)
    task_dir = (args.task_dir or cfg.root / "tasks" / DMA_TASK).resolve(strict=True)
    run_dir = args.run_dir.resolve()
    if not run_dir.is_relative_to(cfg.root / "runs"):
        raise ValueError("run directory must be under the configured repository's runs directory")
    task_id = validate_task_id(task_dir.name)
    source = task_dir / "environment/repo"
    task = (task_dir / "instruction.md").read_text(encoding="utf-8").strip()
    verify_spec = read_verify_spec(args.verify_spec)
    guides = dict(zip(GROUPS, (args.raw_guide, args.mcp_guide), strict=True))
    origin_private = original_private_paths(cfg.root)
    run_dir.mkdir(parents=True)
    dev_build = cfg.root / ".gnd/dev-build"
    dev_build.mkdir(parents=True, exist_ok=True)
    (cfg.root / "runs/verify-gate").mkdir(exist_ok=True)

    def verify(candidate):
        return request(cfg, "verify_gate", board_id=cfg.board, compact=False,
                       spec={**verify_spec, "source_dir": str(candidate)})

    seen_sessions = set()
    for group in GROUPS:
        arm_start = time.perf_counter()
        trial = run_dir / group
        workspace = trial / "workspace"
        agent_dir = trial / "agent"
        agent_dir.mkdir(parents=True)
        copy_sources(source, workspace)
        context = mount_context(ROOT, workspace, group)
        seed_path = trial / "starting-state.json"
        seed_receipt = trial / "starting-state-receipt.json"
        seed_path.touch()
        seed_receipt.touch()

        guide = guides[group]
        guide_text = guide.read_text(encoding="utf-8").strip() if guide else default_guide(group, cfg, config_path)
        prompt = (
            f"{task}\n\n{guide_text}\n\n{context}\n\n"
            f"Your firmware workspace is {workspace}. "
            "Set the shell working directory to that exact path or use absolute file paths. "
            "Work only in the supplied firmware workspace and the lab interfaces above. "
            "Begin with Core/Src/main.c. Read only files needed for the DMA and cache fault. "
            "Budget 12 tool calls. Group related reads in one call and keep each shell timeout under 30 seconds. "
            "If one hardware call fails, report the exact failure and continue from the available source. "
            "Submit your best local patch promptly so the independent verifier can test it. "
            "Keep SWD pins PA13 and PA14 and PWR_CR3 protected. Preserve the UART protocol. "
            "Submit only a minimal change to existing C/H source files. "
            "An independent physical verifier will assess your submitted source after your turn.\n"
        )
        private_paths = [
            task_dir, cfg.root / "tasks", cfg.root / "challenges", cfg.root / "exports", cfg.root / ".git",
            cfg.root / "runs/verify-gate", agent_dir, seed_path,
            seed_receipt, args.verify_spec, *guides.values(),
            *(path for path in (cfg.root / "runs").iterdir() if not run_dir.is_relative_to(path)),
            *(path for path in run_dir.parent.iterdir() if path != run_dir and run_dir.parent != cfg.root / "runs"),
            *(path for path in (cfg.root / ".gnd").glob("v21-dma-*")),
            *(run_dir / name for name in GROUPS if name != group),
            *origin_private,
            *getattr(args, "private_path", ()),
        ]
        private_paths = [path.resolve() for path in private_paths if path and path.exists()]
        command = codex_command(auth["executable"], args.model, args.reasoning_effort, workspace,
                                cfg.runtime.python_executable if group == "gnd_mcp" else None,
                                config_path, dev_build=dev_build,
                                private_paths=private_paths)
        check_windows_profile(command, workspace)
        seed = verify(workspace)
        write_json(seed_receipt, seed)
        if save_verifier_evidence(cfg, seed_path, seed):
            raise RuntimeError(f"{group} seed unexpectedly passed independent physical verification")
        setup_sec = time.perf_counter() - arm_start
        print(f"Running {group} on {cfg.board}.", flush=True)
        exit_code, records, wall = run_codex(command, workspace, agent_dir, prompt, args.timeout)
        trace, timing = convert_trace(records, task_id, args.model, group)
        trace["agent"]["version"] = codex_version
        write_json(agent_dir / "trajectory.json", trace)
        finished = not exit_code and timing["turn_observed_sec"] is not None and trace["session_id"]
        if trace["session_id"] and trace["session_id"] in seen_sessions:
            raise RuntimeError("Codex reused the same session for both arms")
        if trace["session_id"]:
            seen_sessions.add(trace["session_id"])

        verification_start = time.perf_counter()
        if finished:
            score = score_candidate(cfg, trial, source, workspace, verify)
        else:
            score = {"status": "agent_timeout" if exit_code == 124 else "agent_error",
                     "exit_code": exit_code, "reward": None, "physical": False}
        verification_sec = (time.perf_counter() - verification_start
                            if finished and score["status"] != "invalid_submission" else None)
        write_json(trial / "result.json", {
            "task_id": task_id, "group": group, "model": args.model,
            "reasoning_effort": args.reasoning_effort, "session_id": trace["session_id"], **score,
            "timing": {**timing, "setup_sec": setup_sec, "agent_wall_sec": wall,
                       "verification_sec": verification_sec, "duration_sec": time.perf_counter() - arm_start},
        })

    result = report(*(evaluate(run_dir / group) for group in GROUPS), live=True)
    report_path = run_dir / "report.md"
    report_path.write_text(result, encoding="utf-8")
    print(report_path)


def evaluate(root: Path) -> dict:
    results = []
    for path in sorted(root.rglob("result.json")):
        trajectory = path.parent / "agent" / "trajectory.json"
        if not trajectory.is_file():
            continue
        result = json.loads(path.read_text(encoding="utf-8"))
        trace = json.loads(trajectory.read_text(encoding="utf-8"))
        if trace.get("schema_version") != "ATIF-v1.8":
            raise ValueError(f"expected ATIF-v1.8 in {trajectory}")
        is_live = trace.get("extra", {}).get("source") == "codex-exec-jsonl"
        unscored = is_live and result.get("status") in {
            "invalid_submission", "verification_error", "agent_timeout", "agent_error",
        }
        if not isinstance(result.get("reward"), (int, float)) and not unscored:
            raise ValueError(f"numeric reward missing in {path}")
        timing = result["timing"]
        candidates = [step for step in trace["steps"] if step.get("tool_calls")]
        mcp_calls = [step for step in candidates if any(
            call["function_name"].removeprefix("daemon.") in HIL_MCP_TOOLS
            for call in step["tool_calls"]
        )]
        cli_calls = [step for step in candidates if any(
            call["function_name"].startswith("cli.") for call in step["tool_calls"]
        )]
        calls = candidates if is_live else (mcp_calls or cli_calls or candidates)
        context_sizes = []
        for step in calls:
            metadata = step.get("extra") or {}
            if metadata.get("response_bytes") is not None:
                context_sizes.append(metadata["response_bytes"])
            elif step.get("observation") is not None:
                context_sizes.append(sum(len(
                    item["content"].encode("utf-8") if isinstance(item.get("content"), str)
                    else json.dumps(item.get("content"), ensure_ascii=False).encode("utf-8")
                ) for item in step["observation"]["results"] if "content" in item))
        metrics = {
            "reward": result["reward"],
            "duration_sec": timing["duration_sec"],
            **{k: v for k, v in timing.items() if k.endswith("_sec") and k != "duration_sec"},
        }
        if is_live:
            final = trace["final_metrics"]
            metrics.update(
                tool_calls=sum(len(step["tool_calls"]) for step in calls),
                gnd_mcp_calls=sum(len(step["tool_calls"]) for step in mcp_calls),
                responses_with_content=len(context_sizes),
                captured_context_bytes=sum(context_sizes) if context_sizes else None,
                input_tokens=final.get("total_prompt_tokens"),
                cached_input_tokens=final.get("total_cached_tokens"),
                output_tokens=final.get("total_completion_tokens"),
            )
        else:
            metrics.update(tool_rounds=len(calls),
                           context_bytes=sum(context_sizes) if len(context_sizes) == len(calls) else None)
        results.append(metrics)
    if not results:
        raise ValueError(f"no Harbor result and trajectory pairs found in {root}")
    return {
        "runs": len(results),
        "pass_rate": (mean(row["reward"] == 1 for row in results)
                      if all(row["reward"] is not None for row in results) else None),
        **{key: mean(values) if all(value is not None for value in values) else None
           for key in sorted(set().union(*results))
           if (values := [row.get(key) for row in results])},
    }


def report(baseline: dict, mcp: dict, *, live=False) -> str:
    lines = ["# GND HIL A/B evaluation", "",
             "| Metric | baseline_raw_cli | gnd_mcp |", "|---|---:|---:|"]
    for label in dict.fromkeys((*baseline, *mcp)):
        columns = []
        for group in (baseline, mcp):
            value = group.get(label)
            columns.append("Unavailable" if value is None else f"{value:.3f}")
        lines.append(f"| {label} | {' | '.join(columns)} |")
    lines.extend(["", "Values are per-run means except run count and pass rate."])
    if live:
        lines.extend([
            "",
            "Both arms use the same requested model and reasoning effort, run sequentially from fresh "
            "firmware source copies, and use the same independent physical verifier.",
            "",
            "The runner timestamps Codex JSONL arrival on the host. Tool time is the union of matched "
            "tool intervals. Time outside those intervals includes inference, service latency and "
            "client overhead. Provider-side inference duration and model request counts are unavailable. "
            "Captured bytes count visible tool response payloads. The response count shows capture coverage.",
        ])
    else:
        lines.append("Context bytes use recorded responses or observation payloads.")
    return "\n".join(lines) + "\n"


def live_main(argv):
    parser = argparse.ArgumentParser(description="Run two clean Codex sessions on one physical bench.")
    parser.add_argument("--model", required=True, help="Use the same explicit Codex model for both arms")
    parser.add_argument("--reasoning-effort", choices=("low", "medium", "high", "xhigh"), default="high")
    parser.add_argument("--run-dir", required=True, type=Path, help="New directory below repository runs")
    parser.add_argument("--task-dir", type=Path, help=f"Task folder (default: tasks/{DMA_TASK})")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--raw-guide", type=Path)
    parser.add_argument("--mcp-guide", type=Path)
    parser.add_argument("--verify-spec", type=Path, help="Optional private verifier parameters in JSON")
    parser.add_argument("--private-path", type=Path, action="append", default=[],
                        help="Also shield an existing legacy checkout or evidence directory")
    parser.add_argument("--codex", default="codex")
    parser.add_argument("--timeout", type=float, default=900, help="Wall timeout per Codex turn")
    args = parser.parse_args(argv)
    if not 0 < args.timeout <= 3600:
        parser.error("--timeout must be greater than zero and at most 3600 seconds")
    try:
        run_live(args)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"A/B run stopped. {exc}\n")


def main():
    if sys.argv[1:2] == ["prepare-isolated"]:
        from gnd.config import ROOT

        parser = argparse.ArgumentParser(description="Stage lab config and defective firmware outside the Git checkout.")
        parser.add_argument("destination", type=Path)
        parser.add_argument("--config", type=Path, default=ROOT / "config.yaml")
        parser.add_argument("--task-dir", type=Path)
        options = parser.parse_args(sys.argv[2:])
        print(prepare_isolated(options.config, options.destination, options.task_dir))
        return 0
    if sys.argv[1:2] == ["live"]:
        return live_main(sys.argv[2:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-raw-cli", required=True, type=Path)
    parser.add_argument("--gnd-mcp", required=True, type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    markdown = report(evaluate(args.baseline_raw_cli), evaluate(args.gnd_mcp))
    if args.output:
        args.output.write_text(markdown, encoding="utf-8")
    else:
        print(markdown, end="")


if __name__ == "__main__":
    main()
