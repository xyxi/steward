"""The robot's Ego Runtime and Ego API in a process of their own, as ``steward up`` runs them.

    python -m steward_roboscript.p1.ego_proc --robot-url URL --phase phase1 --out DIR [--body steward-bot]

Prints one JSON line ``{"egoApi": url}`` once the API serves, then runs until its standard input
closes (the case runner holds the other end). At the RGB-D levels the runtime's fusion of every
depth frame is heavy Python work; in the case runner's process it competed for the interpreter
lock with the World's physics and rendering, and the World ran at a few percent of its speed.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def make_runtime(robot_url: str, body: str, segmenter, perception_hz: float | None = None):
    """The Ego Runtime of ``body``, wired as ``steward ego --body <id>`` wires it; ``perception_hz``
    replaces the default rate at which camera frames are fused (None: Steward's default)."""
    from steward.assets.generators import steward_bot
    from steward.ego.runtime import EgoRuntime, RobotLink, RuntimeConfig

    link = RobotLink(robot_url)
    base = RuntimeConfig() if perception_hz is None else RuntimeConfig(perception_hz=float(perception_hz))
    if body == "steward-bot":
        return EgoRuntime(link, steward_bot().to_dict(), base, segmenter=segmenter)
    from steward.ego.bodies import body_arm, robot_model, runtime_config

    model = robot_model(body)
    return EgoRuntime(link, model, runtime_config(body, base), segmenter=segmenter, arm=body_arm(body, model))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m steward_roboscript.p1.ego_proc")
    parser.add_argument("--robot-url", required=True)
    parser.add_argument("--phase", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--body", default="steward-bot")
    parser.add_argument("--perception-hz", type=float)
    args = parser.parse_args(argv)
    from steward.ego.server import ego_api

    from steward_roboscript.ego_routes.sensor import install

    from .case import _perception

    _misnames, segmenter = _perception(args.phase, args.out)
    runtime = make_runtime(args.robot_url, args.body, segmenter, args.perception_hz)
    runtime.start()
    api = ego_api(runtime)
    install(api, runtime)
    api.start()
    print(json.dumps({"egoApi": api.url}), flush=True)
    try:
        sys.stdin.read()  # returns when the case runner closes the pipe or exits
    finally:
        api.stop()
        runtime.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
