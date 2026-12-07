import hashlib
import json
import time
import zipfile
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from gnd.board.facts import load_board
from gnd.build.builder import build
from gnd.build.cache import source_files
from gnd.daemon.server import request
from gnd.harbor.task import BASELINE_REWARD, apply_solution_patch, copy_verifier_sources, load_task
from gnd.harbor.timing import PHASES, Operation, Recorder, Trajectory, make_trajectory
from gnd.hygiene import redact
from gnd.verify.evidence import write_json
from gnd.verify.primitives import calculate_frequency
from gnd.verify.dma_task import DMA_TASK_ID

class TrialManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    task_id: str
    run_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    mode: Literal["nop", "oracle", "agent"]
    reward: Literal[0, 1]
    session_id: str
    physical: Literal[True]


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def summarize(rows, *, duration, gap_seconds):
    # Give a nested operation ownership of its interval. UTC is shared across
    # processes. Preserve monotonic durations for spans below UTC resolution.
    totals = {f"{phase}_sec": 0.0 for phase in PHASES}
    bounds = sorted({stamp for row in rows for stamp in (row.started_at, row.finished_at)})
    priority = {"flash": 6, "build": 5, "task_authoring": 4, "export": 3,
                "env_setup": 2, "verify": 1, "agent_loop": 0}
    for start, finish in zip(bounds, bounds[1:]):
        active = [row for row in rows if row.started_at <= start and finish <= row.finished_at]
        if active:
            owner = max(active, key=lambda row: priority[row.phase])
            totals[f"{owner.phase}_sec"] += (finish - start).total_seconds()
    for row in rows:
        if row.started_at == row.finished_at and not any(
            other.started_at <= row.started_at < other.finished_at for other in rows
        ):
            totals[f"{row.phase}_sec"] += row.elapsed_sec
    return {**totals, "duration_sec": duration,
            "point_gap_seconds": gap_seconds, "point_gap_total_sec": sum(gap_seconds)}


def run_baseline(cfg, task_id: str, mode: str, agent_source: Path | None = None,
                 agent_journal: Path | None = None):
    task = load_task(cfg, task_id)
    _, profile = load_board(cfg)
    run_id = uuid4().hex
    trial = cfg.root / "runs" / task_id / mode / run_id
    recorder = Recorder(trial / "operations.jsonl", run_id)
    start = time.perf_counter()
    remote_steps = []

    def op(route, **kwargs):
        result = request(cfg, route, **kwargs)
        remote_steps.append(Operation.model_validate(result["operation"]))
        return result["data"]

    if mode == "agent" and (agent_source is None or agent_journal is None):
        raise ValueError("agent mode requires --agent-source and --agent-journal from the live agent run")
    if mode != "agent" and (agent_source is not None or agent_journal is not None):
        raise ValueError("agent source and journal are only valid in agent mode")
    with recorder.span("begin_baseline", "env_setup"):
        session = op("status")
    agent_steps = []
    if agent_journal is not None:
        agent_steps = Recorder(agent_journal, run_id).read()
        if not any(row.phase == "agent_loop" for row in agent_steps):
            raise ValueError("agent journal lacks timed agent loop evidence")
    source = trial / "source"
    with recorder.span("prepare_verifier_source", "task_authoring"):
        copy_verifier_sources(cfg, (agent_source or task / "environment/repo").resolve(strict=True), source)
        if mode == "oracle":
            apply_solution_patch(source, task / "solution/fix.patch", recorder)
    if task_id == DMA_TASK_ID:
        result = op("verify_gate", board_id=cfg.board,
                    spec={"kind": "dma-cache-copy", "source_dir": str(source)})
        reward = int(result["passed"])
        report = summarize([*recorder.read(), *remote_steps, *agent_steps],
                           duration=time.perf_counter() - start, gap_seconds=[])
        write_json(trial / "result.json", {
            "task_id": task_id, "run_id": run_id, "mode": mode, "reward": reward,
            "timing": report, "evidence_path": result["evidence_path"],
        })
        document = make_trajectory([*recorder.read(), *remote_steps, *agent_steps],
                                   run_id, task_id, f"gnd-{mode}", report)
        write_json(trial / "agent/trajectory.json", document.model_dump(mode="json"))
        return {"status": "verified" if reward == BASELINE_REWARD[mode] else "unexpected_reward",
                "reward": reward, "trial_dir": str(trial), **result}
    with recorder.span("verifier.clean_build", "build"):
        elf = build(cfg, source, recorder, clean_dir=trial / "clean-build")
        elf_sha = hashlib.sha256(elf.read_bytes()).hexdigest()
    verification = op("verify", elf=str(elf))
    flashed = verification["flash"]
    preconditions = verification["registers"]
    samples = verification["samples"]
    remote_steps.extend(Operation.model_validate(row) for row in verification["operations"])
    if not all(sample["session_id"] == session["session_id"] for sample in [flashed, *samples]):
        raise RuntimeError("daemon session changed during the trial")
    for sample in samples:
        sample["passed"] = (
            sample["mode"] == "swd_idr"
            and sample["sample_rate_hz"] >= profile.min_sample_rate_hz
            and sample["error_pct"] is not None
            and sample["error_pct"] <= profile.error_limit_pct
        )
    if not all(sample["rising_ts"] for sample in samples):
        raise RuntimeError("physical evidence missing rising edges")
    gaps = [b["rising_ts"][0] - a["rising_ts"][-1] for a, b in zip(samples, samples[1:])]
    reward = int(all(s["passed"] for s in samples))
    manifest = TrialManifest(task_id=task_id, mode=mode, run_id=run_id, reward=reward,
                             session_id=session["session_id"], physical=True)
    evidence = {
        "samples": samples, "flash": flashed, "preconditions": preconditions,
        "elf_sha256": elf_sha, "trial": manifest.model_dump(), "clean_build": True,
    }
    with recorder.span("write_verifier_evidence", "verify"):
        write_json(trial / "verifier/hw_evidence.json", redact(evidence, (cfg.probe.uid,)))
        (trial / "verifier/reward.txt").write_text(f"{reward}\n", encoding="ascii")
    rows = [*recorder.read(), *remote_steps, *agent_steps]
    end_to_end = time.perf_counter() - start
    if agent_steps:
        earliest = min(row.started_at for row in agent_steps)
        latest = max(row.finished_at for row in rows)
        end_to_end = max(end_to_end, (latest - earliest).total_seconds())
    report = summarize(rows, duration=end_to_end, gap_seconds=gaps)
    report["baseline_wall_sec"] = time.perf_counter() - start
    document = make_trajectory(rows, run_id, task_id, f"gnd-{mode}", report)
    write_json(trial / "agent/trajectory.json", document.model_dump(mode="json"))
    write_json(trial / "result.json", {**manifest.model_dump(), "timing": report})
    return {"trial_dir": str(trial), **evidence, "timing": report,
            "status": "verified" if reward == BASELINE_REWARD[mode] else "unexpected_reward"}


def export_harbor(cfg, task_id: str, trial_ids: dict[str, str], recorder: Recorder):
    task = load_task(cfg, task_id)
    if set(trial_ids) != set(BASELINE_REWARD):
        raise ValueError("expected nop, oracle and agent trial IDs")
    root = cfg.root / "exports" / "harbor"
    root.mkdir(parents=True, exist_ok=True)
    package = root / f"{task_id}.zip"
    if package.exists():
        raise FileExistsError(package)
    temp_zip = root / f".{task_id}-{uuid4().hex}.tmp"
    trajectories = {}
    files = {}
    try:
        with recorder.span("harbor.validate_inputs", "export"):
            for mode, run_id in trial_ids.items():
                if len(run_id) != 32 or any(c not in "0123456789abcdef" for c in run_id):
                    raise ValueError(f"invalid run id: {run_id}")
                trial = cfg.root / "runs" / task_id / mode / run_id
                result = read_json(trial / "result.json")
                trial_manifest = TrialManifest.model_validate({k: v for k, v in result.items() if k != "timing"})
                if (trial_manifest.task_id, trial_manifest.mode, trial_manifest.run_id, trial_manifest.reward) != (
                    task_id, mode, run_id, BASELINE_REWARD[mode]
                ):
                    raise ValueError("trial path, metadata or expected reward mismatch")
                evidence = read_json(trial / "verifier/hw_evidence.json")
                if evidence["trial"] != trial_manifest.model_dump() or evidence["clean_build"] is not True:
                    raise ValueError("evidence does not match the independent trial")
                _, profile = load_board(cfg)
                if [s["target_hz"] for s in evidence["samples"]] != list(profile.frequencies):
                    raise ValueError("incorrect physical frequency suite")
                if any(s["mode"] != "swd_idr" or s["session_id"] != trial_manifest.session_id
                       for s in evidence["samples"]):
                    raise ValueError("invalid SWD evidence or session ID")
                passes = []
                for sample in evidence["samples"]:
                    hz = sample["target_hz"]
                    measured = calculate_frequency(sample["rising_ts"])
                    error = abs(measured - hz) / hz * 100
                    if abs(error - sample["error_pct"]) > 1e-9:
                        raise ValueError("reported frequency error disagrees with raw timestamps")
                    passes.append(error <= profile.error_limit_pct and
                                  sample["sample_rate_hz"] >= profile.min_sample_rate_hz)
                if int(all(passes)) != trial_manifest.reward:
                    raise ValueError("reward disagrees with SWD timestamps")
                if int((trial / "verifier/reward.txt").read_text(encoding="ascii")) != trial_manifest.reward:
                    raise ValueError("reward.txt does not match the trial manifest")
                for name in ("verifier/reward.txt", "verifier/hw_evidence.json"):
                    files[f"runs/{run_id}/{name}"] = trial / name
                source = trial / "source"
                for file in source_files(source):
                    files[f"runs/{run_id}/source/{file.relative_to(source).as_posix()}"] = file
                traj = Trajectory.model_validate_json((trial / "agent/trajectory.json").read_bytes())
                if traj.session_id != run_id or traj.extra["task_id"] != task_id:
                    raise ValueError("trajectory references wrong task or run")
                trajectories[mode] = traj
            for file in sorted(task.rglob("*")):
                if file.is_file() and not file.is_symlink():
                    files[f"tasks/{task_id}/{file.relative_to(task).as_posix()}"] = file
        with recorder.span("harbor.write_zip", "export"):
            with zipfile.ZipFile(temp_zip, "x", zipfile.ZIP_DEFLATED) as archive:
                for name, source in files.items():
                    if name.endswith("/verifier/hw_evidence.json"):
                        archive.writestr(name, json.dumps(redact(read_json(source), (cfg.probe.uid,)),
                                                          indent=2, ensure_ascii=False))
                    else:
                        content = source.read_bytes()
                        if cfg.probe.uid.encode().lower() in content.lower():
                            raise ValueError(f"raw probe identifier found in export member {name}")
                        archive.write(source, name)
        export_rows = recorder.read()
        with zipfile.ZipFile(temp_zip, "a", zipfile.ZIP_DEFLATED) as archive:
            for mode, traj in trajectories.items():
                rows = [step.extra for step in traj.steps] + export_rows
                old_report = traj.final_metrics.extra
                export_sec = sum(row.elapsed_sec for row in export_rows if row.phase == "export")
                report = {
                    **old_report,
                    **summarize(rows, duration=old_report["duration_sec"] + export_sec,
                                gap_seconds=old_report["point_gap_seconds"]),
                }
                updated = make_trajectory(rows, traj.session_id, task_id, traj.agent.name, report)
                archive.writestr(f"runs/{trial_ids[mode]}/agent/trajectory.json",
                                 updated.model_dump_json(indent=2))
                result_file = cfg.root / "runs" / task_id / mode / trial_ids[mode] / "result.json"
                current_result = read_json(result_file)
                current_result["timing"] = report
                archive.writestr(f"runs/{trial_ids[mode]}/result.json", json.dumps(current_result, indent=2))
        with zipfile.ZipFile(temp_zip) as archive:
            if archive.testzip() is not None:
                raise ValueError("zip integrity check failed")
            for run_id in trial_ids.values():
                Trajectory.model_validate_json(archive.read(f"runs/{run_id}/agent/trajectory.json"))
        temp_zip.rename(package)
    finally:
        temp_zip.unlink(missing_ok=True)
    return {"package": str(package), "schema": "ATIF-v1.8", "valid": True,
            "sha256": hashlib.sha256(package.read_bytes()).hexdigest()}
