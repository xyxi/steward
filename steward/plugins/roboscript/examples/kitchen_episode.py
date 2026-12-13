"""Run a restricted MCP actor in Steward's MuJoCo kitchen and score its rotation in World."""
import argparse
import json
import math
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path

from steward.assets.generators import steward_bot
from steward.authoring.service import AuthoringService, build_default_kitchen
from steward.ego.runtime import EgoRuntime, RobotLink
from steward_roboscript.ego_routes.sensor import install
from steward.ego.server import ego_api
from steward.math3d import yaw_from_quat
from steward.world.server import StewardHost


def heading(host):
    state = host.sim.world_state()
    robot = next(entity for entity in state["entities"] if entity["id"] == "w:robot-1")
    return yaw_from_quat(robot["pose"]["value"]["q"])


def run(directory, dsh=False, video=False):
    directory = directory.resolve()
    directory.mkdir(parents=True, exist_ok=False)
    root = directory / "world"
    build_default_kitchen(AuthoringService(root))
    with ExitStack() as stack:
        host = StewardHost(root, scenario="phase0-kitchen", seed=11, speed=2, run_dir=directory / "run").start()
        stack.callback(host.stop)
        runtime = EgoRuntime(RobotLink(host.robot_servers["w:robot-1"].url), steward_bot().to_dict())
        runtime.start()
        stack.callback(runtime.stop)
        api = ego_api(runtime)
        install(api, runtime)
        api.start()
        stack.callback(api.stop)
        initial = heading(host)
        actor_report = directory / "episode/actor.json"
        if dsh:
            harness = Path(__file__).with_name("roboscript-kitchen.mjs")
            actor = ["node", str(harness), str(actor_report)]
        else:
            actor = [sys.executable, str(Path(__file__).with_name("offline_actor.py")), "steward", str(actor_report)]
        command = [sys.executable, "-m", "steward_roboscript", "actor", "--output",
                   str(directory / "episode"), "--ego-api", api.url, "--", *actor]
        recorder = None
        if video:
            recorder = stack.enter_context(subprocess.Popen([
                "ffmpeg", "-nostdin", "-loglevel", "error", "-f", "image2pipe", "-framerate", "8",
                "-c:v", "mjpeg", "-i", "pipe:0", "-c:v", "libx264", "-threads", "2",
                "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(directory / "kitchen.mp4"),
            ], stdin=subprocess.PIPE))
            camera = host.sim.robot_camera_name("w:robot-1", "head_camera")
            next_frame = time.monotonic()
        child = subprocess.Popen(command)
        try:
            deadline = time.monotonic() + 260
            while child.poll() is None and time.monotonic() < deadline:
                host.pump(0.05)
                if recorder and time.monotonic() >= next_frame:
                    recorder.stdin.write(host.sim.render(camera, 640, 480, fmt="jpeg"))
                    next_frame = time.monotonic() + 1 / 8
            if child.poll() is None:
                raise TimeoutError("Ego actor exceeded the kitchen demo deadline")
            if child.returncode:
                raise subprocess.CalledProcessError(child.returncode, command)
        finally:
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=15)
        if recorder:
            recorder.stdin.close()
            if recorder.wait(timeout=15):
                raise RuntimeError("ffmpeg could not finish the kitchen video")
        final = heading(host)
        calls = json.loads(actor_report.read_text())["calls"]
        prediction = next(call["result"]["data"] for call in calls if call["name"] == "ego_predict")
        target = prediction["params"]["yaw"]
        residual = math.atan2(math.sin(final - target), math.cos(final - target))
        report = {"judge": "Steward World base yaw", "seed": 11, "initial_yaw_rad": initial,
                  "target_yaw_rad": target, "final_yaw_rad": final, "error_rad": residual,
                  "success": abs(residual) < 0.10 and abs(final - initial) > 0.20}
        (directory / "judge.json").write_text(json.dumps(report, indent=2))
        print(json.dumps(report))
        if not report["success"]:
            raise RuntimeError("World pose did not reach the commanded rotation")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("--dsh", action="store_true", help="drive this episode through the DSH Ego profile")
    parser.add_argument("--video", action="store_true", help="record the simulated head camera to kitchen.mp4 (ffmpeg)")
    args = parser.parse_args()
    run(args.directory, args.dsh, args.video)
