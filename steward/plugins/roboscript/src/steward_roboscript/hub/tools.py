"""Expose Steward's Ego-only skills to the public RoboScript Hub."""
import io
import json
import math
import os
import time
from typing import Literal
from urllib.parse import quote, urlencode
from uuid import uuid4

import anyio
import httpx
import numpy as np
from pydantic import BaseModel, JsonValue

from roboscript.blobs import put_frame
from roboscript.contracts.camera import CameraFrame, CameraModel
from roboscript.contracts.tools import ContentPart, ImagePart, TextPart
from roboscript.contracts.errors import InfraError, ToolError
from roboscript.contracts.receipt import ActionReceipt, ReceiptReason
from roboscript.tools import Rationale, ToolContext, Toolset, tool

PredictedSkill = Literal["navigate", "pick", "place", "open", "close", "pour", "wipe",
                         "insert_screw_into_hole", "drive_screw", "seat_screw", "assemble_onto",
                         "fasten_onto", "flip_assembly", "regrasp_upright"]
"""The Ego skills this toolset predicts and dispatches: moving, taking, putting down, drawers,
pouring, wiping, and the screw and assembly skills."""

WAIT_S = {"navigate": 300.0, "pick": 600.0, "place": 600.0, "open": 600.0, "close": 600.0, "pour": 600.0,
          "wipe": 600.0, "insert_screw_into_hole": 1200.0, "drive_screw": 1200.0, "seat_screw": 1800.0,
          "assemble_onto": 3600.0, "fasten_onto": 5400.0, "flip_assembly": 1800.0, "regrasp_upright": 1200.0}
"""How long ``ego_execute`` waits for a dispatched job before it returns it still running."""
DEFAULT_WAIT_S = 900.0
WAIT_SLICE_S = 60.0
"""One ``/skill/wait`` request at most this long, so a lost connection is noticed."""
LOG_TAIL = 12



# Seconds an Ego API request may take. An Ego Runtime that segments its frames with a remote
# service (phase1-sam) answers slowly while a keyframe is out; the P1 driver raises this there.
EGO_HTTP_TIMEOUT_S = float(os.environ.get("P1_EGO_HTTP_TIMEOUT_S") or 20.0)
EXPLORE_WAIT_S = float(os.environ.get("P1_EGO_EXPLORE_WAIT_S") or 300.0)

class EgoResult(BaseModel):
    data: dict[str, JsonValue]


def render_data(result: EgoResult) -> list[ContentPart]:
    return [TextPart(text=json.dumps(result.data, ensure_ascii=False, allow_nan=False))]


class FrameResult(BaseModel):
    capture: CameraFrame
    metadata: dict[str, JsonValue]


def render_frame(result: FrameResult) -> list[ContentPart]:
    frame = result.capture
    text = json.dumps({"capture": frame.model_dump(mode="json"), "metadata": result.metadata})
    return [TextPart(text=text), ImagePart(blob=frame.rgb, label=frame.camera.name)]


class SkillReceipt(ActionReceipt):
    prediction: str
    job: str
    state: str
    skill: str | None = None
    postcondition: dict[str, JsonValue] | None = None
    log: list[JsonValue] = []


def render_skill(result: SkillReceipt) -> list[ContentPart]:
    return [TextPart(text=result.model_dump_json())]


def receipt_of(job: dict, prediction: str) -> SkillReceipt:
    """An action receipt for a Steward job: ok when it succeeded, stopped short otherwise (still
    running, stopped or failed; ``state`` and ``note`` say which)."""
    reason = ReceiptReason.ok if job["state"] == "succeeded" else ReceiptReason.stopped_short
    return SkillReceipt(reason=reason, steps_used=1, note=job.get("message") or "", prediction=prediction,
                        job=job["id"], state=job["state"], skill=job.get("skill"),
                        postcondition=job.get("postcondition"), log=list(job.get("log") or [])[-LOG_TAIL:])


class StewardEgo(Toolset):
    name = "steward"

    def __init__(self, endpoint: str):
        self.endpoint = endpoint.rstrip("/")

    async def start(self, runtime):
        self.http = httpx.AsyncClient(base_url=self.endpoint, trust_env=False, timeout=EGO_HTTP_TIMEOUT_S)

    async def stop(self):
        await self.http.aclose()

    async def request(self, method, path, body=None, timeout=None):
        timeout = EGO_HTTP_TIMEOUT_S if timeout is None else max(timeout, EGO_HTTP_TIMEOUT_S)
        try:
            result = await self.http.request(method, path, json=body, timeout=timeout)
            result.raise_for_status()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (400, 403, 404, 409, 422):
                raise ToolError(f"{path}: {exc.response.text}") from exc
            raise InfraError("sim_fault", str(exc)) from exc
        except httpx.RequestError as exc:
            raise InfraError("not_ready", str(exc)) from exc
        return result

    async def wait_job(self, job_id: str, wait_s: float) -> dict:
        """Wait up to ``wait_s`` for a job to end, in slices; returns its record, which may still
        be running. Never stops the job."""
        deadline = time.monotonic() + max(0.0, wait_s)
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return (await self.request("GET", "/skill/status?job=" + quote(job_id, safe=""))).json()
            slice_s = min(WAIT_SLICE_S, left)
            done = (await self.request("POST", "/skill/wait", {"job": job_id, "timeoutS": slice_s},
                                       slice_s + 15)).json()
            if done["state"] != "running":
                return done

    async def dispatch(self, prediction: str, wait_s: float, jobs: set | None = None) -> dict:
        """Run a prediction receipt once through the plugin's ticketed route and wait for it.

        A lost reply is retried with the same ticket, which resolves to the job already started.
        An interruption (cancellation, a lost connection) stops this ticket's job only. Running
        past ``wait_s`` is not an interruption: the job is returned still running."""
        ticket = str(uuid4())
        dispatch = {"receipt": prediction, "ticket": ticket}
        try:
            try:
                response = await self.request("POST", "/ego/roboscript/dispatch", dispatch)
            except InfraError as exc:
                if exc.code != "not_ready":
                    raise
                # A lost reply may follow acceptance. The server resolves the
                # same ticket to its original job even if the job already ended.
                response = await self.request("POST", "/ego/roboscript/dispatch", dispatch)
            job = response.json()
            jid = job["id"]
            if job["receipt"] != prediction:
                raise InfraError("sim_fault", "Dispatch returned a different receipt")
            if jobs is not None:
                jobs.add(jid)
            done = await self.wait_job(jid, wait_s)
        except BaseException as interrupted:
            with anyio.CancelScope(shield=True):
                try:
                    await self.request("POST", "/ego/roboscript/cancel", {"ticket": ticket})
                except (InfraError, ToolError) as cleanup:
                    raise interrupted from cleanup
            raise
        if done["id"] != jid or done["receipt"] != prediction:
            raise InfraError("sim_fault", f"Unexpected completion for Steward job {jid}")
        return done

    @tool(kind="pure", tier="D", render=render_data)
    async def ego_summary(self, ctx: ToolContext) -> EgoResult:
        """Read objects and robot state estimated by Steward Ego."""
        response = await self.request("GET", "/ego/summary")
        return EgoResult(data=response.json())

    @tool(kind="pure", tier="D", render=render_data)
    async def ego_state(self, ctx: ToolContext) -> EgoResult:
        """Read the raw serialized Ego SceneState (entities, relations, layers, self)."""
        response = await self.request("GET", "/ego/state")
        return EgoResult(data=response.json())

    @tool(kind="pure", tier="D", render=render_data)
    async def ego_query(self, ctx: ToolContext, category: str | None = None, near: str | None = None,
                        radius: float | None = None) -> EgoResult:
        """List Ego objects by category, optionally within radius metres of another Ego object."""
        query = {k: v for k, v in (("category", category), ("near", near), ("radius", radius)) if v is not None}
        response = await self.request("GET", "/ego/query?" + urlencode(query))
        return EgoResult(data=response.json())

    @tool(kind="perception", tier="D", render=render_data)
    async def ego_observe(self, ctx: ToolContext) -> EgoResult:
        """Take one fresh look with the robot's cameras and update the Ego state; no motion."""
        response = await self.request("POST", "/ego/observe", {}, 60)
        return EgoResult(data=response.json())

    @tool(kind="perception", tier="D", render=render_data)
    async def ego_inspect(self, ctx: ToolContext, entity: str, px: int = 24) -> EgoResult:
        """Look closely at one Ego object: its measured extent, appearance and how far back to stand to see it."""
        response = await self.request("POST", "/ego/inspect", {"entity": entity, "px": px}, 60)
        return EgoResult(data=response.json())

    @tool(kind="perception", tier="D", render=render_frame)
    async def ego_rgbd(self, ctx: ToolContext) -> FrameResult:
        """Capture head RGB-D, measured encoders and gripper state at one sensor timestamp."""
        response = await self.request("GET", "/ego/roboscript/rgbd")
        with np.load(io.BytesIO(response.content), allow_pickle=False) as packet:
            info = json.loads(str(packet["metadata"]))
            rgb, depth = packet["rgb"], packet["depth"]
            h, w = depth.shape
            model = CameraModel(name=info["camera"], width=w, height=h,
                                K=packet["K"].tolist(), cam2world=packet["cam2world"].tolist())
            captured = await put_frame(ctx.blobs, model, rgb, depth)
        return FrameResult(capture=captured, metadata=info)

    @tool(kind="pure", tier="D", render=render_data)
    async def ego_predict(self, ctx: ToolContext, skill: PredictedSkill,
                          target: str | None = None, on: str | None = None,
                          x: float | None = None, y: float | None = None, yaw: float | None = None,
                          offset: list[float] | None = None, endOffset: list[float] | None = None,
                          at: list[float] | None = None,
                          flip: bool | None = None, roll: float | None = None,
                          clearance: float | None = None, distance: float | None = None,
                          arm: Literal["L", "R"] | None = None,
                          method: Literal["simple", "contact"] | None = None,
                          part: str | None = None, body: str | None = None,
                          screw: str | None = None, hole: str | None = None, heldHole: str | None = None,
                          alignTo: str | None = None, alignHoles: bool | None = None, drive: bool | None = None,
                          maxAttempts: int | None = None, turnOver: bool | None = None,
                          edgeKeep: float | None = None, aimTip: bool | None = None,
                          aimTipDepth: float | None = None) -> EgoResult:
        """Predict a skill before doing it; returns a receipt with risk, issues, blockers and the planned motion.

        navigate: x, y and optional yaw (radians) in odometry. pick: target, an Ego object id;
        optional flip. place: on, an Ego surface, open drawer or larger bowl, with optional
        offset [dx, dy] from its centre, yaw, roll, flip and clearance; or at: [x, y] on the
        floor; alignTo, hole, heldHole and alignHoles seat a part's screw holes on a mate;
        edgeKeep (metres, at least 0.03) keeps only the load's centre that far from the surface's
        edges, so a part may overhang the edge (needs the host's edgeKeep support). drive_screw:
        aimTip=true aims the stood driver's bit tip at the head (needs the host's aimTip support);
        aimTipDepth (metres, default 0.005) aims the tip that far into the head.
        open / close: target, a drawer; optional distance (metres along the handle axis).
        arm: ONLY for dual-arm robots; omit arm on single-arm robots.
        pour: on, a surface; the held object must be pourable.
        wipe: on, a table or counter, with axis-aligned offset [dx, dy] and endOffset [dx, dy]
        (stroke length 0.06 to 0.26 m) while holding a cloth.
        arm: optional 'L' or 'R' on a dual-arm body. method: optional 'simple' or 'contact'
        for seat_screw / drive_screw / fasten_onto.
        insert_screw_into_hole: a held screw, on the part with holes, optional hole, maxAttempts.
        drive_screw: target, a seated screw, with the driver held. seat_screw: part, body, hole.
        assemble_onto: part, body, optional hole/heldHole (placement only). fasten_onto: part,
        body, optional hole/heldHole, drive (default false: seat only). flip_assembly: body,
        turnOver. regrasp_upright: target, optional on. Read ego_screw_holes for hole ids.
        Steward's native ego_predict description is the full manual. Run a receipt within risk
        limits with ego_execute; a receipt runs once and expires. An infeasible receipt lists
        blockers and parking spots."""
        values = {"target": target, "on": on, "x": x, "y": y, "yaw": yaw, "offset": offset, "endOffset": endOffset,
                  "at": at, "flip": flip, "roll": roll, "clearance": clearance, "distance": distance,
                  "arm": arm, "method": method, "part": part, "body": body,
                  "screw": screw, "hole": hole, "heldHole": heldHole, "alignTo": alignTo,
                  "alignHoles": alignHoles, "drive": drive, "maxAttempts": maxAttempts, "turnOver": turnOver,
                  "edgeKeep": edgeKeep, "aimTip": aimTip, "aimTipDepth": aimTipDepth}
        if skill == "fasten_onto" and drive is None:
            values["drive"] = False
        params = {k: v for k, v in values.items() if v is not None}
        if yaw is not None and (not math.isfinite(float(yaw)) or abs(float(yaw)) > 2.0 * math.pi + 1e-6):
            raise ToolError(
                f"yaw must be a finite angle in radians (within [-2*pi, 2*pi]), got {yaw}; "
                "convert degrees with yaw * pi / 180 or call move_base with yaw_deg"
            )
        if skill == "navigate" and (x is None or y is None):
            raise ToolError("navigate needs x and y")
        if skill in ("pick", "open", "close", "drive_screw", "regrasp_upright") and not target and not screw:
            raise ToolError(f"{skill} needs a target")
        if skill == "pour" and not on:
            raise ToolError("pour needs on")
        if skill == "wipe" and (not on or offset is None or endOffset is None):
            raise ToolError("wipe needs on, offset and endOffset")
        if skill == "place" and not on and at is None:
            raise ToolError("place needs on or at")
        prediction = (await self.request("POST", "/ego/predict", {"skill": skill, "params": params}, 60)).json()
        ctx.state.setdefault("predictions", set()).add(prediction["id"])
        return EgoResult(data=prediction)

    @tool(kind="perception", tier="D", timeout_s=180, render=render_data)
    async def ego_screw_holes(self, ctx: ToolContext, entity: str) -> EgoResult:
        """Screw holes measured on one Ego object: ids, positions, axes and groups (refreshes the cameras)."""
        response = await self.request("POST", "/ego/screw-holes", {"entity": entity}, 150)
        return EgoResult(data=response.json())

    @tool(kind="pure", tier="D", render=render_data)
    async def ego_gripper_pose(self, ctx: ToolContext) -> EgoResult:
        """The working gripper's pose relative to the base and the cameras."""
        return EgoResult(data=(await self.request("GET", "/ego/gripper/pose")).json())

    @tool(kind="execution", tier="D", timeout_s=max(WAIT_S.values()) + 120, render=render_skill)
    async def ego_execute(self, ctx: ToolContext, rationale: Rationale, prediction: str) -> SkillReceipt:
        """Dispatch this episode's prediction once and wait for the Steward skill job.

        The receipt carries the job's state, message, postcondition and last log lines. A job
        still running after the skill's wait is returned with state running and keeps going:
        wait for it with ego_job before predicting the next action."""
        available = ctx.state.get("predictions", set())
        if prediction not in available:
            raise ToolError("Unknown or already dispatched prediction in this episode")
        available.remove(prediction)
        receipt = (await self.request("GET", "/ego/receipt?id=" + quote(prediction, safe=""))).json()
        wait_s = WAIT_S.get(receipt.get("skill"), DEFAULT_WAIT_S)
        done = await self.dispatch(prediction, wait_s, ctx.state.setdefault("jobs", set()))
        return receipt_of(done, prediction)

    @tool(kind="execution", tier="D", timeout_s=EXPLORE_WAIT_S + 120, render=render_skill)
    async def ego_explore(self, ctx: ToolContext, rationale: Rationale) -> SkillReceipt:
        """Look around in place to refresh the Ego state; rotation only, no receipt needed."""
        job = (await self.request("POST", "/ego/explore", {}, 130)).json()
        ctx.state.setdefault("jobs", set()).add(job["id"])
        try:
            done = await self.wait_job(job["id"], EXPLORE_WAIT_S)
        except BaseException:
            with anyio.CancelScope(shield=True):
                try:
                    await self.request("POST", "/skill/stop", {})
                except (InfraError, ToolError):
                    pass
            raise
        return receipt_of(done, job["receipt"])

    @tool(kind="pure", tier="D", timeout_s=360, render=render_data)
    async def ego_job(self, ctx: ToolContext, job: str, wait_s: float = 0.0) -> EgoResult:
        """Read a dispatched job of this episode; with wait_s (at most 300) wait for it to end first."""
        if job not in ctx.state.get("jobs", set()):
            raise ToolError("Unknown job in this episode")
        done = await self.wait_job(job, min(max(wait_s, 0.0), 300.0))
        return EgoResult(data=done)
