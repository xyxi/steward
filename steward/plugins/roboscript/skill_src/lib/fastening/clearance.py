"""Arm and driver clearance for an assumed 0.8 m reach, shaft sweep, and 0.9 m dock stand-off.

The arm corridor extends 0.05 m to either side. The shaft sweep test extends
0.12 m laterally and 0.04 m along the reach on either side of the fastener.
Uses math, SCREW, SkillError, _d, _finish, and _is.
Requires _sweep_hits for _safe_side.
"""


def _arm_hits(yaw, target, others):
    'Seated fasteners under the arm when it reaches along ``yaw`` to ``target`` (between robot and target).'
    rx, ry = math.cos(yaw), math.sin(yaw)
    hits = []
    for o in others:
        vx, vy = o["position"][0] - target[0], o["position"][1] - target[1]
        along, side = vx * rx + vy * ry, -vx * ry + vy * rx
        if -0.8 < along < -0.02 and abs(side) < 0.05:
            hits.append(o["id"])
    return hits


async def _safe_side(ego, receipt, screw, surface):
    """Keep a drive whose sideways roll clears every seated neighbour; else approach from another side."""
    summary = await ego.summary()
    others = [o for o in summary["objects"] if _is(o, SCREW) and o["id"] != screw["id"]
              and _d(o["position"], screw["position"]) < 0.3]
    yaw = (receipt.get("plan") or {}).get("yaw")
    if yaw is None:
        return receipt
    hits = _sweep_hits(float(yaw), screw, others)
    ego.log(f"drive dock yaw {math.degrees(float(yaw)):.0f} deg; arm/roll would hit {hits or 'nothing'}")
    if not hits:
        return receipt
    table = next((o for o in summary["objects"] if _is(o, surface)), None)
    base = math.radians(table.get("yawDeg") or 0.0) if table else 0.0
    me = [summary["self"]["x"], summary["self"]["y"]]
    sides = [base + k * math.pi / 2 for k in range(4)]
    safe = [a for a in sides if not _sweep_hits(a, screw, others)]
    # Prefer the side whose stand-off point is nearest the robot.
    safe.sort(key=lambda a: _d([screw["position"][0] - 0.9 * math.cos(a), screw["position"][1] - 0.9 * math.sin(a)], me))
    for a in safe[:2]:
        x, y = screw["position"][0] - 0.9 * math.cos(a), screw["position"][1] - 0.9 * math.sin(a)
        nav = await ego.predict("navigate", x=x, y=y, yaw=a)
        if not nav.get("withinRiskLimit"):
            continue
        try:
            await _finish(ego, nav)
        except SkillError:
            continue
        again = await ego.predict(LABELS["prim_turn_fastener"], target=screw["id"])
        y2 = (again.get("plan") or {}).get("yaw")
        h2 = _sweep_hits(float(y2), screw, others) if y2 is not None else []
        ego.log(f"drive re-plan from side {math.degrees(a):.0f} deg: dock {None if y2 is None else round(math.degrees(float(y2)))} "
                f"deg sweeps {h2 or 'nothing'} within={again.get('withinRiskLimit')}")
        if again.get("withinRiskLimit") and not h2:
            return again
    ego.log("drive: no clear side found; driving with the original plan")
    return await ego.predict(LABELS["prim_turn_fastener"], target=screw["id"])


def _sweep_hits(yaw, screw, others):
    """Seated fasteners the arm or the driver would hit when working on ``fastener`` from this dock heading.

    The arm reaches along ``yaw``, so it passes over everything between the robot and the fastener; the
    wrist roll then swings the driver shaft (about 9 cm each way) sideways to the reach."""
    rx, ry = math.cos(yaw), math.sin(yaw)
    lx, ly = -ry, rx
    hits = []
    for o in others:
        vx, vy = o["position"][0] - screw["position"][0], o["position"][1] - screw["position"][1]
        along, side = vx * rx + vy * ry, vx * lx + vy * ly
        under_arm = -0.8 < along < -0.02 and abs(side) < 0.05
        swept = abs(side) < 0.12 and abs(along) < 0.04
        if under_arm or swept:
            hits.append(o["id"])
    return hits
