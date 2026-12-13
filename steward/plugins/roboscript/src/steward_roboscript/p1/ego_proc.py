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


def make_runtime_with_identity(robot_url: str, body: str, segmenter, perception_hz: float | None = None):
    """The Ego Runtime of ``body`` and its port identity, wired as ``steward ego --body <id>`` wires them;
    ``perception_hz`` replaces the default rate at which camera frames are fused (None: Steward's default)."""
    import importlib
    import math
    from steward.ego.runtime import EgoRuntime, RobotLink

    bodies = sys.modules.get("steward.ego.bodies") or importlib.import_module("steward.ego.bodies")

    if perception_hz is not None:
        hz = float(perception_hz)
        if not math.isfinite(hz) or hz <= 0.0:
            raise ValueError(f"perception_hz must be finite and positive, got {perception_hz!r}")
    else:
        hz = None

    link = RobotLink(robot_url)
    require_body = getattr(link, "require_body", None)
    prepare_body = getattr(bodies, "prepare_body", None)
    if callable(require_body) and callable(prepare_body):
        from steward.ego.runtime import RuntimeConfig

        identity = require_body(body)
        base = RuntimeConfig() if hz is None else RuntimeConfig(perception_hz=hz)
        setup = prepare_body(body, base,
                             base_footprint=bodies.declared_base(identity),
                             arm_envelope=bodies.declared_arm(identity))
        runtime = EgoRuntime(link, setup.model, setup.config, segmenter=segmenter, arm=setup.arm)
        return runtime, identity

    # Fallback for unit tests that stub steward.ego.bodies / RobotLink without PR #58 helpers.
    if body == "steward-bot":
        from steward.assets.generators import steward_bot
        from steward.ego.runtime import RuntimeConfig

        base = RuntimeConfig() if hz is None else RuntimeConfig(perception_hz=hz)
        return EgoRuntime(link, steward_bot().to_dict(), base, segmenter=segmenter), None
    model = bodies.robot_model(body)
    cfg = bodies.runtime_config(body) if hz is None else bodies.runtime_config(body, hz)
    return EgoRuntime(link, model, cfg, segmenter=segmenter, arm=bodies.body_arm(body, model)), None


def make_runtime(robot_url: str, body: str, segmenter, perception_hz: float | None = None):
    """The Ego Runtime of ``body``, wired as ``steward ego --body <id>`` wires it."""
    runtime, _identity = make_runtime_with_identity(robot_url, body, segmenter, perception_hz)
    return runtime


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
    runtime, identity = make_runtime_with_identity(args.robot_url, args.body, segmenter, args.perception_hz)
    runtime.start()
    api = ego_api(runtime, robot_identity=identity)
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
