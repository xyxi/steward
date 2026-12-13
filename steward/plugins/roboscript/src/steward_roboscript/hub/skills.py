"""Offer written skills to the episode as ``skill_list`` and ``skill_call``."""
from __future__ import annotations

import json
import os

from pydantic import BaseModel, JsonValue

from roboscript.contracts.tools import ContentPart, TextPart
from roboscript.contracts.errors import InfraError, ToolError
from roboscript.tools import Rationale, ToolContext, Toolset, tool

from ..skills.api import EgoApi, Limits, SkillError, Trace
from ..skills.loader import WrittenSkill
from .tools import SkillReceipt, StewardEgo, receipt_of

# Wall-clock bound of one top-level skill call (``Limits.wall_s``); P1 raises it at the slow perception levels.
SKILL_WALL_S = float(os.environ.get("P1_SKILL_WALL_S") or Limits().wall_s)
CALL_TIMEOUT_S = SKILL_WALL_S + 300.0


class SkillCards(BaseModel):
    skills: list[dict[str, JsonValue]]


class SkillCallResult(BaseModel):
    name: str
    ok: bool
    result: JsonValue = None
    error: str | None = None
    log: list[str] = []
    receipts: list[SkillReceipt] = []


def render_json(result: BaseModel) -> list[ContentPart]:
    return [TextPart(text=result.model_dump_json())]


class StewardSkills(Toolset):
    name = "skills"

    def __init__(self, ego: StewardEgo, skills: dict[str, WrittenSkill], limits: Limits | None = None):
        self.ego, self.skills, self.limits = ego, skills, limits or Limits(wall_s=SKILL_WALL_S)

    async def invoke(self, name: str, params: dict, api: EgoApi):
        skill = self.skills.get(name)
        if skill is None:
            raise SkillError(f"unknown skill {name!r}; known: {', '.join(sorted(self.skills))}")
        missing = [p for p in params if p not in skill.params]
        if missing:
            raise SkillError(f"{name} takes {sorted(skill.params)}, not {missing}")
        api.log(f"> {name} {json.dumps(params, ensure_ascii=False)[:300]}")
        return await skill.run(api, dict(params))

    @tool(kind="pure", tier="D", render=render_json)
    async def skill_list(self, ctx: ToolContext) -> SkillCards:
        """List the written skills this robot has: name, layer (skill or recipe), what each does and its parameters."""
        return SkillCards(skills=[s.card() for s in sorted(self.skills.values(), key=lambda s: s.name)])

    @tool(kind="execution", tier="D", timeout_s=CALL_TIMEOUT_S, render=render_json)
    async def skill_call(self, ctx: ToolContext, rationale: Rationale, name: str,
                         params: str = "{}") -> SkillCallResult:
        """Run one written skill and report its result, log and the Steward jobs it ran.

        params is a JSON object of the skill's parameters as skill_list names them (Ego ids and
        values), for example {"object": "e:12", "surface": "e:3"}."""
        if name not in self.skills:
            raise ToolError(f"unknown skill {name!r}; call skill_list")
        try:
            params = json.loads(params or "{}")
        except json.JSONDecodeError as exc:
            raise ToolError(f"params is not JSON: {exc}") from None
        if not isinstance(params, dict):
            raise ToolError("params must be a JSON object")
        trace = Trace()
        jobs = ctx.state.setdefault("jobs", set())

        async def dispatch(prediction, wait_s):
            return await self.ego.dispatch(prediction, wait_s, jobs)

        api = EgoApi(self.ego.request, dispatch, self.ego.wait_job, self.invoke, self.limits, trace)
        receipts = []
        try:
            result = await self.invoke(name, dict(params or {}), api)
            ok, error = True, None
        except SkillError as exc:
            result, ok, error = None, False, str(exc)
        except ToolError as exc:
            result, ok, error = None, False, f"refused by the Ego API: {exc}"
        except InfraError:
            raise
        except Exception as exc:  # noqa: BLE001 - a bug in a written skill is that skill's failure
            result, ok, error = None, False, f"{type(exc).__name__} in a written skill: {exc}"
        for job in trace.jobs:
            receipts.append(receipt_of({**job, "receipt": job.get("id") or ""}, job.get("id") or ""))
        try:
            json.dumps(result, allow_nan=False)
        except (TypeError, ValueError):
            result = repr(result)[:2000]
        return SkillCallResult(name=name, ok=ok, result=result, error=error, log=trace.log[-200:],
                               receipts=receipts)
