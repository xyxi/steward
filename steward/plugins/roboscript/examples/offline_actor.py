"""Keyless actor for the public Steward/RoboScript demos. Receives only an episode bearer."""
import argparse
import json
import math
import os
from pathlib import Path

import anyio
from pydantic import SecretStr
from roboscript.integrations.mcp.client import connect

RATIONALE = {"stage": "demo", "scene": "public simulation", "progress": "state observed",
             "plan": "execute the selected operation"}


async def run(backend, output):
    token = SecretStr(os.environ["ROBOSCRIPT_EPISODE_TOKEN"])
    calls = []
    async with connect(os.environ["ROBOSCRIPT_EPISODE_URL"], token=token, era="legacy") as client:
        tools = await client.list_tools()
        names = [t.name for t in tools.tools]
        assert not any(n.startswith(("true_", "judge", "expert", "diagnose")) for n in names)

        async def use(name, args=None, *, error=False):
            result = await client.call_tool(name, args or {})
            calls.append({"name": name, "error": result.is_error,
                          "result": result.structured_content,
                          "text": [p.text[:2500] for p in result.content if p.type == "text"]})
            if bool(result.is_error) != error:
                raise ValueError(f"{name}: {calls[-1]}")
            return result.structured_content

        for hidden in ("true_objects", "expert_trace", "world_state", "judge"):
            await use(hidden, error=True)
        if backend == "mock":
            await use("get_robot_state")
            await use("hold", {"rationale": RATIONALE, "steps": 3})
        else:
            state = (await use("ego_summary"))["data"]
            measured = await use("ego_rgbd")
            assert measured["metadata"]["frame"] == "odometry" and measured["capture"]["depth"]
            pose = state["self"]
            prediction = (await use("ego_predict", {"skill": "navigate", "x": pose["x"],
                                                    "y": pose["y"], "yaw": math.radians(pose["yawDeg"]) + 0.45}))["data"]
            if not prediction["withinRiskLimit"]:
                raise ValueError(f"Steward rejected navigation: {prediction['issues']}")
            args = {"prediction": prediction["id"], "rationale": RATIONALE}
            done = await use("ego_execute", args)
            assert done["ok"] and done["steps_used"] == 1
            await use("ego_job", {"job": done["job"]})
            await use("ego_execute", args, error=True)
        await use("finish", {"note": "public demo complete"})
    output.write_text(json.dumps({"tools": names, "calls": calls}, indent=2), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("backend", choices=["mock", "steward"])
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    anyio.run(run, args.backend, args.output)
