"""P1 tasks: a Steward scenario, its layout variants and its World checks (tier P).

A task has ordered stages. A plan runs each stage's calls, then the case runner judges that stage
on the World State before the next stage starts. ``invariant`` runs on the World during the whole
case (for example: never two carried objects on one support). The checks read the World State and
are the driver's alone; a skill builder sees their verdict and detail, never the scenes of held-out
variants.
"""
from __future__ import annotations

import copy
import itertools
import math
import random
from dataclasses import dataclass, field
from typing import Callable

Check = Callable[["Judge"], tuple[bool, str]]


def world(host) -> tuple[dict, dict]:
    """World State and the console's reference boxes, as ``chores_baseline.truth`` reads them."""
    from steward.world.console import console_state

    return host.sim.world_state(), {g["id"]: g for g in console_state(host)["groundTruth"]}


def support_of(scene: dict) -> dict[str, dict]:
    return {r["a"]["entity"]: r["b"] for r in scene["relations"] if r["type"] == "supported-by"}


def category_of(scene: dict) -> dict[str, str]:
    return {e["id"]: e["category"]["value"] for e in scene["entities"]}


@dataclass
class Judge:
    """What a check sees: the host, and what ``prepare`` recorded before the plan ran."""

    host: object
    before: dict = field(default_factory=dict)

    def scene(self) -> tuple[dict, dict]:
        return world(self.host)


@dataclass(frozen=True)
class Task:
    id: str
    tier: int
    scenario: str
    text: str
    """The task as the scenario states it (what a session is asked to make true)."""
    build: Callable
    """``build(service, variant)``: publish assets, compose the (perturbed) scene, save the scenario."""
    stages: tuple[tuple[str, Check], ...]
    prepare: Callable[[object], dict] = lambda host: {}
    invariant: Callable[[Judge], str | None] | None = None
    """Returns a violation message, or None; checked about once a second."""
    speed: float = 4.0
    timeout_s: float = 1800.0
    phase: str = "phase0"
    env: dict = field(default_factory=dict)
    probe: Callable[[Judge], None] | None = None
    """Driver-side instrumentation, called about four times a second; it may record into
    ``judge.before["probe"]`` for the stage check's detail."""
    body: str = "steward-bot"
    """The embodiment the case's Ego Runtime drives (``steward.ego.bodies``): ``steward-bot`` or
    ``cobot-magic`` (the Cobot Magic twin, one Piper arm and the torso as its planar arm)."""
    robot: str = "w:robot-1"
    """The scenario's robot entity id."""
    perception_hz: float | None = None
    """Camera frames fused per world second at the RGB-D levels; None: the driver's default
    (``case.RGBD_PERCEPTION_HZ``). Precision tasks (holes, screws, mating) keep Steward's own 10."""
    rgbd_timeout_s: float | None = None
    """The case timeout at the RGB-D levels (phase1, phase1-sam) before ``case._timeout_factor``;
    None: ``timeout_s``. The phase0 levels always use ``timeout_s``."""


# Layout variants ---------------------------------------------------------------------------------

MOVABLE_JITTER_M = 0.03
ROBOT_JITTER_M = 0.15
ROBOT_JITTER_YAW = 0.3
# Robot bodies whose start pose a variant moves. The Cobot Magic scenes park the twin with its
# chassis front about 0.38 m short of the table's near edge, so the same jitter keeps it clear of
# the table (its swept corner at 0.3 rad still ends 0.15 m short) and of the room's walls.
ROBOT_ASSETS = ("steward-bot", "cobot-magic")


def perturb(spec: dict, variant: int, keep: tuple[str, ...] = ()) -> dict:
    """Variant 0 is the scenario as published. Others move each object resting on or in furniture
    by up to 3 cm (and turn it a little) and the robot's start by up to 15 cm and 0.3 rad."""
    if variant == 0:
        return spec
    rng = random.Random(10007 * variant + 17)
    out = copy.deepcopy(spec)
    for ent in out["entities"]:
        if ent["id"] in keep:
            continue
        if "offset" in ent and ("on" in ent or "in" in ent):
            ent["offset"] = [round(v + rng.uniform(-MOVABLE_JITTER_M, MOVABLE_JITTER_M), 4) for v in ent["offset"]]
            ent["yaw"] = round(ent.get("yaw", 0.0) + rng.uniform(-0.25, 0.25), 3)
        elif ent.get("asset") in ROBOT_ASSETS:
            at = ent["at"]
            ent["at"] = {"x": round(at["x"] + rng.uniform(-ROBOT_JITTER_M, ROBOT_JITTER_M), 3),
                         "y": round(at["y"] + rng.uniform(-ROBOT_JITTER_M, ROBOT_JITTER_M), 3),
                         "yaw": round(at.get("yaw", 0.0) + rng.uniform(-ROBOT_JITTER_YAW, ROBOT_JITTER_YAW), 3)}
    return out


def _recompose(service, spec_fn, variant: int, keep=()) -> None:
    for attempt in range(8):
        try:
            service.compose_scene(perturb(spec_fn(), variant + 1000 * attempt if variant else 0, keep))
            return
        except Exception:  # noqa: BLE001 - a jittered layout that does not validate: draw again
            if variant == 0 or attempt == 7:
                raise


def build_kitchen(spec_name: str):
    def build(service, variant: int) -> None:
        from steward.authoring import service as authoring

        authoring.build_default_kitchen(service)
        _recompose(service, getattr(authoring, spec_name), variant)
    return build


# Kitchen: the cup to the table ----------------------------------------------------------------

def check_cup_on_table(judge: Judge) -> tuple[bool, str]:
    scene, _ = judge.scene()
    on = support_of(scene).get("w:cup-1", {}).get("entity")
    return on == "w:table-1", f"cup-1 rests on {on}"


# Shuttle: one full rotation table -> cabinet -> sideboard -> table ------------------------------

SHUTTLE_SUPPORTS = ("w:table-1", "w:cabinet-1", "w:sideboard-1")
SHUTTLE_ITEMS = ("w:cup-1", "w:bowl-1")


def shuttle_invariant(judge: Judge) -> str | None:
    scene, _ = judge.scene()
    support = support_of(scene)
    counts: dict[str, list[str]] = {}
    for item in SHUTTLE_ITEMS:
        on = support.get(item, {}).get("entity")
        if on in SHUTTLE_SUPPORTS:
            counts.setdefault(on, []).append(item)
    stacked = {s: v for s, v in counts.items() if len(v) > 1}
    return f"two carried objects on {list(stacked)}" if stacked else None


def shuttle_after(moves: int) -> Check:
    """After ``moves`` rotation moves from cup@table, bowl@cabinet, sideboard free."""
    cycle = list(SHUTTLE_SUPPORTS)
    where = {"w:cup-1": 0, "w:bowl-1": 1}
    for _ in range(moves):
        occupied = set(where.values())
        mover = next(i for i in SHUTTLE_ITEMS if (where[i] + 1) % 3 not in occupied)
        where[mover] = (where[mover] + 1) % 3
    want = {i: cycle[s] for i, s in where.items()}

    def check(judge: Judge) -> tuple[bool, str]:
        scene, _ = judge.scene()
        support = support_of(scene)
        got = {i: support.get(i, {}).get("entity") for i in SHUTTLE_ITEMS}
        bad = judge.before.get("violations", [])
        ok = got == want and not bad
        return ok, f"after {moves} moves: {got}, want {want}" + (f"; violations: {bad[:3]}" if bad else "")
    return check


# Chores: table row, sideboard nesting, drawer swap -----------------------------------------------

def _chores(name: str) -> Check:
    def check(judge: Judge) -> tuple[bool, str]:
        from steward.world import chores_check

        scene, boxes = judge.scene()
        if name == "table":
            return chores_check.check_table(scene, boxes)
        if name == "sideboard":
            return chores_check.check_sideboard(scene, boxes)
        return chores_check.check_swap(judge.before["drawers"], scene)
    return check


def chores_prepare(host) -> dict:
    from steward.world.chores_check import drawer_contents

    scene, _ = world(host)
    return {"drawers": {k: sorted(v) for k, v in drawer_contents(scene).items()}}


def _chores_swap(judge: Judge) -> tuple[bool, str]:
    from steward.world import chores_check

    scene, _ = judge.scene()
    before = {k: set(v) for k, v in judge.before["drawers"].items()}
    return chores_check.check_swap(before, scene)


# Screw board and toy assembly: the scenarios' relative-pose goals --------------------------------

def goal_check(goal_fn: str, need: int | None = None) -> Check:
    def check(judge: Judge) -> tuple[bool, str]:
        from steward.authoring import service as authoring
        from steward.world.goals import evaluate

        scene, _ = judge.scene()
        poses = {e["id"]: e["pose"]["value"] for e in scene["entities"]}
        goal = getattr(authoring, goal_fn)()
        result = evaluate(goal, lambda eid: poses[eid])
        done = result.get("satisfied", 0)
        total = result.get("total", 0)
        ok = bool(result.get("complete")) if need is None else done >= need
        version = result.get("judgeVersion")
        if version:
            # A goal that carries a judge version: name the version in the stage detail and keep what an
            # offline re-judge needs. The record goes to verdict.json (``before.judge``), not to the
            # stage ack the actor reads.
            judge.before.setdefault("judge", []).append({
                "goal": goal_fn, "judgeVersion": version, "ok": ok, "satisfied": done, "total": total,
                "errors": result.get("errors"),
                **({"matching": result["matching"], "judgeRules": result.get("judgeRules")}
                   if "matching" in result else {}),  # which screw each hole got
                "finalPoses": {eid: poses[eid] for eid in goal.get("entities", []) if eid in poses}})
            match = f"; match {result['matching']}" if "matching" in result else ""
            return ok, (f"[judge {version}] {done}/{total} constraints satisfied{match}; "
                        f"errors {result.get('errors')}")
        return ok, f"{done}/{total} constraints satisfied; errors {str(result.get('errors'))[:300]}"
    return check


def fastening_diagnosis(sim, limit: int = 6) -> str:
    """Why each unwelded screw near a holed part does not mate. For every screw not yet fastened,
    take the hole entry nearest its tip as the upper hole and the nearest entry on another
    entity as the lower hole, then evaluate every condition of ``fasteners.mating`` and list
    the ones that fail, with their numbers. This is driver-side feedback for builder sessions
    (part of the verdict detail); actors never see it."""
    try:
        import numpy as np
        from steward.scene.fasteners import STATE_KEY, FastenConfig

        cfg = FastenConfig.from_env()
        fastening = sim._fastening
        holes = [f.at(fastening.pose(f)) for f in fastening.inventory["screw-hole"]]
        out = []
        for feature in fastening.inventory["screw"]:
            if STATE_KEY in sim.template.entity(feature.entity).state_vars:
                continue
            screw = feature.at(fastening.pose(feature))
            near = sorted(holes, key=lambda h: float(np.linalg.norm(h["entry"] - screw["tip"])))
            if not near or float(np.linalg.norm(near[0]["entry"] - screw["tip"])) > 0.05:
                continue
            upper = near[0]
            lowers = sorted((h for h in holes if h["entity"] not in (upper["entity"], screw["entity"])),
                            key=lambda h: float(np.linalg.norm(h["entry"] - upper["entry"])))
            if not lowers:
                continue
            lower = lowers[0]
            axis = upper["axis"]
            delta = upper["entry"] - lower["entry"]
            axial = float(delta @ axis)
            radial = float(np.linalg.norm(delta - axial * axis))
            length = float((screw["seat"] - screw["tip"]) @ screw["axis"])
            tip = screw["tip"] - upper["entry"]
            along = float(tip @ axis)
            tip_rad = float(np.linalg.norm(tip - along * axis))
            ang_l = math.degrees(math.acos(float(np.clip(axis @ lower["axis"], -1, 1))))
            ang_s = math.degrees(math.acos(float(np.clip(axis @ screw["axis"], -1, 1))))
            fails = []
            if ang_l > math.degrees(cfg.angle) or ang_s > math.degrees(cfg.angle):
                fails.append(f"axes holes {ang_l:.0f}° screw {ang_s:.0f}° (max {math.degrees(cfg.angle):.0f}°)")
            if radial > cfg.radial:
                fails.append(f"hole entries {radial * 1e3:.0f} mm apart sideways (max {cfg.radial * 1e3:.0f})")
            if upper["depth"] <= 0 or abs(axial - upper["depth"]) > cfg.gap:
                fails.append(f"stack gap {(axial - upper['depth']) * 1e3:+.1f} mm (max ±{cfg.gap * 1e3:.0f}; "
                             f"parts not flush)")
            if length < axial + cfg.engagement:
                fails.append(f"screw short by {(axial + cfg.engagement - length) * 1e3:.1f} mm")
            if tip_rad > cfg.radial or abs(along) > cfg.gap:
                fails.append(f"tip {tip_rad * 1e3:.0f} mm off / {along * 1e3:+.0f} mm along the upper entry")
            where = f"{upper['entity'].removeprefix('w:')}/{upper['key'][2]}->{lower['entity'].removeprefix('w:')}/{lower['key'][2]}"
            out.append(f"{feature.entity.removeprefix('w:')} at {where}: "
                       + ("; ".join(fails) if fails else "geometry mates (not driven long enough, or held)"))
        return " || ".join(out[:limit])
    except Exception as exc:  # noqa: BLE001 - diagnosis is advisory
        return f"(diagnosis unavailable: {type(exc).__name__}: {exc})"


def fastening_probe(judge: Judge) -> None:
    """Track, for every unwelded screw, the closest the held driver's bit came to its head and
    the bit-to-screw axis angle at that moment. It also records whether the screw then mated with
    a hole pair, so a verdict can tell "the driver never reached the head" from "the geometry did
    not mate while driving"."""
    try:
        import numpy as np
        from steward.scene.fasteners import STATE_KEY, FastenConfig, mating

        sim = judge.host.sim
        fastening = sim._fastening
        cfg = FastenConfig.from_env()
        held = {g.attached for rs in sim.robots.values() for g in rs.grippers.values() if g.attached and g.closed}
        drivers = [f.at(fastening.pose(f)) for f in fastening.inventory["powered-driver"] if f.entity in held]
        if not drivers:
            return
        holes = [f.at(fastening.pose(f)) for f in fastening.inventory["screw-hole"]]
        best = judge.before.setdefault("probe", {})
        for feature in fastening.inventory["screw"]:
            if feature.entity in held or STATE_KEY in sim.template.entity(feature.entity).state_vars:
                continue
            screw = feature.at(fastening.pose(feature))
            for driver in drivers:
                dist = float(np.linalg.norm(driver["tip"] - screw["head"]))
                if dist > 0.10:
                    continue
                anti = math.degrees(math.acos(float(np.clip(-(driver["axis"] @ screw["axis"]), -1, 1))))
                row = best.get(feature.entity)
                if row is not None and row["tipToHeadMm"] <= dist * 1e3:
                    continue
                mates = any(mating(u, l, screw, cfg) for u in holes for l in holes if u is not l
                            and float(np.linalg.norm(u["entry"] - screw["tip"])) < 0.05)
                best[feature.entity] = {"tipToHeadMm": round(dist * 1e3, 1), "antiParallelDeg": round(anti, 1),
                                        "matingThen": mates, "t": round(float(sim.time), 1)}
    except Exception as exc:  # noqa: BLE001 - instrumentation is advisory
        judge.before.setdefault("probe_errors", []).append(f"{type(exc).__name__}: {exc}"[:200])


def toy_assembled(judge: Judge) -> tuple[bool, str]:
    """The toy assembly as the manual builds it.

    The scenario's own goal cannot be met. ``toy_assembly_goal`` gates every constraint on
    ``upright``, meaning both entities' +z is within 20° of world up. A wheel screwed to the car
    body has its +z (the axle) horizontal, and the gear on the flipped-back fuselage faces down;
    ``scripts/fasten_story.py`` already reports this as an expected manual/goal conflict. So this
    check keeps the goal's part offsets and tolerance and asks for what the manual asks:

    - Each body (fuselage, car body) is upright.
    - Each part lies at the goal's [dx, dy] in its body's frame within the goal's position
      tolerance.
    - Each part is joined to its body by screw welds (driven screws). The part's weld component
      contains the body directly or through the body's own parts. Another part of the same
      category is not a path to the body.

    The parts' own uprightness and heading are not judged.
    """
    from steward.authoring import service as authoring
    from steward.math3d import pose_compose, pose_inverse, quat_rotate
    from steward.scene.fasteners import active_welds, component
    from steward.world.goals import evaluate

    goal = authoring.toy_assembly_goal()
    tol = float(goal.get("tolerance", {}).get("positionM", 0.04))
    scene, _ = judge.scene()
    poses = {e["id"]: e["pose"]["value"] for e in scene["entities"]}
    welds = active_welds(judge.host.sim.template)
    upstream = evaluate(goal, lambda eid: poses[eid])
    category = {e["id"]: (e.get("category") or {}).get("value") for e in scene["entities"]}

    def reaches_body(part_id, body_id):
        """The weld component contains the body directly or through the body's own parts.

        Another part of the same category is not a path. When the weld table is absent, the
        scene component is used. An empty weld table fastens nothing.
        """
        if welds is None:
            return body_id in component(part_id, welds)
        if not welds:
            return False
        part_kind = category.get(part_id)
        seen = {part_id}
        pending = [part_id]
        while pending:
            current = pending.pop()
            for pair in welds:
                if not (isinstance(pair, tuple) and len(pair) == 2 and current in pair):
                    continue
                other = pair[0] if pair[1] == current else pair[1]
                if other in seen:
                    continue
                if other != body_id and part_kind and category.get(other) == part_kind:
                    continue
                if other == body_id:
                    return True
                seen.add(other)
                pending.append(other)
        return False

    def check(body_id, part_id, offset):
        body, part = poses[body_id], poses[part_id]
        rel = pose_compose(pose_inverse(body), part)
        err = math.hypot(rel["p"][0] - offset[0], rel["p"][1] - offset[1])
        upright = quat_rotate(body["q"], [0.0, 0.0, 1.0])[2] > math.cos(math.radians(20.0))
        fastened = reaches_body(part_id, body_id)
        return upright and err <= tol and fastened, err, upright, fastened

    # The job says identical parts may go to any free matching site. Parts of one category on one body
    # are therefore matched one-to-one to that body's goal offsets, choosing the matching with the most
    # mounted parts and then the least summed error. Each part-site check is computed once.
    groups: dict[tuple, list] = {}
    for c in goal["constraints"]:
        groups.setdefault((c["a"], category.get(c["b"]) or c["b"]), []).append(c)
    table = {}
    for (body_id, _kind), cs in groups.items():
        part_ids = [c["b"] for c in cs]
        for part_id in part_ids:
            for site in cs:
                key = (body_id, part_id, tuple(site["offset"]))
                if key not in table:
                    table[key] = check(body_id, part_id, site["offset"])
    good, rows = 0, []
    for (body_id, _kind), cs in groups.items():
        parts = [c["b"] for c in cs]
        best = None
        for order in itertools.permutations(range(len(cs))):
            checks = [table[(body_id, parts[i], tuple(cs[order[i]]["offset"]))] for i in range(len(cs))]
            key = (sum(ch[0] for ch in checks), -sum(ch[1] for ch in checks))
            if best is None or key > best[0]:
                best = (key, order, checks)
        _key, order, checks = best
        for i, (ok, err, upright, fastened) in enumerate(checks):
            good += ok
            site = cs[order[i]]["b"]
            at = "" if site == parts[i] else f", at {site.removeprefix('w:')}'s site"
            rows.append(f"{parts[i].removeprefix('w:')}: {'ok' if ok else 'no'} (err {err:.3f} m{at}, "
                        f"{'fastened' if fastened else 'loose'}{'' if upright else ', body not upright'})")
    total = len(goal["constraints"])
    diag = fastening_diagnosis(judge.host.sim)
    probe = judge.before.get("probe") or {}
    drives = "; ".join(f"{k.removeprefix('w:')}: bit {v['tipToHeadMm']} mm from head (max 15), "
                       f"{v['antiParallelDeg']}° off anti-parallel (max 25), mating then={v['matingThen']}"
                       for k, v in sorted(probe.items()))
    return good == total, (f"[judge toy-matchfree-2026-12-09] {good}/{total} parts mounted: " + "; ".join(rows)
                           + (f" | unwelded screws: {diag}" if diag else "")
                           + (f" | closest driver approach: {drives}" if drives else "")
                           + f" | scenario goal (unsatisfiable upright gate): {upstream['satisfied']}/{upstream['total']}")


def build_named(builder: str, spec_name: str):
    def build(service, variant: int) -> None:
        from steward.authoring import service as authoring

        getattr(authoring, builder)(service)
        _recompose(service, getattr(authoring, spec_name), variant)
    return build


TASKS: dict[str, Task] = {}


def _add(task: Task) -> None:
    TASKS[task.id] = task


_add(Task("kitchen-cup", 1, "phase0-kitchen", "把杯子放到桌上。", build_kitchen("kitchen_spec"),
          (("cup-on-table", check_cup_on_table),), timeout_s=900))


def _shuttle_prepare(host) -> dict:
    return {"violations": []}


_add(Task("shuttle-cycle", 1, "phase0-shuttle",
          "反复在餐桌、柜子和餐边柜之间搬运物品，循环进行：物品按「餐桌 → 柜子 → 餐边柜 → 餐桌」的顺序轮转，"
          "每次把下一站空着的那件物品搬过去，任何时候都不要在同一件家具上堆放两件被搬运的物品。"
          "开始时杯子在餐桌上，碗在柜子上，餐边柜是空的。"
          "（P1 用例：完成一整轮，共 3 次搬运。）",
          build_kitchen("shuttle_spec"), (("three-moves", shuttle_after(3)),),
          prepare=_shuttle_prepare, invariant=shuttle_invariant, timeout_s=1800))

_add(Task("chores", 1, "phase0-chores",
          "餐桌上的三个颜色、大小不同的碗、一个透明高脚酒杯和一个黑色咖啡杯：先在餐桌上按测得的底面积从小到大的顺序排成一排；"
          "再搬到餐边柜台面上，能叠的碗叠起来，整齐摆放；然后把餐边柜抽屉里的东西和柜子抽屉里的东西对调，对调时临时先放在餐桌上。"
          "叠放按测得的开口宽度从大到小，宽度相同再看底面积。"
          "（P1 用例：三个阶段各做一次，不循环。）",
          build_kitchen("chores_spec"),
          (("table", _chores("table")), ("sideboard", _chores("sideboard")), ("swap", _chores_swap)),
          # rgbd_timeout_s: at phase1 the World runs slower than real time. A run that reached the swap took
          # up to 2602 s for the first two stages and 3980 s for the swap, and runs were cut off at 5400 s right
          # after the swap recipe had finished. On a loaded machine passing DeepSeek runs take 4400-5800 s, and
          # some were cut off at a 7200 s actor wall clock in the swap with table and sideboard done, so it is
          # 10800 s, the same as toy-assembly's case timeout.
          prepare=chores_prepare, speed=6.0, timeout_s=5400, rgbd_timeout_s=10800))

_add(Task("screw-board", 2, "screw-board",
          "桌上有一块四孔螺丝板、四颗螺丝和一把电动螺丝刀：把四颗螺丝逐一尖头朝下插进板上的四个孔，"
          "并用螺丝刀拧紧；拧紧一颗再处理下一颗。"
          "四颗螺丝可以互相替换，任一颗空闲螺丝进入任一空孔。",
          build_named("build_screw_board", "screw_board_spec"),
          (("screws-seated", goal_check("screw_board_goal")),),
          speed=4.0, timeout_s=7200, perception_hz=10.0,
          # Opt-in Steward flags (on the `steward` branch of this repository); the phase1 result was
          # measured with all of them:
          # STEWARD_HELD_SCREW_LENGTH_FIX: a held 66 mm board screw keeps its measured length; with the
          #   22 mm catalogue length the RGB-D insert released 2.7 cm low and the screw sprang off.
          # STEWARD_SMALL_PARTS_APART_FIX: neighbouring screws are not fused into one track.
          # STEWARD_SEG_NOMSAA_FIX: MSAA edge blending no longer elongates the wide camera's masks.
          # STEWARD_TOOL_APART_FIX: the driver and a screw beside it stay separate tracks.
          # STEWARD_HANDOFF_PIXELS_FIX: a 2 cm screw is not handed to the wide camera at a few pixels.
          # STEWARD_BOARD_TRACK_FIX: the board keeps its id and is not folded into a seated screw or a
          #   parked driver.
          # STEWARD_RELEASE_SPAN_FIX: a released screw forgets the span of its pick spot.
          # STEWARD_RGBD_SEAT_FIX: an RGB-D view of a resting small part is its raw view (seat checks).
          # STEWARD_BOARD_BOX_FIX: one fused view cannot cut an established board's box (holes 5 cm off).
          # STEWARD_RGBD_TIP_FIX: two upright RGB-D views confirm a resting screw's tip (drive_screw).
          env={"STEWARD_FASTEN_MODE": "driver", "STEWARD_HELD_SCREW_LENGTH_FIX": "1",
               "STEWARD_SMALL_PARTS_APART_FIX": "1", "STEWARD_SEG_NOMSAA_FIX": "1", "STEWARD_TOOL_APART_FIX": "1",
               "STEWARD_HANDOFF_PIXELS_FIX": "1", "STEWARD_BOARD_TRACK_FIX": "1", "STEWARD_RELEASE_SPAN_FIX": "1",
               "STEWARD_RGBD_SEAT_FIX": "1", "STEWARD_BOARD_BOX_FIX": "1", "STEWARD_RGBD_TIP_FIX": "1"}))

_add(Task("toy-assembly", 2, "toy-assembly",
          "两张桌子上各有一套拆开的玩具（飞机：机身、机翼、起落架；汽车：车身和四个轮子）以及说明书和成品图："
          "按说明书把两套玩具装好（零件按成品图的相对位置装到主体上）。"
          "说明书按顺序列出零件、角色、配合组和装配步骤；相同的零件可以装到任一空闲的匹配位置。",
          build_named("build_toy_assembly", "toy_assembly_spec"),
          (("assembled", toy_assembled),),
          # rgbd_timeout_s: at phase1 (10 Hz, wall/world about 45x) one full run of both toys takes about
          # 1400-1500 s of World time, 62000-85000 s wall at 44-57x, so the case gets 80000 s.
          speed=4.0, timeout_s=10800, rgbd_timeout_s=20000, env={"STEWARD_FASTEN_MODE": "driver",
          # MuJoCo noslip iterations: stops loose parts creeping on a laid body (an existing Steward knob).
          "STEWARD_NOSLIP": "10",
          # World grasps a part whose posts sit in another part's holes (they support each other).
          "STEWARD_MUTUAL_SUPPORT_FIX": "1",
          # The flags below are opt-in Steward flags (on the `steward` branch of this repository).
          # A drive reports a weld only when the head sank; a tip-down toy-screw insert releases just
          # above the hole entry; a held part's record ignores its own grip box; records follow a
          # 5-view median.
          "STEWARD_HONEST_WELD_FIX": "1", "STEWARD_INSERT_HEIGHT_FIX": "1",
          "STEWARD_HELD_RECORD_SIZE_FIX": "1", "STEWARD_REFRESH_MEDIAN_FIX": "1",
          # A fuselage's screw-hole normals follow its observed tilt (fin props it ~10 deg).
          "STEWARD_BODY_TILT_FIX": "1",
          # A car-body place roll turns it about its length (docks along it, receipts say
          # which roll ends upright; keepUpright skips the side-hole auto-tip).
          "STEWARD_CAR_ROLL_AXIS_FIX": "1",
          # A flip refused without moving the body (looseOnBody, grasp missed) keeps the
          # body's record and id; a moved body's record is rebuilt from the live track, not re-frozen.
          "STEWARD_FLIP_REFUSE_KEEP_FIX": "1",
          # A screw whose centre is inside a holed body's box (a welded wing screw under the
          # belly-up fuselage) is never picked or listed as loose; picking it carried the whole fuselage.
          "STEWARD_EMBEDDED_SCREW_FIX": "1",
          # A pick that lifts the holed body with the part records the part fastened.
          "STEWARD_CARRIED_BODY_FIX": "1",
          # A hole that does not open upward ranks last in the seat check / nearest-hole lookup
          # (the car on its side: down-facing wheel_0 and up-facing wheel_1 share an xy).
          "STEWARD_HOLE_FACING_FIX": "1",
          # A car_wheel going onto an inferred body is released 3 mm above the hole (the box top
          # already holds the axle boss; post-flip wheels fell 2 cm and landed 5-15 mm off).
          "STEWARD_HUB_RELEASE_FIX": "1",
          # A plain pick of an object with another object resting on it is refused (the gripper only takes
          # the top of a stack; otherwise a car-body grasp misses when parts were set down on the car).
          "STEWARD_PICK_STACK_TOP_FIX": "1",
          # The stack-top check ignores parts already fastened (a welded wheel on the car body).
          "STEWARD_STACK_TOP_FASTENED_FIX": "1",
          # A held object's planning box is clamped to 2x its prototype + 0.1 m (otherwise a held screw
          # could be planned >2 m wide and every put-down was refused).
          "STEWARD_BLOATED_HELD_FIX": "1"},
          probe=fastening_probe, perception_hz=10.0))


# Cobot Magic missions (Steward's ``steward cobot --task``): the twin's four scenes ----------------
# Steward solves these only with in-process scripted missions (``steward.ego.cobot_runtime``);
# here the twin runs the shared Ego Runtime (``steward ego --body cobot-magic``) and the checks
# are the success conditions Steward's own tests assert on the World State.

COBOT = {"body": "cobot-magic", "robot": "w:cobot-1"}


def _rests_on(item: str, support: str) -> Check:
    def check(judge: Judge) -> tuple[bool, str]:
        scene, _ = judge.scene()
        on = support_of(scene).get(item, {}).get("entity")
        return on == support, f"{item.removeprefix('w:')} rests on {on}, want {support}"
    return check


def check_cobot_nest(judge: Judge) -> tuple[bool, str]:
    """The three bowls stacked by size, largest on the table (as ``test_cobot_kitchen`` asserts),
    and the wine glass and the mug still on the table."""
    scene, _ = judge.scene()
    support = support_of(scene)
    want = {"w:bowl-red": "w:table-1", "w:bowl-green": "w:bowl-red", "w:bowl-blue": "w:bowl-green",
            "w:wine-glass": "w:table-1", "w:mug": "w:table-1"}
    got = {k: support.get(k, {}).get("entity") for k in want}
    bad = [f"{k.removeprefix('w:')} on {got[k]}, want {v}" for k, v in want.items() if got[k] != v]
    return not bad, "; ".join(bad) or "red > green > blue nested on the table; glass and mug on the table"


_add(Task("cobot-bowl-on-plate", 1, "cobot-table", "把碗搬到盘子上；一次只用一个夹爪，搬完再回到停放姿态。",
          build_named("build_cobot_workstation", "cobot_spec"),
          (("bowl-on-plate", _rests_on("w:bowl-1", "w:plate-1")),), timeout_s=1800, env={"STEWARD_PLATE_EDGE_FIX": "1"}, **COBOT))

_add(Task("cobot-nest-bowls", 1, "cobot-kitchen",
          "把桌上三个颜色不同的碗按大小叠起来；高脚杯和咖啡杯留在桌上。"
          "叠放按测得的开口宽度从大到小，宽度相同再看底面积。",
          build_named("build_cobot_kitchen", "cobot_kitchen_spec"),
          (("nested", check_cobot_nest),), timeout_s=3600, env={"STEWARD_PLATE_EDGE_FIX": "1"}, **COBOT))

_add(Task("cobot-carry-to-counter", 1, "cobot-errand",
          "把桌上的碗搬到对面的台面上：自己开过去，到了再把升降柱升起来。",
          build_named("build_cobot_errand", "cobot_errand_spec"),
          (("bowl-on-counter", _rests_on("w:bowl-1", "w:counter-1")),), timeout_s=2400,
          # Opt-in Steward flags for a top higher than the twin's carry/stow height: raise a held load
          # to the release height before docking (else the bowl is driven into the counter's front),
          # and back off before lowering to stow after the release (else the gripper comes down on
          # the bowl it just set down and knocks it off the counter).
          env={"STEWARD_PLACE_RAISE_FIRST": "1", "STEWARD_PLACE_EXIT_CLEAR": "1"}, **COBOT))

_add(Task("cobot-drive-screws", 2, "cobot-screw-board",
          "桌上有一块四孔螺丝板、四根螺丝和一把电动螺丝刀：把四根螺丝逐一尖头朝下插进板上的四个孔，"
          "并用螺丝刀拧紧；拧紧一颗再处理下一颗。每根螺丝有指定的孔（面向桌子看）：离板最近的第 1 根进"
          "远端左孔，第 2 根进远端右孔，第 3 根进近端左孔，最远的第 4 根进近端右孔；放进孔时螺丝绕竖轴的"
          "朝向不要比原来转过 45° 以上。",
          build_named("build_cobot_screw_board", "cobot_screw_board_spec"),
          (("screws-seated", goal_check("screw_board_goal")),),
          # Opt-in Steward flags (on the `steward` branch of this repository):
          # STEWARD_DRIVE_PITCHED: the one-arm Piper cannot roll a laterally held driver bit-down with the
          # tool pointing down; it tilts the tool ~72 deg forward and rolls -90 deg.
          # STEWARD_SCREW_MERGE_FIX / STEWARD_SMALL_PARTS_APART_FIX: the four screws keep four Ego tracks
          # (a merged track can rename a seated screw mid-recipe, which then reads as lost).
          # STEWARD_HANDOFF_PIXELS_FIX: at the RGB-D levels the head camera handed every 2 cm screw to the
          # wide near camera, which images it with a few pixels (under a region's min_points), so the
          # screws never got an Ego track; task-local on purpose.
          # STEWARD_BOARD_TRACK_FIX: keep the RGB-D board track separate from a screw seated in it.
          # STEWARD_HELD_TOOL_BOX_FIX: size the held driver along its heading, not the world axes, so
          # the park check uses the correct edge clearance when the driver is re-taken at dock 0.
          # STEWARD_RGBD_SEAT_FIX: use a fresh raw view of a resting part to verify its seat after motion.
          # STEWARD_RELEASE_SPAN_FIX: discard the pick-site span on release so the seat is checked at
          # the new position.
          # STEWARD_BOARD_BOX_FIX: keep a single fused view from shrinking the board box and shifting
          # the estimated hole positions away from the seated screws.
          # STEWARD_RGBD_TIP_FIX: confirm the tip of a resting screw in RGB-D so drive_screw can run.
          # STEWARD_BOARD_LATCH_FIX: retain the board track when its label changes to chair or plate,
          # rather than replacing it with a partial box that ends at the far holes.
          speed=4.0, timeout_s=7200, env={"STEWARD_FASTEN_MODE": "driver", "STEWARD_DRIVE_PITCHED": "1",
                                          "STEWARD_SCREW_MERGE_FIX": "1", "STEWARD_SMALL_PARTS_APART_FIX": "1",
                                          "STEWARD_HANDOFF_PIXELS_FIX": "1", "STEWARD_BOARD_TRACK_FIX": "1",
                                          "STEWARD_HELD_TOOL_BOX_FIX": "1", "STEWARD_RGBD_SEAT_FIX": "1",
                                          "STEWARD_RELEASE_SPAN_FIX": "1", "STEWARD_BOARD_BOX_FIX": "1",
                                          "STEWARD_RGBD_TIP_FIX": "1", "STEWARD_BOARD_LATCH_FIX": "1"},
          perception_hz=10.0, **COBOT))
