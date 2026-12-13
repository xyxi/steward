"""Run one P1 case: a task variant in Steward's MuJoCo world, driven by a plan of tool calls.

    python -m steward_roboscript.p1.case --task chores --variant 0 --plan plan.json \\
        --skills skills/ --out runs/case-1

The World, the Ego runtime and the plugin's Ego routes run in this process. The episode Hub, the
written skills and the plan client run in a child process (``python -m steward_roboscript actor``)
that is given only the Ego URL. After each plan stage the client waits while this process judges
the stage on the World State (``tasks``). Writes ``verdict.json`` (pass, per-stage detail,
invariant violations, timing) and keeps the episode's events, the plan client's call record and
the host's logs in ``--out``.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path

from .tasks import TASKS, Judge, Task


def run_case(task_id: str, variant: int, seed: int, plan: Path | None, skills: list[Path], out: Path,
             speed: float | None = None, timeout_s: float | None = None, video: bool = False,
             actor: str = "plan", phase: str | None = None) -> dict:
    from steward.assets.generators import steward_bot
    from steward.authoring.service import AuthoringService
    from steward.ego.runtime import EgoRuntime, RobotLink
    from steward.ego.server import ego_api
    from steward.world.server import StewardHost

    from steward_roboscript.ego_routes.sensor import install

    task = TASKS[task_id]
    out = out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    stages_dir = out / "stages"
    stages_dir.mkdir()
    speed = speed or task.speed
    phase = phase or task.phase
    timeout_s = timeout_s or _base_timeout_s(phase, task) * _timeout_factor(phase, task)
    for key, value in task.env.items():
        os.environ.setdefault(key, value)
    if _timeout_factor(phase, task) > 1.0:
        # One recipe call (a whole task stage) gets the same factor: at 10 frames a second a four-screw
        # recipe outlasted the 10500 s a call may take at phase0 (stopped with 3 of 4 screws in).
        os.environ.setdefault("P1_SKILL_WALL_S", str(10500.0 * _timeout_factor(phase, task)))
    if _timeout_factor(phase, task) >= SAM_TIMEOUT_FACTOR:
        os.environ.setdefault("P1_EGO_HTTP_TIMEOUT_S", "300")  # the actor's Hub waits for a slow Ego API
        # A look-around takes 5-12 min of wall time with robot-side SAM: wait for it to end.
        os.environ.setdefault("P1_EGO_EXPLORE_WAIT_S", "1800")
        # Opt-in Steward flags (on the `steward` branch of this repository), inherited by ego_proc:
        # fastest/hedged sam3 URL, fewer keyframes outside look-arounds, two requests per image, a
        # robot clock wait that outlasts one keyframe of a shared SAM service, and a dual-arm body's
        # grippers read under the segmenter (without it the cobot's Ego state froze).
        for key, value in (("STEWARD_SAM_URL_PROBE", "1"), ("STEWARD_SAM_KEYFRAME_THROTTLE", "1.0,20"),
                           ("STEWARD_SAM_CONCURRENCY", "2"), ("STEWARD_CLOCK_WAIT_S", "240"),
                           ("STEWARD_DUAL_GRIPPER_FIX", "1")):
            os.environ.setdefault(key, value)
    verdict = {"task": task_id, "variant": variant, "seed": seed, "phase": phase, "actor": actor,
               "plan": str(plan),
               "skills": [str(s) for s in skills], "speed": speed, "timeout_s": timeout_s, "stages": [],
               "violations": [],
               "passed": False, "error": None}
    started = time.monotonic()
    misnames, segmenter = _perception(phase, out)
    root = out / "world"
    task.build(AuthoringService(root), variant)
    with ExitStack() as stack:
        host = StewardHost(root, scenario=task.scenario, seed=seed, speed=speed, run_dir=out / "run",
                           phase=phase, misnames=misnames).start()
        stack.callback(host.stop)
        if _ego_apart(phase):
            verdict["perception_hz"] = hz = _perception_hz(phase, task)
            ego_url = _start_ego_process(stack, host, host.robot_servers[task.robot].url, task.body, phase, out, hz)
        else:
            link = RobotLink(host.robot_servers[task.robot].url)
            if task.body == "steward-bot":
                runtime = EgoRuntime(link, steward_bot().to_dict(), segmenter=segmenter)
            else:  # another registered body, wired as `steward ego --body <id>` wires it
                from steward.ego.bodies import body_arm, robot_model, runtime_config

                model = robot_model(task.body)
                runtime = EgoRuntime(link, model, runtime_config(task.body), segmenter=segmenter,
                                     arm=body_arm(task.body, model))
            runtime.start()
            stack.callback(runtime.stop)
            api = ego_api(runtime)
            install(api, runtime)
            api.start()
            stack.callback(api.stop)
            ego_url = api.url
        # Let the World settle before recording the "before" state: right after start the
        # supported-by relations are not there yet (drawer contents read empty), which made a
        # correct chores swap fail when the recording happened too early.
        settle = time.monotonic() + 60
        while host.sim.world_state().get("stamp", 0.0) < 2.0 and time.monotonic() < settle:
            host.pump(0.05)
        judge = Judge(host, task.prepare(host))
        verdict["before"] = judge.before
        command = [sys.executable, "-m", "steward_roboscript", "actor", "--output", str(out / "episode"),
                   "--ego-api", ego_url, "--max-turns", "400", "--wall-clock", str(timeout_s)]
        for directory in skills:
            command += ["--skills", str(directory)]
        command += ["--body", task.body]
        if actor == "llm":
            command += ["--", sys.executable, "-m", "steward_roboscript.p1.llm_actor", "--task", task_id,
                        "--stages", str(stages_dir), "--record", str(out / "calls.json")]
        else:
            command += ["--", sys.executable, "-m", "steward_roboscript.p1.plan_client", str(plan),
                        "--stages", str(stages_dir), "--record", str(out / "calls.json")]
        recorder = camera = None
        if video:
            recorder = stack.enter_context(subprocess.Popen([
                "ffmpeg", "-nostdin", "-loglevel", "error", "-f", "image2pipe", "-framerate", "4",
                "-c:v", "mjpeg", "-i", "pipe:0", "-c:v", "libx264", "-threads", "2", "-pix_fmt", "yuv420p",
                "-movflags", "+faststart", str(out / "case.mp4")], stdin=subprocess.PIPE))
            camera = host.sim.robot_camera_name(task.robot, "head_camera")
        log = (out / "actor.log").open("w")
        child = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
        judged = 0
        next_check = next_frame = next_probe = time.monotonic()
        deadline = time.monotonic() + timeout_s + 120
        try:
            while child.poll() is None:
                if time.monotonic() > deadline:
                    verdict["error"] = f"case exceeded {timeout_s:.0f} s"
                    break
                host.pump(0.05)
                now = time.monotonic()
                if recorder and now >= next_frame:
                    recorder.stdin.write(host.sim.render(camera, 480, 360, fmt="jpeg"))
                    next_frame = now + 0.25
                if task.probe and now >= next_probe:
                    task.probe(judge)
                    next_probe = now + 0.25
                if task.invariant and now >= next_check:
                    message = task.invariant(judge)
                    if message:
                        entry = f"t={host.sim.world_state().get('stamp', 0):.1f}: {message}"
                        if not verdict["violations"] or verdict["violations"][-1].split(": ", 1)[1] != message:
                            verdict["violations"].append(entry)
                            judge.before.setdefault("violations", []).append(entry)
                    next_check = now + 1.0
                request = stages_dir / f"stage-{judged}.req"
                if request.exists():
                    asked = json.loads(request.read_text())
                    name, check = task.stages[judged] if judged < len(task.stages) else (asked["name"], None)
                    if check is None or asked["name"] != name:
                        result = {"name": asked["name"], "ok": False,
                                  "detail": f"plan stage {asked['name']!r} does not match task stage {name!r}"}
                    else:
                        try:
                            ok, detail = check(judge)
                        except Exception as exc:  # noqa: BLE001 - a check that cannot read the World fails the stage
                            ok, detail = False, f"check failed: {type(exc).__name__}: {exc}"
                        result = {"name": name, "ok": bool(ok), "detail": detail,
                                  "plan_ok": asked.get("plan_ok"), "plan_error": asked.get("plan_error"),
                                  "wall_s": round(time.monotonic() - started, 1)}
                    verdict["stages"].append(result)
                    (stages_dir / f"stage-{judged}.ack").write_text(json.dumps(result, ensure_ascii=False))
                    judged += 1
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    child.kill()
            log.close()
            if recorder:
                recorder.stdin.close()
                recorder.wait(timeout=30)
        verdict["actor_exit"] = child.returncode
    names = [s["name"] for s in verdict["stages"]]
    verdict["passed"] = (names == [n for n, _ in task.stages] and all(s["ok"] for s in verdict["stages"])
                         and not verdict["violations"] and verdict["error"] is None)
    verdict["stages_passed"] = sum(1 for s in verdict["stages"] if s["ok"])
    verdict["wall_s"] = round(time.monotonic() - started, 1)
    (out / "verdict.json").write_text(json.dumps(verdict, indent=2, ensure_ascii=False))
    return verdict


def _ego_apart(phase: str) -> bool:
    """Whether the Ego Runtime runs in its own process (``ego_proc``): at the RGB-D levels, unless
    ``P1_EGO_INPROC=1``; or always with ``P1_EGO_PROCESS=1``."""
    from steward.phases import phase_modules

    if os.environ.get("P1_EGO_PROCESS") == "1":
        return True
    return phase_modules(phase)["perception"] == "rgbd" and os.environ.get("P1_EGO_INPROC") != "1"


# Frames fused per world second at the RGB-D levels. Steward fuses 10 a second, and the World waits
# for every one (perception holds its clock): a head-camera frame costs about a second of wall time
# to render and fuse, so a case ran at a tenth of real time and chores could not finish. 2.5 a
# second keeps four frames per metre of travel at the robot's speed. Precision tasks (screws, holes,
# mating) keep Steward's 10 (``Task.perception_hz``). P1_PERCEPTION_HZ overrides both.
RGBD_PERCEPTION_HZ = 2.5
# At 10 frames a second the World runs at about 0.08 of real time at the RGB-D levels: such a task
# gets this many times its own timeout there.
RGBD_FINE_TIMEOUT_FACTOR = 4.0


def _perception_hz(phase: str, task: Task | None = None) -> float | None:
    from steward.phases import phase_modules

    value = os.environ.get("P1_PERCEPTION_HZ")
    if value:
        return float(value)
    if phase_modules(phase)["perception"] != "rgbd":
        return None
    return (task.perception_hz if task is not None and task.perception_hz else None) or RGBD_PERCEPTION_HZ


# With robot-side SAM segmentation (phase1-sam) every keyframe waits for the remote service: the
# World ran at about 0.02 of real time in the first smoke test, so such a level gets this factor.
SAM_TIMEOUT_FACTOR = 10.0


def _timeout_factor(phase: str, task: Task) -> float:
    from steward.phases import phase_modules

    hz = _perception_hz(phase, task)
    fine = RGBD_FINE_TIMEOUT_FACTOR if hz is not None and hz >= 10.0 else 1.0
    modules = phase_modules(phase)
    sam = SAM_TIMEOUT_FACTOR if modules["perception"] == "rgbd" and not modules.get("masks", True) else 1.0
    return max(fine, sam)


def _base_timeout_s(phase: str, task: Task) -> float:
    """The task's own timeout at this level: ``Task.rgbd_timeout_s`` at the RGB-D levels when set,
    else ``Task.timeout_s`` (always at phase0 and phase0-misnamed)."""
    from steward.phases import phase_modules

    if task.rgbd_timeout_s and phase_modules(phase)["perception"] == "rgbd":
        return task.rgbd_timeout_s
    return task.timeout_s


def _start_ego_process(stack: ExitStack, host, robot_url: str, body: str, phase: str, out: Path,
                       perception_hz: float | None = None) -> str:
    """Start ``ego_proc`` for the robot at ``robot_url`` and return its Ego API URL. The World is
    pumped while it starts: the runtime's first sensor frames need the main thread to render."""
    import threading

    log = (out / "ego.log").open("w")
    stack.callback(log.close)
    proc = subprocess.Popen([sys.executable, "-m", "steward_roboscript.p1.ego_proc", "--robot-url", robot_url,
                             "--phase", phase, "--out", str(out), "--body", body]
                            + ([] if perception_hz is None else ["--perception-hz", str(perception_hz)]),
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, text=True)

    def stop() -> None:
        try:
            proc.stdin.close()
            proc.wait(timeout=30)
        except Exception:  # noqa: BLE001 - a runtime that does not stop is killed
            proc.kill()
    stack.callback(stop)
    line: list[str] = []
    reader = threading.Thread(target=lambda: line.append(proc.stdout.readline()), daemon=True)
    reader.start()
    deadline = time.monotonic() + 300
    while reader.is_alive() and time.monotonic() < deadline and proc.poll() is None:
        host.pump(0.05)
    if not line or not line[0].strip():
        raise RuntimeError(f"ego_proc did not start (exit {proc.poll()}); see {out / 'ego.log'}")
    return json.loads(line[0])["egoApi"]


def _perception(phase: str, out: Path):
    """What a perception level needs besides the level itself, as ``steward up`` wires it: the
    misnames table (``phase0-misnamed``) and the robot-side SAM segmenter (``phase1-sam``, RGB-D
    without the World's instance masks). Both come from Steward's ``config/``."""
    from steward.phases import load_misnames, phase_modules

    modules = phase_modules(phase)
    misnames = segmenter = None
    if modules.get("misnamed"):
        from steward.cli import MISNAMES_CONFIG

        misnames = load_misnames(MISNAMES_CONFIG)
    if modules["perception"] == "rgbd" and not modules.get("masks", True):
        from steward.cli import SEGMENTATION_CONFIG
        from steward.ego.segmenter import Segmenter

        segmenter = Segmenter.from_files(SEGMENTATION_CONFIG, cache_dir=out / "segmentation")
    return misnames, segmenter


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m steward_roboscript.p1.case")
    parser.add_argument("--task", required=True, choices=sorted(TASKS))
    parser.add_argument("--variant", type=int, default=0)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--plan", type=Path, help="the plan the plan client replays (--actor plan)")
    parser.add_argument("--actor", choices=("plan", "llm"), default="plan",
                        help="plan: replay --plan; llm: an LLM actor (llm_actor) given only the task")
    parser.add_argument("--skills", type=Path, action="append", default=[])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--speed", type=float)
    parser.add_argument("--timeout", type=float)
    parser.add_argument("--video", action="store_true")
    parser.add_argument("--phase", help="perception level (steward.phases) instead of the task's own, "
                                        "e.g. phase0-misnamed, phase1, phase1-sam")
    args = parser.parse_args(argv)
    if args.actor == "plan" and args.plan is None:
        parser.error("--actor plan needs --plan")
    verdict = run_case(args.task, args.variant, args.seed, args.plan, args.skills, args.out,
                       args.speed, args.timeout, args.video, args.actor, args.phase)
    print(json.dumps({k: verdict[k] for k in ("task", "variant", "phase", "actor", "passed", "stages", "violations", "error",
                                              "wall_s")}, ensure_ascii=False))
    return 0 if verdict["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
