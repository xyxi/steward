"""Keyless plan client: runs a task plan's tool calls through the episode's MCP endpoint.

A plan is data (``plan.json``)::

    {"stages": [{"name": "table", "calls": [{"tool": "skill_call",
                                              "args": {"name": "arrange_row", "params": {...}}}]}]}

Execution tools get a generic rationale. After each stage the client asks the case runner to judge
(``--stages``: ``stage-N.req`` / ``stage-N.ack``) and stops at the first stage whose calls failed or
whose check failed. It receives only the episode URL and bearer (``ROBOSCRIPT_EPISODE_*``).
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import anyio
from pydantic import SecretStr

from roboscript.integrations.mcp.client import connect

RATIONALE = {"stage": "p1", "scene": "Steward P1 case", "progress": "plan step", "plan": "run the planned call"}
EXECUTION = {"skill_call", "ego_execute", "ego_explore"}


def failed(name: str, structured) -> str | None:
    if not isinstance(structured, dict):
        return None
    if name == "skill_call" and structured.get("ok") is False:
        return structured.get("error") or "skill failed"
    if name in ("ego_execute", "ego_explore") and structured.get("state") not in (None, "succeeded"):
        return f"{name} {structured.get('state')}: {structured.get('note')}"
    return None


async def run(plan_path: Path, stages_dir: Path | None, record: Path) -> int:
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    token = SecretStr(os.environ["ROBOSCRIPT_EPISODE_TOKEN"])
    calls, verdicts = [], []
    code = 0
    async with connect(os.environ["ROBOSCRIPT_EPISODE_URL"], token=token, era="legacy", read_timeout_s=None) as client:
        for index, stage in enumerate(plan["stages"]):
            error = None
            for step in stage["calls"]:
                name, args = step["tool"], dict(step.get("args") or {})
                if name in EXECUTION:
                    args.setdefault("rationale", RATIONALE)
                if name == "skill_call" and not isinstance(args.get("params", "{}"), str):
                    args["params"] = json.dumps(args["params"], ensure_ascii=False)
                result = await client.call_tool(name, args)
                text = [p.text[:4000] for p in result.content if p.type == "text"]
                calls.append({"stage": stage["name"], "tool": name, "args": args, "error": bool(result.is_error),
                              "structured": result.structured_content, "text": text})
                record.write_text(json.dumps({"calls": calls, "verdicts": verdicts}, indent=2, ensure_ascii=False))
                error = ("; ".join(text) or "tool error") if result.is_error else failed(name, result.structured_content)
                if error:
                    break
            verdict = {"name": stage["name"], "ok": error is None, "detail": error or "plan stage ran"}
            if stages_dir is not None:
                (stages_dir / f"stage-{index}.req").write_text(json.dumps(
                    {"name": stage["name"], "plan_ok": error is None, "plan_error": error}, ensure_ascii=False))
                ack = stages_dir / f"stage-{index}.ack"
                while not ack.exists():
                    await anyio.sleep(0.2)
                verdict = json.loads(ack.read_text())
            verdicts.append(verdict)
            record.write_text(json.dumps({"calls": calls, "verdicts": verdicts}, indent=2, ensure_ascii=False))
            if error or not verdict["ok"]:
                code = 1
                break
        await client.call_tool("finish", {"note": "plan complete" if code == 0 else "plan stopped"})
    return code


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m steward_roboscript.p1.plan_client")
    parser.add_argument("plan", type=Path)
    parser.add_argument("--stages", type=Path)
    parser.add_argument("--record", type=Path, required=True)
    args = parser.parse_args(argv)
    return anyio.run(run, args.plan, args.stages, args.record)


if __name__ == "__main__":
    raise SystemExit(main())
