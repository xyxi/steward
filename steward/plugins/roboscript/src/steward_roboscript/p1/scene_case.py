"""Run one built-in Steward scenario (including ``test-*`` robot tests) through the RoboScript plugin
and score it with Steward's official ``host.goal_progress()`` (matching ``steward batch`` semantics).

    python -m steward_roboscript.p1.scene_case --scenario test-size-select --out runs/size-select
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
from contextlib import ExitStack
from pathlib import Path

from .case import _ego_apart, _perception, _perception_hz, _start_ego_process
from .ego_proc import make_runtime_with_identity

PLUGIN_DIR = Path(__file__).resolve().parents[3]
DEFAULT_SKILLS = PLUGIN_DIR / "skillset"
# Clean non-crash actor exit codes: 0 = finish called, 2 = LLM call budget spent cleanly.
CLEAN_ACTOR_EXITS = (0, 2)


def _write_json_atomic(path: Path, value: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def _terminate_pg(proc: subprocess.Popen, grace_s: float = 15.0) -> None:
    """Terminate an entire process group cleanly, including descendants after leader exit."""
    pgid = proc.pid
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        if proc.poll() is None:
            proc.wait()
        return
    except OSError:
        if proc.poll() is None:
            proc.terminate()
    deadline = time.monotonic() + grace_s
    if proc.poll() is None:
        try:
            proc.wait(timeout=grace_s)
        except subprocess.TimeoutExpired:
            pass
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return
        except OSError:
            break
        time.sleep(0.1)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        if proc.poll() is None:
            proc.kill()
    if proc.poll() is None:
        proc.wait()


def classify_goal(goal: dict | None, *, timed_out: bool = False, cancelled: bool = False,
                  error: str | None = None, has_task: bool = True) -> tuple[str, bool]:
    """Map Steward's ``host.goal_progress()`` dict to ``steward.batch`` status and pass boolean."""
    if cancelled:
        return "cancelled", False
    if timed_out:
        return "timeout", False
    if error:
        return "error", False
    if not has_task:
        return "no-task", False
    if goal is None:
        return "unscored", False
    if goal.get("complete"):
        return "passed", True
    if goal.get("failed"):
        return "violated", False
    return "incomplete", False


def _scenario_body(host, robot_id: str, requested: str | None) -> str:
    if requested:
        return requested
    embodiments = getattr(host, "embodiments", None) or {}
    entry = embodiments.get(robot_id)
    if isinstance(entry, dict) and entry.get("id"):
        return str(entry["id"])
    return "steward-bot"


def _effective_phase_hint(scenario: str, requested: str | None) -> str | None:
    if requested:
        return requested
    from steward.authoring.robot_tests import ROBOT_TESTS

    test = ROBOT_TESTS.get(scenario)
    if test is not None and getattr(test, "phase", None):
        return str(test.phase)
    return None


def run_scene(scenario: str, seed: int, skills: list[Path], out: Path,
              speed: float = 1.0, timeout_s: float = 900.0, phase: str | None = None,
              body: str | None = None, video: bool = False, max_calls: int | None = None) -> dict:
    """Run one built-in Steward scenario with the RoboScript Hub + LLM actor and score via World."""
    from steward.authoring.service import BUILTIN_SCENARIOS
    from steward.ego.server import ego_api
    from steward.world.server import StewardHost

    from steward_roboscript.ego_routes.sensor import install

    if scenario not in BUILTIN_SCENARIOS:
        raise ValueError(f"unknown built-in scenario {scenario!r}")
    out = out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    skill_dirs = [Path(p).resolve() for p in (skills or [DEFAULT_SKILLS])]
    started = time.monotonic()
    verdict: dict = {
        "scenario": scenario,
        "seed": seed,
        "phase": phase,
        "body": body,
        "skills": [str(p) for p in skill_dirs],
        "speed": speed,
        "timeout_s": timeout_s,
        "status": "error",
        "passed": False,
        "goal": None,
        "simTimeS": 0.0,
        "wall_s": 0.0,
        "actor_exit": None,
        "error": None,
    }
    stopped = threading.Event()
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, lambda *_: stopped.set())

    try:
        root = out / "world"
        phase_hint = _effective_phase_hint(scenario, phase)
        misnames = None
        if phase_hint:
            from steward.phases import load_misnames, phase_modules

            if phase_modules(phase_hint).get("misnamed"):
                from steward.cli import MISNAMES_CONFIG

                misnames = load_misnames(MISNAMES_CONFIG)

        with ExitStack() as stack:
            host = StewardHost(root, scenario=scenario, seed=seed, speed=speed, run_dir=out / "run",
                               phase=phase, misnames=misnames, body=body).start()
            stack.callback(host.stop)
            effective_phase = host.phase
            robot_id = next(iter(host.robot_servers))
            effective_body = _scenario_body(host, robot_id, body)
            verdict["phase"] = effective_phase
            verdict["body"] = effective_body
            robot_url = host.robot_servers[robot_id].url
            hz = _perception_hz(effective_phase, None)
            if _ego_apart(effective_phase):
                verdict["perception_hz"] = hz
                ego_url = _start_ego_process(stack, host, robot_url, effective_body, effective_phase, out, hz)
            else:
                _m, segmenter = _perception(effective_phase, out)
                runtime, identity = make_runtime_with_identity(robot_url, effective_body, segmenter, hz)
                runtime.start()
                stack.callback(runtime.stop)
                api = ego_api(runtime, robot_identity=identity) if identity is not None else ego_api(runtime)
                install(api, runtime)
                api.start()
                stack.callback(api.stop)
                ego_url = api.url

            # Let initial physics & perception settle before dispatching the actor.
            settle_init = time.monotonic() + 30.0
            while host.sim.time < 1.0 and time.monotonic() < settle_init and not stopped.is_set():
                host.pump(0.05)

            task_text = (host.scenario.get("task") or "").strip()
            if not task_text:
                goal = host.goal_progress()
                status, passed = classify_goal(goal, cancelled=stopped.is_set(), has_task=False)
                verdict.update(status=status, passed=passed, goal=goal, simTimeS=round(host.sim.time, 3),
                               wall_s=round(time.monotonic() - started, 1))
                return verdict

            task_file = out / "task.txt"
            task_file.write_text(task_text + "\n", encoding="utf-8")
            actor_cmd = [sys.executable, "-m", "steward_roboscript.p1.llm_actor",
                         "--scenario-task-file", str(task_file),
                         "--record", str(out / "calls.json")]
            if max_calls is not None:
                actor_cmd += ["--max-calls", str(max_calls)]
            # Give Hub wall-clock +30s headroom so scene_case owns the exact timeout_s boundary.
            command = [sys.executable, "-m", "steward_roboscript", "actor",
                       "--output", str(out / "episode"),
                       "--ego-api", ego_url,
                       "--max-turns", "400",
                       "--wall-clock", str(timeout_s + 30.0)]
            for directory in skill_dirs:
                command += ["--skills", str(directory)]
            command += ["--body", effective_body, "--", *actor_cmd]

            recorder = camera = None
            if video:
                recorder = subprocess.Popen([
                    "ffmpeg", "-nostdin", "-loglevel", "error", "-f", "image2pipe", "-framerate", "4",
                    "-c:v", "mjpeg", "-i", "pipe:0", "-c:v", "libx264", "-threads", "2", "-pix_fmt", "yuv420p",
                    "-movflags", "+faststart", str(out / "case.mp4")], stdin=subprocess.PIPE)
                camera = host.sim.robot_camera_name(robot_id, "head_camera")

            log = stack.enter_context((out / "actor.log").open("w", encoding="utf-8"))
            child = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            timed_out = False
            next_frame = time.monotonic()
            deadline = time.monotonic() + timeout_s
            try:
                while child.poll() is None:
                    if stopped.is_set():
                        break
                    if time.monotonic() > deadline:
                        timed_out = True
                        verdict["error"] = f"case exceeded {timeout_s:.0f} s"
                        break
                    host.pump(0.05)
                    if recorder and time.monotonic() >= next_frame:
                        recorder.stdin.write(host.sim.render(camera, 480, 360, fmt="jpeg"))
                        next_frame = time.monotonic() + 0.25
            finally:
                _terminate_pg(child, grace_s=15.0)
                if recorder:
                    try:
                        if recorder.stdin:
                            recorder.stdin.close()
                        recorder.wait(timeout=30)
                    except subprocess.TimeoutExpired:
                        recorder.kill()
                        recorder.wait()

            verdict["actor_exit"] = child.returncode
            if not timed_out and not stopped.is_set():
                settle_s = float((host.scenario.get("goal") or {}).get("settleS", 0.0))
                settle_until = host.sim.time + settle_s
                settle_wall = time.monotonic() + max(10.0, settle_s * 10.0)
                while host.sim.time < settle_until and time.monotonic() < settle_wall and not stopped.is_set():
                    host.pump(0.05)
                if not stopped.is_set() and host.sim.time < settle_until:
                    timed_out = True
                    verdict["error"] = f"settling did not reach {settle_s:.2f} s sim time"

            goal = host.goal_progress()
            crash_error = None
            if not timed_out and not stopped.is_set() and child.returncode not in CLEAN_ACTOR_EXITS:
                crash_error = f"actor exited {child.returncode}"
            status, passed = classify_goal(goal, timed_out=timed_out, cancelled=stopped.is_set(),
                                           error=crash_error, has_task=True)
            verdict.update(status=status, passed=passed, goal=goal, simTimeS=round(host.sim.time, 3),
                           wall_s=round(time.monotonic() - started, 1),
                           error=verdict["error"] or crash_error)
    except Exception as exc:  # noqa: BLE001 - always persist verdict on runner crash
        verdict.update(status="error", passed=False, error=f"{type(exc).__name__}: {exc}",
                       wall_s=round(time.monotonic() - started, 1))
        raise
    finally:
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, prev_sigterm)
        _write_json_atomic(out / "verdict.json", verdict)
    return verdict


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m steward_roboscript.p1.scene_case")
    parser.add_argument("--scenario", required=True, help="built-in Steward scenario ID (e.g. test-size-select)")
    parser.add_argument("--seed", type=int, default=17, help="World seed (default: 17, matching steward batch)")
    parser.add_argument("--skills", type=Path, action="append", default=[],
                        help="skill directory (repeatable; default: plugins/roboscript/skillset)")
    parser.add_argument("--out", type=Path, required=True, help="private output directory (must not exist)")
    parser.add_argument("--speed", type=float, default=1.0)
    parser.add_argument("--timeout", type=float, default=900.0)
    parser.add_argument("--phase", help="optional perception phase override (default: scenario's own)")
    parser.add_argument("--body", help="optional robot embodiment override (default: scenario's own)")
    parser.add_argument("--max-calls", type=int, help="optional LLM call budget override")
    parser.add_argument("--video", action="store_true")
    args = parser.parse_args(argv)
    verdict = run_scene(args.scenario, args.seed, args.skills, args.out,
                        speed=args.speed, timeout_s=args.timeout, phase=args.phase,
                        body=args.body, video=args.video, max_calls=args.max_calls)
    print(json.dumps({k: verdict[k] for k in ("scenario", "seed", "phase", "status", "passed",
                                              "simTimeS", "wall_s", "error")}, ensure_ascii=False))
    return 0 if verdict["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
