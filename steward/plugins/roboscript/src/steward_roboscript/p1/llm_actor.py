"""An LLM actor for P1 evaluation: an OpenAI-compatible chat model (DeepSeek by default) drives
one episode through the episode's MCP endpoint, using the written skills and the ``ego_*`` tools.

This is the evaluation counterpart of ``plan_client``: the plan client replays a builder's plan,
this actor is given only the task text and its stage names and decides every call itself. It
adds one local tool, ``stage_done``. When the model says a stage is done, the case runner judges
that stage on the World (``stage-N.req`` / ``stage-N.ack``). The model never sees the verdict,
only that the stage was recorded. A failed stage ends the episode, as it does for a plan.

The model endpoint is configured by the environment, never by the episode:

- ``P1_LLM_BASE_URL``: default ``https://api.deepseek.com``.
- ``P1_LLM_MODEL``: default ``deepseek-chat``.
- ``P1_LLM_API_KEY``, else ``DEEPSEEK_API_KEY``.
- ``P1_LLM_KEY_FILE``: a file holding ``KEY=value`` lines or the bare key.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import time
from pathlib import Path

import anyio
import httpx
from pydantic import SecretStr

from roboscript.integrations.mcp.client import connect

from .tasks import TASKS

STAGE_TOOL = {
    "type": "function",
    "function": {
        "name": "stage_done",
        "description": ("Declare that the named stage of the task is complete, in the task's order. The case "
                        "is judged at this moment. Call it once per stage, only after the stage's goal is "
                        "true. After the last stage, call finish."),
        "parameters": {"type": "object", "properties": {
            "stage": {"type": "string", "description": "the stage name, exactly as listed in the brief"},
            "note": {"type": "string", "description": "one line on what you did"}},
            "required": ["stage", "note"], "additionalProperties": False},
    },
}

BRIEF = """You control a household robot (Steward) in a simulated home through tools. Ego ids such as e:12 come from \
ego_summary and ego_query. They can change after a motion, so look them up again rather than reusing old ones.

Task (as the user stated it): {text}

Stages, in order. Call stage_done(stage=...) when each one is complete:
{stages}

How to work:
1. Start with skill_list. Written skills are tested programs for whole operations (carry an object, \
arrange a row, fasten a screw, ...). Skills of layer "recipe" each do one whole kind of task stage end to end \
(including opening and closing what they use): for each stage, if a recipe matches it, call that recipe first, \
with category-level params, and only fall back to smaller skills or low-level ego_predict/ego_execute steps when \
it fails and its error says what is left. skill_call takes `params` as a JSON object encoded as a string.
2. Use ego_summary or ego_query to find objects by category, colour and size before you act. Check the result \
of every skill call (ok, result, error, log). If it failed, read the error, look again, and retry or recover \
another way.
3. Low-level control is still available. ego_predict gives a receipt, ego_execute runs it, and ego_job waits \
on a long job. Use it when no skill fits.
4. Work on ONE stage at a time, in order: do only the current stage's work, check with ego_summary or ego_query \
that its goal holds, call stage_done for it, and only then start the next stage. Every tool result starts with \
the current stage. After the last stage_done, call finish.
5. Call only skills that skill_list lists, by their exact names; never guess a name.
6. Never pick up an object that a skill reported as placed, seated or done (for example a screw seated in a \
hole, listed in doNotPick): picking it undoes that work. When a later step on it is refused (a screw drive the \
camera cannot confirm), report it and go on; do not take the object out to redo it.
Execution tools need a `rationale`; keep it short."""


SCENARIO_BRIEF = """You control a household/workshop robot (Steward) in a simulated environment through tools. Ego ids such as e:12 \
come from ego_summary, ego_query, and ego_state. Ids can change after a motion, so look them up again rather than reusing old ones.

Task (as the user stated it): {text}

How to work:
1. Start with skill_list and ego_summary to inspect the scene and initial robot/object state before acting.
2. Written skills are tested general programs for whole operations. Prefer matching skills (`patrol_stations`, `fulfill_order`, \
`pack_and_carry`, `transfer_object`, `place_held`, `pick_object`, `move_base`, `set_opening`, `wipe_surface`, \
`tilt_held_container`, `survey_vantages`, `view_object`) \
over raw `ego_predict` retry loops. Pass `params` as a JSON object string. Read `status` (`complete`, `partial`, `ambiguous`, \
`blocked`, `unknown`) and its first-sentence guidance before acting again. When carrying an object to a support without mandatory \
route checkpoints, call `place_held` or `transfer_object` directly instead of manually driving `move_base` through narrow gaps; use \
`place_held` (not raw `ego_predict` loops) on tight supports.
3. Low-level control is always available (`ego_predict`, `ego_execute`, `ego_explore`, `ego_inspect`, `ego_job`) when no written \
skill fits. On single-arm robots, omit `arm`. `ego_predict` always takes `yaw` in radians (use `move_base` with `yaw_deg` for degrees).
4. Read ALL ordering, staging, orientation, clearance, and non-disturbance constraints before acting:
   - When the job requires visiting and inspecting several stations/zones without touching or disturbing anything, call \
`patrol_stations` with the ordered stations (default wide standoff `1.35 m` and `0.72 m` clearance) instead of close `view_object` calls.
   - When an item has a required grasp approach heading or a directional feature (e.g. handle) that must point toward a direction or \
landmark at placement, pass `approach_yaw_deg` (on `pick_object`/`transfer_object`) and `face_toward` (with `feature_axis="+y"`, default \
for side handles) on `place_held`/`transfer_object` instead of guessing manual angles. ONLY pass `approach_yaw_deg` or `face_toward` \
when the task explicitly requires an approach direction or feature heading (use tight `approach_tol_deg=10` between fragile obstacles, \
and pass `clear_of`/`protected` for preserved neighbors); omit them otherwise so the planner picks the fastest collision-free approach.
   - For multi-item ordered fulfillment from a multi-bay structure, use `fulfill_order` (with `scan_structure` and `return_to`) or \
`survey_vantages(mode="frontage", around=...)` and filter candidate searches with `graspable_only=true` so structural bins are excluded. \
Lighting/shadows can shift perceived color labels: if a color-filtered search returns no match while `color_unmatched_candidates` exist, \
inspect those candidates immediately with `ego_inspect` rather than touring the room with `locate_object(explore="always")` or `patrol_stations`.
   - When staging or placing an item onto a support surface without an explicit requested corner/offset, use `fit="centred"` \
(or `place_held` with `placement={{"mode":"centre"}}`) rather than inventing manual XY offsets; the planner checks clearance \
against markers and existing items automatically. Prefer `transfer_object` directly over manual `move_base` + `pick_object` + \
`move_base` + `place_held` loops when no mandatory route checkpoints exist, and never repeat a skill that already returned `complete`. \
When restoring a moved item to its original spot, record its initial `[x, y]` from `ego_summary` before picking and restore with `place_held(at=[x, y])`.
   - If the task allows only one container open at a time, strictly follow any explicit container opening order and always close the open \
container completely before opening the next; when the task requires staging an item before restocking a target container (or exchanging \
items between two containers) without explicitly specifying which container to open first, deduce which container currently holds the item \
that must be staged first (usually the OTHER container, not the first container to be restocked) and open/close that source container first.
   - When packing items into a carrier container and delivering it (with or without waypoints, unloading, or return), ALWAYS prefer \
`pack_and_carry` end-to-end rather than manual `transfer_object` + `pick_object` + `move_base` + `place_held` loops, and omit per-item \
`offset` unless exact coordinates are required so balanced inset centreline slots are computed automatically; verify each item's exact \
`category` and `color` (prefer `{{"category":..., "color":...}}` selectors so items are never swapped), and always pass the enclosing \
carrier container (never an inner item) as `container`. For multi-kit sequential deliveries, complete packing AND delivering the first \
container kit (confirming `pack_and_carry` returned `complete`) before touching any item or container for the next kit. When delivering \
a loaded container manually with `place_held` without an explicit requested corner/offset, default to the support centre \
(`placement={{"mode":"centre"}}` / `offset=[0,0]`) — NEVER invent off-centre `at` coordinates or manual `yaw_deg` unless an explicit \
position or directional feature heading is required, so the planner keeps the gripped rim on the near side with minimum reach — and pass \
`keep_contents=true` to `pick_object` when lifting a container with loose/hidden contents.
   - When shifting an internal sliding load inside a closed elongated container while held, pick with `keep_contents=true`, call \
`tilt_held_container(support=<nearby support>, axis="long_axis", down_direction_deg=<bearing of target end>, allow_regrasp=true)` (omit \
`roll_rad` so the host default meets minimum tilt), then lay it flat with `place_held` using `yaw_deg` so the marked end faces the target \
landmark.
   - When a task requires keeping an item held continuously in transit across intervening barriers or dividers without setting it down early, \
map/locate the destination while empty-handed first if unseen, or pass `keep_held_on_failure=true` to `transfer_object` (or execute \
`pick_object` -> `move_base(require_held=true)` -> `place_held`).
   - Use `survey_vantages` (not `locate_object(explore="always")`) to look around known structures or occluders, and `ego_inspect` \
to verify colors/details on candidate tracks.
5. Call only skills listed by skill_list, by exact name. Before calling `finish`, re-check with `ego_summary` (or `ego_state`) \
that every goal condition holds.
Execution tools need a short `rationale`."""


def load_key() -> str:
    key = os.environ.get("P1_LLM_API_KEY") or os.environ.get("DEEPSEEK_API_KEY")
    path = os.environ.get("P1_LLM_KEY_FILE")
    if not key and path and Path(path).expanduser().exists():
        for line in Path(path).expanduser().read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key = line.split("=", 1)[1].strip().strip("'\"") if "=" in line else line
            break
    if not key:
        raise SystemExit("llm_actor: no API key (P1_LLM_API_KEY, DEEPSEEK_API_KEY or P1_LLM_KEY_FILE)")
    return key


def inline_refs(schema: dict) -> dict:
    """Inline ``$ref``s to ``$defs`` (some chat endpoints reject references) and drop the ``$defs``."""
    defs = schema.get("$defs") or schema.get("definitions") or {}

    def walk(node, depth=0):
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and depth < 20:
                target = defs.get(ref.rsplit("/", 1)[-1])
                if target is not None:
                    merged = {**copy.deepcopy(target), **{k: v for k, v in node.items() if k != "$ref"}}
                    return walk(merged, depth + 1)
            return {k: walk(v, depth) for k, v in node.items() if k not in ("$defs", "definitions")}
        if isinstance(node, list):
            return [walk(v, depth) for v in node]
        return node
    return walk(schema)


def openai_tools(mcp_tools) -> list[dict]:
    out = []
    for tool in mcp_tools:
        schema = inline_refs(dict(tool.input_schema or {"type": "object", "properties": {}}))
        out.append({"type": "function", "function": {
            "name": tool.name, "description": (tool.description or "")[:4000], "parameters": schema}})
    return out


def result_text(result) -> str:
    if result.structured_content is not None:
        text = json.dumps(result.structured_content, ensure_ascii=False)
    else:
        text = "\n".join(p.text for p in result.content if p.type == "text")
    if result.is_error:
        text = "ERROR: " + text
    return text


class Chat:
    def __init__(self, base_url: str, model: str, key: str, temperature: float | None):
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.model = model
        self.key = SecretStr(key)
        self.temperature = temperature
        self.usage = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0}

    async def complete(self, http: httpx.AsyncClient, messages: list[dict], tools: list[dict]) -> dict:
        body = {"model": self.model, "messages": messages, "tools": tools, "tool_choice": "auto"}
        if self.temperature is not None:
            body["temperature"] = self.temperature
        waits = [5, 15, 45, 90, 180] + [300] * 22  # rides out about two hours of an unreachable endpoint
        for attempt in range(len(waits) + 1):
            try:
                response = await http.post(self.url, json=body, headers={
                    "Authorization": f"Bearer {self.key.get_secret_value()}"})
                if response.status_code in (429, 500, 502, 503, 504) and attempt < len(waits):
                    await anyio.sleep(waits[attempt])
                    continue
                response.raise_for_status()
                data = response.json()
                usage = data.get("usage") or {}
                self.usage["calls"] += 1
                self.usage["prompt_tokens"] += usage.get("prompt_tokens", 0)
                self.usage["completion_tokens"] += usage.get("completion_tokens", 0)
                self.usage["cached_tokens"] += usage.get("prompt_cache_hit_tokens", 0)
                return data["choices"][0]["message"]
            except (httpx.TransportError, httpx.TimeoutException):
                if attempt >= len(waits):
                    raise
                await anyio.sleep(waits[attempt])
        raise RuntimeError("unreachable")


def shrink(messages: list[dict], keep_tail: int = 40, cap: int = 1500) -> None:
    """Keep the prompt bounded: tool results older than the last ``keep_tail`` messages are cut to ``cap`` chars."""
    for message in messages[1:-keep_tail]:
        if message.get("role") == "tool" and len(message.get("content", "")) > cap:
            message["content"] = message["content"][:cap] + " ...[cut]"


async def run(task_id: str | None, stages_dir: Path | None, record: Path, max_calls: int, result_cap: int,
              scenario_text: str | None = None) -> int:
    if scenario_text is not None:
        names: list[str] = []
        task_text = scenario_text.strip()
        staged = False
    else:
        assert task_id is not None
        task = TASKS[task_id]
        names = [name for name, _ in task.stages]
        task_text = task.text
        staged = True
    chat = Chat(os.environ.get("P1_LLM_BASE_URL", "https://api.deepseek.com"),
                os.environ.get("P1_LLM_MODEL", "deepseek-chat"), load_key(),
                float(os.environ["P1_LLM_TEMPERATURE"]) if os.environ.get("P1_LLM_TEMPERATURE") else None)
    token = SecretStr(os.environ["ROBOSCRIPT_EPISODE_TOKEN"])
    calls, verdicts, transcript = [], [], []
    started = time.monotonic()
    code, end_note = 1, "model stopped"

    def save():
        record.write_text(json.dumps({"model": chat.model, "usage": chat.usage, "calls": calls, "verdicts": verdicts,
                                      "transcript": transcript, "wall_s": round(time.monotonic() - started, 1)},
                                     indent=2, ensure_ascii=False))

    async with connect(os.environ["ROBOSCRIPT_EPISODE_URL"], token=token, era="legacy", read_timeout_s=None) as client, \
            httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=600.0), trust_env=True) as http:
        listed = await client.list_tools()
        mcp_tools = [t for t in listed.tools if t.name != "finish"]
        finish = next((t for t in listed.tools if t.name == "finish"), None)
        extra_tools = ([STAGE_TOOL] if staged else []) + (openai_tools([finish]) if finish else [])
        tools = openai_tools(mcp_tools) + extra_tools
        if staged:
            brief = BRIEF.format(text=task_text, stages="\n".join(f"{i + 1}. {n}" for i, n in enumerate(names)))
            start_prompt = "Begin. Work until every stage is done, then call finish."
            nudge_prompt = ("Answer with a tool call: continue the task, call "
                            "stage_done when a stage is complete, finish at the end.")
        else:
            brief = SCENARIO_BRIEF.format(text=task_text)
            start_prompt = "Begin. Complete the task while obeying all constraints, then call finish."
            nudge_prompt = "Answer with a tool call: continue the task, or call finish once every requirement holds."
        messages: list[dict] = [{"role": "system", "content": brief},
                                {"role": "user", "content": start_prompt}]
        next_stage = 0
        finished = False
        while chat.usage["calls"] < max_calls and not finished:
            shrink(messages)
            reply = await chat.complete(http, messages, tools)
            message = {"role": "assistant", "content": reply.get("content") or ""}
            if reply.get("reasoning_content"):
                message["reasoning_content"] = reply["reasoning_content"]
            tool_calls = reply.get("tool_calls") or []
            if tool_calls:
                message["tool_calls"] = tool_calls
            messages.append(message)
            transcript.append({"assistant": (reply.get("content") or "")[:2000],
                               "reasoning": (reply.get("reasoning_content") or "")[:1500],
                               "tools": [c["function"]["name"] for c in tool_calls]})
            if not tool_calls:
                messages.append({"role": "user", "content": nudge_prompt})
                save()
                continue
            for call in tool_calls:
                name = call["function"]["name"]
                try:
                    args = json.loads(call["function"].get("arguments") or "{}")
                except json.JSONDecodeError as exc:
                    messages.append({"role": "tool", "tool_call_id": call["id"],
                                     "content": f"ERROR: arguments are not JSON: {exc}"})
                    continue
                if finished:
                    messages.append({"role": "tool", "tool_call_id": call["id"], "content": "episode over"})
                    continue
                if staged and name == "stage_done":
                    stage = str(args.get("stage", ""))
                    expected = names[next_stage] if next_stage < len(names) else None
                    if stages_dir is not None:
                        (stages_dir / f"stage-{next_stage}.req").write_text(json.dumps(
                            {"name": stage, "plan_ok": True, "plan_error": None, "note": args.get("note")},
                            ensure_ascii=False))
                        ack = stages_dir / f"stage-{next_stage}.ack"
                        while not ack.exists():
                            await anyio.sleep(0.2)
                        verdict = json.loads(ack.read_text())
                    else:
                        verdict = {"name": stage, "ok": stage == expected, "detail": "no judge"}
                    verdicts.append(verdict)
                    calls.append({"stage": stage, "tool": name, "args": args, "t": round(time.monotonic() - started, 1)})
                    next_stage += 1
                    if not verdict.get("ok"):
                        end_note, finished = f"stage {stage!r} failed", True
                        content = "Stage recorded. The episode is over."
                    elif next_stage >= len(names):
                        content = "Stage recorded. All stages are recorded: call finish."
                    else:
                        content = f"Stage recorded. Next stage: {names[next_stage]}."
                    messages.append({"role": "tool", "tool_call_id": call["id"], "content": content})
                    continue
                if name == "finish":
                    finished = True
                    end_note = str(args.get("note") or "finish")
                    if staged:
                        code = 0 if next_stage >= len(names) and all(v.get("ok") for v in verdicts) else 1
                    else:
                        code = 0
                    messages.append({"role": "tool", "tool_call_id": call["id"], "content": "finished"})
                    calls.append({"stage": None, "tool": name, "args": args, "t": round(time.monotonic() - started, 1)})
                    continue
                stage_name = names[min(next_stage, len(names) - 1)] if staged else None
                if name == "skill_call" and not isinstance(args.get("params", "{}"), str):
                    args["params"] = json.dumps(args["params"], ensure_ascii=False)
                result = await client.call_tool(name, args)
                text = result_text(result)
                calls.append({"stage": stage_name, "tool": name, "args": args, "error": bool(result.is_error),
                              "structured": result.structured_content, "t": round(time.monotonic() - started, 1)})
                # skill_list is the actor's whole menu: never cut it (a cut list hid the stage recipes).
                cap = max(result_cap, 100_000) if name == "skill_list" else result_cap
                body = text[:cap] + (" ...[cut]" if len(text) > cap else "")
                if staged:
                    current = names[min(next_stage, len(names) - 1)]
                    body = f"[current stage: {current}] " + body
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": body})
            save()
        if not finished:
            end_note = f"model call budget {max_calls} spent"
            if not staged:
                code = 2  # clean budget exhaustion (distinct from unexpected crash exit 1)
        finish_res = await client.call_tool("finish", {"note": end_note[:200]})
        if finish_res.is_error and code == 0:
            code = 1
    save()
    return code


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m steward_roboscript.p1.llm_actor")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--task", choices=sorted(TASKS))
    group.add_argument("--scenario-task-file", type=Path,
                       help="UTF-8 file holding the built-in scenario's official task prompt (single-task mode)")
    parser.add_argument("--stages", type=Path)
    parser.add_argument("--record", type=Path, required=True)
    parser.add_argument("--max-calls", type=int, default=int(os.environ.get("P1_LLM_MAX_CALLS", "120")))
    parser.add_argument("--result-cap", type=int, default=8000, help="characters of a tool result the model sees")
    args = parser.parse_args(argv)
    scenario_text = args.scenario_task_file.read_text(encoding="utf-8") if args.scenario_task_file else None
    return anyio.run(run, args.task, args.stages, args.record, args.max_calls, args.result_cap, scenario_text)


if __name__ == "__main__":
    raise SystemExit(main())
