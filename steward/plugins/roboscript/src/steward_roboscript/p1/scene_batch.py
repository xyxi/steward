"""Run a batch of built-in Steward scenarios (by split or explicit list) through ``scene_case``.

    python -m steward_roboscript.p1.scene_batch --splits train --only-test-prefix --workers 4 --out runs/train-base
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from .scene_case import DEFAULT_SKILLS, _terminate_pg, _write_json_atomic

THREAD_CAP_ENV = {
    "OMP_NUM_THREADS": "4",
    "OPENBLAS_NUM_THREADS": "4",
    "MKL_NUM_THREADS": "4",
    "NUMEXPR_NUM_THREADS": "4",
    "PYTHONIOENCODING": "utf-8",
}


def select_scenarios(*, splits: list[str] | None = None, scenarios: list[str] | None = None,
                     manifest: Path | None = None, only_test_prefix: bool = False) -> list[tuple[str, str]]:
    """Return ordered ``(split_name, scenario_id)`` pairs from the split manifest or explicit IDs."""
    from steward.authoring.service import BUILTIN_SCENARIOS
    from steward.batch import MANIFEST, load_splits

    loaded = load_splits(manifest or MANIFEST, require_complete=manifest is None)
    scene_to_split = {scene: split for split, members in loaded.items() for scene in members}
    chosen: list[tuple[str, str]] = []
    seen: set[str] = set()
    if scenarios:
        for scene in scenarios:
            if scene not in BUILTIN_SCENARIOS:
                raise ValueError(f"unknown built-in scenario {scene!r}")
            if scene not in seen:
                seen.add(scene)
                chosen.append((scene_to_split.get(scene, "custom"), scene))
        return chosen
    for split in dict.fromkeys(splits or ["train"]):
        if split not in loaded:
            raise ValueError(f"unknown split {split!r}")
        for scene in loaded[split]:
            if only_test_prefix and not scene.startswith("test-"):
                continue
            if scene not in seen:
                seen.add(scene)
                chosen.append((split, scene))
    return chosen


@dataclass
class _Job:
    split: str
    scenario: str
    directory: Path
    process: subprocess.Popen
    deadline: float
    stop_reason: str | None = None
    kill_at: float | None = None


def _signal_pg(proc: subprocess.Popen, sig: int) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        pass
    except OSError:
        proc.send_signal(sig)


def run_batch(jobs_spec: list[tuple[str, str]], out: Path, *, seed: int = 17, workers: int = 2,
              skills: list[Path] | None = None, speed: float = 1.0, timeout_s: float = 900.0,
              phase: str | None = None, body: str | None = None, max_calls: int | None = None) -> dict:
    out = out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    skill_dirs = [Path(p).resolve() for p in (skills or [DEFAULT_SKILLS])]
    env = {**os.environ, **THREAD_CAP_ENV}
    pending = deque(jobs_spec)
    active: list[_Job] = []
    results: dict[str, dict] = {}
    stopped = threading.Event()
    prev_handlers = {sig: signal.signal(sig, lambda *_: stopped.set()) for sig in (signal.SIGINT, signal.SIGTERM)}

    def build_cmd(scene: str, scene_dir: Path) -> list[str]:
        cmd = [sys.executable, "-m", "steward_roboscript.p1.scene_case",
               "--scenario", scene, "--seed", str(seed), "--out", str(scene_dir),
               "--speed", str(speed), "--timeout", str(timeout_s)]
        for sdir in skill_dirs:
            cmd += ["--skills", str(sdir)]
        if phase:
            cmd += ["--phase", phase]
        if body:
            cmd += ["--body", body]
        if max_calls is not None:
            cmd += ["--max-calls", str(max_calls)]
        return cmd

    def collect(job: _Job, forced_status: str | None = None) -> dict:
        verdict_path = job.directory / "verdict.json"
        data = None
        if verdict_path.is_file():
            try:
                data = json.loads(verdict_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                data = {"scenario": job.scenario, "seed": seed, "status": forced_status or "error",
                        "passed": False, "error": f"unreadable verdict.json ({exc})"}
        if data is None:
            data = {"scenario": job.scenario, "seed": seed, "status": forced_status or "error",
                    "passed": False, "error": f"missing verdict.json (exit {job.process.returncode})"}
        if forced_status and data.get("status") != "passed":
            data["status"] = forced_status
            data["passed"] = False
        data["split"] = job.split
        data["directory"] = str(job.directory)
        print(json.dumps({"split": job.split, "scenario": job.scenario, "status": data["status"],
                          "passed": data.get("passed", False), "wall_s": data.get("wall_s")}, ensure_ascii=False),
              flush=True)
        return data

    try:
        while pending or active:
            while pending and len(active) < workers and not stopped.is_set():
                split, scene = pending.popleft()
                scene_dir = out / scene
                log_path = out / f"{scene}.launcher.log"
                with log_path.open("wb") as log:
                    proc = subprocess.Popen(build_cmd(scene, scene_dir), stdin=subprocess.DEVNULL,
                                            stdout=log, stderr=subprocess.STDOUT, env=env,
                                            start_new_session=True)
                active.append(_Job(split, scene, scene_dir, proc, time.monotonic() + timeout_s + 120.0))
            if stopped.is_set():
                while pending:
                    split, scene = pending.popleft()
                    results[scene] = {"split": split, "scenario": scene, "status": "not-run", "passed": False}
            now = time.monotonic()
            for job in active[:]:
                if job.process.poll() is not None:
                    results[job.scenario] = collect(job, forced_status=job.stop_reason)
                    active.remove(job)
                elif job.stop_reason is None and (stopped.is_set() or now >= job.deadline):
                    job.stop_reason = "cancelled" if stopped.is_set() else "timeout"
                    job.kill_at = now + 20.0
                    _signal_pg(job.process, signal.SIGTERM)
                elif job.kill_at is not None and now >= job.kill_at:
                    _signal_pg(job.process, signal.SIGKILL)
                    job.process.wait()
                    results[job.scenario] = collect(job, forced_status=job.stop_reason)
                    active.remove(job)
            if active:
                time.sleep(0.2)
    finally:
        for job in active:
            _terminate_pg(job.process, grace_s=5.0)
        for sig, handler in prev_handlers.items():
            signal.signal(sig, handler)

    ordered = [results[scene] for _split, scene in jobs_spec]
    passed = sum(1 for r in ordered if r.get("passed"))
    summary = {
        "seed": seed,
        "workers": workers,
        "skills": [str(p) for p in skill_dirs],
        "timeout_s": timeout_s,
        "total": len(ordered),
        "passed": passed,
        "results": ordered,
    }
    _write_json_atomic(out / "summary.json", summary)
    return summary


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m steward_roboscript.p1.scene_batch")
    parser.add_argument("--splits", nargs="+", choices=("train", "validation", "test"), default=["train"])
    parser.add_argument("--scenarios", nargs="+", help="explicit built-in scenario IDs (overrides --splits)")
    parser.add_argument("--manifest", type=Path, help="optional split manifest JSON")
    parser.add_argument("--only-test-prefix", action="store_true",
                        help="filter selected splits to test-* scenarios")
    parser.add_argument("--seed", type=int, default=17)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--skills", type=Path, action="append", default=[])
    parser.add_argument("--out", type=Path, help="output directory (required unless --dry-run)")
    parser.add_argument("--speed", type=float, default=1.0)
    parser.add_argument("--timeout", type=float, default=900.0)
    parser.add_argument("--phase", help="optional perception phase override")
    parser.add_argument("--body", help="optional body override")
    parser.add_argument("--max-calls", type=int)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.workers < 1:
        parser.error("--workers must be >= 1")
    jobs = select_scenarios(splits=args.splits, scenarios=args.scenarios,
                            manifest=args.manifest, only_test_prefix=args.only_test_prefix)
    if args.dry_run:
        print(json.dumps({"seed": args.seed, "workers": args.workers,
                          "skills": [str(p) for p in (args.skills or [DEFAULT_SKILLS])],
                          "scenes": [{"split": s, "scenario": n} for s, n in jobs]}, indent=2))
        return 0
    if args.out is None:
        parser.error("--out is required unless --dry-run")
    summary = run_batch(jobs, args.out, seed=args.seed, workers=args.workers, skills=args.skills,
                        speed=args.speed, timeout_s=args.timeout, phase=args.phase,
                        body=args.body, max_calls=args.max_calls)
    print(json.dumps({"summary": str(args.out.resolve() / "summary.json"),
                      "passed": summary["passed"], "total": summary["total"]}))
    return 0 if summary["passed"] == summary["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
