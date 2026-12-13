"""The only interface a written skill sees: Steward's Ego API, tier D.

A skill gets one ``EgoApi`` and its ``params``::

    async def run(ego: EgoApi, params: dict) -> dict

Every method is a request to the robot's Ego HTTP API (``/ego/*``, ``/skill/*``, ``/clock/sleep``
and the plugin's ticketed dispatch). Nothing here reads the World. Object, surface and drawer ids
are Ego ids from ``summary``/``query``; they can change when perception re-associates objects, so
look them up again after a motion.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable
from urllib.parse import urlencode


class SkillError(Exception):
    """Raised by a skill (or by ``EgoApi``) when it cannot complete; the message is reported."""


@dataclass
class Limits:
    """Bounds of one top-level ``skill_call``, nested calls included."""

    motions: int = 300
    """Jobs dispatched (``run`` and ``explore``)."""
    wall_s: float = 10500.0
    depth: int = 6
    """Nested ``call`` levels."""


@dataclass
class Trace:
    """What one top-level call did, returned to the caller with its result."""

    log: list[str] = field(default_factory=list)
    jobs: list[dict] = field(default_factory=list)
    started: float = field(default_factory=time.monotonic)


class EgoApi:
    """Ego API for one top-level skill call. ``request`` is the Hub toolset's HTTP call,
    ``dispatch`` its ticketed run-and-wait, ``invoke`` runs another loaded skill by name."""

    def __init__(self, request: Callable[..., Awaitable[Any]], dispatch: Callable[..., Awaitable[dict]],
                 wait_job: Callable[..., Awaitable[dict]], invoke: Callable[..., Awaitable[dict]],
                 limits: Limits | None = None, trace: Trace | None = None, depth: int = 0):
        self._request, self._dispatch, self._wait_job, self._invoke = request, dispatch, wait_job, invoke
        self._limits = limits or Limits()
        self._trace = trace or Trace()
        self._depth = depth

    # Reading the Ego state ---------------------------------------------------------------

    async def summary(self) -> dict:
        """``{"self": {...robot pose, holding...}, "objects": [{id, category, categories, position,
        yawDeg, sizeM, on, uncertaintyM, color, extentM, ...}], ...}``."""
        return (await self._request("GET", "/ego/summary")).json()

    async def state(self) -> dict:
        """Raw serialized Ego ``SceneState`` (``entities``, ``relations``, ``layers``, ``self``)."""
        return (await self._request("GET", "/ego/state")).json()

    async def query(self, category: str | None = None, near: str | None = None,
                    radius: float | None = None) -> list[dict]:
        """Objects whose category is ``category`` (and within ``radius`` m of ``near``)."""
        query = {k: v for k, v in (("category", category), ("near", near), ("radius", radius)) if v is not None}
        return (await self._request("GET", "/ego/query?" + urlencode(query))).json()["objects"]

    async def observe(self) -> dict:
        """One fresh look with the cameras; no motion."""
        return (await self._request("POST", "/ego/observe", {}, 60)).json()

    async def inspect(self, entity: str, px: int = 24) -> dict:
        """A close look at one object: measured extent, appearance and a viewing-distance hint."""
        return (await self._request("POST", "/ego/inspect", {"entity": entity, "px": px}, 60)).json()

    async def screw_holes(self, entity: str) -> dict:
        """Screw holes the robot measured on one object (ids, positions, axes, groups), as
        ``ego_screw_holes`` returns them; refreshes the cameras first."""
        return (await self._request("POST", "/ego/screw-holes", {"entity": entity}, 120)).json()

    async def match_face(self, entities: list[str], reference: str, px: int = 24) -> dict:
        """Compare the visible faces of ``entities`` against ``reference`` (an Ego id)."""
        return (await self._request("POST", "/ego/match-face",
                                    {"entities": list(entities), "reference": reference, "px": px}, 120)).json()

    async def gripper_pose(self) -> dict:
        """The working gripper's pose relative to the base and the cameras, without imaging."""
        return (await self._request("GET", "/ego/gripper/pose")).json()

    async def candidates(self, name: str, size: list[float] | None = None, exclude: list[str] | None = None,
                         limit: int | None = None) -> list[dict]:
        """Ego objects that could be the part a manual names (by name and optional size)."""
        body = {k: v for k, v in (("name", name), ("size", size), ("exclude", exclude), ("limit", limit)) if v is not None}
        return (await self._request("POST", "/ego/candidates", body, 60)).json()["candidates"]

    async def annotate(self, entity: str, label: str | None = None, affordances: list[str] | None = None) -> dict:
        """Name an Ego object as the skill identified it (label, affordances)."""
        body = {k: v for k, v in (("entity", entity), ("label", label), ("affordances", affordances)) if v is not None}
        return (await self._request("POST", "/ego/annotate", body)).json()

    async def sleep(self, seconds: float) -> float:
        """Let ``seconds`` of world time pass (objects settle, perception updates); returns world time."""
        return (await self._request("POST", "/clock/sleep", {"seconds": float(seconds)}, seconds + 60)).json()["t"]

    # Acting --------------------------------------------------------------------------------

    async def predict(self, skill: str, **params) -> dict:
        """``POST /ego/predict``: a receipt ``{id, skill, feasible, risk, withinRiskLimit, issues,
        blockers, plan, ...}``. Parameters as Steward's native ``ego_predict`` takes them."""
        params = {k: v for k, v in params.items() if v is not None}
        return (await self._request("POST", "/ego/predict", {"skill": skill, "params": params}, 60)).json()

    async def run(self, receipt: dict | str, wait_s: float = 600.0) -> dict:
        """Run a receipt once and wait up to ``wait_s``. Returns the job ``{id, skill, state,
        message, log, postcondition?}``; ``state`` is ``succeeded``, ``failed``, ``stopped`` or
        ``running`` (still going after ``wait_s``: wait with ``job``). Raises ``SkillError`` for a
        receipt the robot refuses (expired, used, over the risk limit)."""
        self._count_motion()
        rid = receipt if isinstance(receipt, str) else receipt["id"]
        try:
            job = await self._dispatch(rid, wait_s)
        except Exception as exc:  # the Hub's ToolError for a refused receipt
            if type(exc).__name__ == "ToolError":
                raise SkillError(str(exc)) from None
            raise
        self._record(job)
        return job

    async def explore(self, wait_s: float = 300.0) -> dict:
        """Look around in place (rotation only, no receipt); returns the finished job."""
        self._count_motion()
        job = (await self._request("POST", "/ego/explore", {}, 130)).json()
        job = await self._wait_job(job["id"], wait_s)
        self._record(job)
        return job

    async def job(self, job_id: str, wait_s: float = 0.0) -> dict:
        """A job's record; with ``wait_s`` wait for it to end first."""
        return await self._wait_job(job_id, wait_s)

    async def stop(self) -> dict:
        """Stop the robot's current motion."""
        return (await self._request("POST", "/skill/stop", {})).json()

    # Composition and reporting ------------------------------------------------------------

    async def call(self, name: str, **params) -> dict:
        """Run another written skill by name and return its result (its log joins this call's)."""
        if self._depth + 1 > self._limits.depth:
            raise SkillError(f"skill nesting deeper than {self._limits.depth}")
        return await self._invoke(name, params, EgoApi(self._request, self._dispatch, self._wait_job,
                                                       self._invoke, self._limits, self._trace, self._depth + 1))

    def log(self, message: str) -> None:
        """A line for the caller's report (keep it short)."""
        self._check_clock()
        self._trace.log.append(str(message)[:500])

    # Internals ------------------------------------------------------------------------------

    def _count_motion(self) -> None:
        self._check_clock()
        if len(self._trace.jobs) >= self._limits.motions:
            raise SkillError(f"more than {self._limits.motions} motions in one skill call")

    def _check_clock(self) -> None:
        if time.monotonic() - self._trace.started > self._limits.wall_s:
            raise SkillError(f"skill call ran longer than {self._limits.wall_s:g} s")

    def _record(self, job: dict) -> None:
        self._trace.jobs.append({k: job.get(k) for k in ("id", "skill", "state", "message")})
