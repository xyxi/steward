"""Release the held track. Requires math and SkillError. Reach, edge and spread keep the deployed searches."""


class TransportBoxed(SkillError):
    """Every approach was refused for want of a path."""


def transport_local_offset(support, point, places=3):
    """Support-local offset of a map point, rounded like the deployed release."""
    yaw = math.radians(support.get("yawDeg") or 0.0)
    dx = point[0] - support["position"][0]
    dy = point[1] - support["position"][1]
    return [round(math.cos(yaw) * dx + math.sin(yaw) * dy, places),
            round(-math.sin(yaw) * dx + math.cos(yaw) * dy, places)]


def transport_edge_yaw(support, me, held_yaw):
    """Heading of the support edge nearest the robot, the direction closest to held_yaw."""
    yaw = math.radians(support.get("yawDeg") or 0.0)
    sx, sy = (support.get("sizeM") or [1.0, 1.0])[:2]
    dx, dy = me[0] - support["position"][0], me[1] - support["position"][1]
    lx = math.cos(yaw) * dx + math.sin(yaw) * dy
    ly = -math.sin(yaw) * dx + math.cos(yaw) * dy
    edge = yaw if abs(ly) / max(sy / 2, 1e-3) >= abs(lx) / max(sx / 2, 1e-3) else yaw + math.pi / 2
    first, second = transport_wrap(edge), transport_wrap(edge + math.pi)
    if abs(transport_wrap(first - held_yaw)) <= abs(transport_wrap(second - held_yaw)):
        return first
    return second


def transport_reach_spots(support, me, blocked, prefer=None):
    """World spots the arm reaches from outside the support, best first."""
    depths = (0.30, 0.38, 0.22)
    end = 0.14
    step = 0.08
    yaw = math.radians(support.get("yawDeg") or 0.0)
    size = support.get("sizeM") or [1.0, 1.0]
    hx, hy = float(size[0]) / 2, float(size[1]) / 2
    cx, cy = support["position"][:2]
    c, s = math.cos(yaw), math.sin(yaw)
    lx = c * (me[0] - cx) + s * (me[1] - cy)
    ly = -s * (me[0] - cx) + c * (me[1] - cy)
    sides = sorted((((-1, 0), -lx - hx), ((1, 0), lx - hx), ((0, -1), -ly - hy), ((0, 1), ly - hy)),
                   key=lambda item: -item[1])
    ref = prefer or me
    out = []
    for (nx, ny), _ in sides[:2]:
        across, along = (hx, hy) if nx else (hy, hx)
        count = int(max(0.0, 2 * along - 2 * end) / step + 1e-9)
        ticks = [-along + end + step * i for i in range(count + 1)] if along >= end else []
        rows = []
        for depth in depths:
            if 2 * across - depth < end:
                continue
            row = []
            for tick in ticks:
                px, py = (nx * (across - depth), tick) if nx else (tick, ny * (across - depth))
                world = (cx + c * px - s * py, cy + s * px + c * py)
                if all(transport_distance(world, block[0]) >= block[1] for block in blocked):
                    row.append(world)
            row.sort(key=lambda world: transport_distance(world, ref))
            rows.append(row)
        for index in range(max((len(row) for row in rows), default=0)):
            out += [row[index] for row in rows if index < len(row)]
    return out


def transport_place_kwargs(offset, yaw, edge_keep, roll, align=False):
    extra = {}
    if offset is not None:
        extra["offset"] = offset
        if edge_keep is not None:
            extra["edgeKeep"] = edge_keep
    if yaw is not None:
        extra["yaw"] = round(yaw, 3)
    if roll is not None:
        extra["roll"] = float(roll)
    if align:
        extra["alignHoles"] = False
    return extra


async def transport_place_reach(ego, summary, support, *, at=None, yaw=None, edge_keep=None, roll=None,
                                avoid=(), keep_away=0.1, keep_out=(), use_edge_yaw=False, clearance=None,
                                time_budget_s=None, started_t=None, predict_limit=None):
    """Reach-strip release. The point asked for, then four reachable spots, then the host free spot.

    A caller exclusion zone is never a release: the asked-for point is skipped, and a predicted
    spot inside a zone is refused. A set time budget is read again before each place prediction.
    """
    def spot_excluded(spot):
        """True when a map point lies inside a caller exclusion zone."""
        if not spot or len(spot) < 2:
            return False
        if any(transport_distance(spot, point) < float(keep_away) for point in avoid):
            return True
        return any(
            len(circle) >= 3 and transport_distance(spot, circle[:2]) < float(circle[2])
            for circle in keep_out
        )

    held = transport_held(summary)
    if held in (None, "unknown") or not held:
        return make_result("unknown", "The hand is empty, so there is nothing to put down.", held_after=held)
    me = [summary["self"]["x"], summary["self"]["y"]]
    obj = next((row for row in summary["objects"] if row["id"] == held), None)
    if use_edge_yaw and obj is not None:
        yaw = transport_edge_yaw(support, me, math.radians(obj.get("yawDeg") or 0.0))
    fails = transport_fail_store().get(held, 0)
    if fails >= 3 and (at or yaw is not None):
        ego.log(f"set down {held}: {fails} failed tries in a row; dropping the spot and heading asked for")
        at, yaw = None, None
    if edge_keep is not None:
        edge_keep = max(0.03, float(edge_keep))
    blocked = [((float(point[0]), float(point[1])), float(keep_away)) for point in avoid]
    blocked += [((float(circle[0]), float(circle[1])), float(circle[2])) for circle in keep_out if len(circle) >= 3]
    neighbour_gap = 0.08 if clearance is None else 0.08 + float(clearance)
    for row in summary["objects"]:
        if row["id"] != held and row.get("on") == support["id"] and row.get("position"):
            blocked.append(((float(row["position"][0]), float(row["position"][1])),
                            max((row.get("sizeM") or [0.0, 0.0])[:2]) / 2 + neighbour_gap))
    tries = []
    if at and not spot_excluded(at):
        off = transport_local_offset(support, at)
        tries += ([(off, yaw)] if yaw is not None else []) + [(off, None)]
    reach = transport_reach_spots(support, me, blocked, at)
    if reach:
        start = (fails * 4) % len(reach)
        picked = (reach[start:] + reach[:start])[:4]
        ego.log(f"reach {held}: {len(reach)} reachable spots on {support['id']}; trying "
                f"{[[round(world[0], 3), round(world[1], 3)] for world in picked]}")
        tries += [(transport_local_offset(support, world), yaw) for world in picked]
        if yaw is not None:
            tries.append((transport_local_offset(support, picked[0]), None))
    free_from = len(tries)
    tries += ([(None, yaw)] if yaw is not None else []) + [(None, None)]
    if len(tries) > 9:
        raise SkillError("reach release built more than 9 place tries")
    predicts = 0
    for index, (off, heading) in enumerate(tries):
        if predict_limit is not None and predicts >= predict_limit:
            break
        if time_budget_s is not None:
            clock = await ego.summary()
            issue = transport_budget_issue(started_t, clock.get("t"), time_budget_s)
            if issue:
                return make_result("unknown", issue, held_after=transport_held(clock))
        extra = transport_place_kwargs(off, heading, edge_keep, roll)
        receipt = await ego.predict("place", on=support["id"], **extra)
        predicts += 1
        if not receipt.get("withinRiskLimit"):
            ego.log(f"set down {held} {extra}: {transport_pick_brief(receipt)}")
            continue
        spot = (receipt.get("plan") or {}).get("spot")
        if spot_excluded(spot):
            ego.log(f"set down {held}: spot {spot} is inside a caller exclusion zone; trying the next option")
            continue
        if index >= free_from:
            ego.log(f"reach {held}: no spot on the reachable strip was accepted; using the host free spot {spot}")
        try:
            job = await transport_finish(ego, receipt, 1200.0, 3, 1200.0)
        except SkillError as exc:
            ego.log(f"set down {held}: refused {str(exc)[:120]}")
            continue
        now = await ego.summary()
        ego.log(f"set down {held} {extra}: {job.get('state')} {str(job.get('message'))[:120]}")
        if not transport_held(now):
            transport_fail_store().pop(held, None)
            return {
                **make_result("complete", "The held track was put down.", held_after=None, facts=[make_fact(
                    "The held track was released on the support.", "observed",
                    {"method": "ego.summary", "id": support["id"], "t": now.get("t")},
                )]),
                "placed": held, "on": support["id"], "params": extra,
                "spot": [round(float(value), 3) for value in spot[:2]] if spot else None,
            }
    if (avoid or keep_out) and (predict_limit is None or predicts < predict_limit):
        if time_budget_s is not None:
            clock = await ego.summary()
            issue = transport_budget_issue(started_t, clock.get("t"), time_budget_s)
            if issue:
                return make_result("unknown", issue, held_after=transport_held(clock))
        receipt = await ego.predict("place", on=support["id"])
        spot = (receipt.get("plan") or {}).get("spot")
        if receipt.get("withinRiskLimit") and not spot_excluded(spot):
            await transport_finish(ego, receipt, 1200.0, 3, 1200.0)
            now = await ego.summary()
            if not transport_held(now):
                transport_fail_store().pop(held, None)
                return {
                    **make_result("complete", "The held track was put down.", held_after=None),
                    "placed": held, "on": support["id"], "params": {},
                }
    transport_fail_store()[held] = fails + 1
    now = await ego.summary()
    return make_result(
        "blocked", "No reachable release on the support was accepted.",
        held_after=transport_held(now), remaining=["choose another placement"],
    )


def transport_inward(support, ref, point, inset):
    """Move a point in from the edge nearest ref so it sits at least inset inside."""
    yaw = math.radians(support.get("yawDeg") or 0.0)
    hx = (support.get("sizeM") or [1.0, 1.0])[0] / 2
    hy = (support.get("sizeM") or [1.0, 1.0])[1] / 2
    cx, cy = support["position"][:2]
    c, s = math.cos(yaw), math.sin(yaw)
    dx, dy = ref[0] - cx, ref[1] - cy
    lx, ly = c * dx + s * dy, -s * dx + c * dy
    px = c * (point[0] - cx) + s * (point[1] - cy)
    py = -s * (point[0] - cx) + c * (point[1] - cy)
    if abs(ly) / max(hy, 1e-3) >= abs(lx) / max(hx, 1e-3):
        py = max(-(hy - inset), min(hy - inset, py))
    else:
        px = max(-(hx - inset), min(hx - inset, px))
    return (cx + c * px - s * py, cy + s * px + c * py)


def transport_edge_spots(support, ref, keep, prefer, inset=None):
    """Clear spots on the strip along the edge nearest ref, and that edge direction."""
    inset = 0.10 if inset is None else inset
    yaw = math.radians(support.get("yawDeg") or 0.0)
    hx = (support.get("sizeM") or [1.0, 1.0])[0] / 2
    hy = (support.get("sizeM") or [1.0, 1.0])[1] / 2
    cx, cy = support["position"][:2]
    c, s = math.cos(yaw), math.sin(yaw)
    dx, dy = ref[0] - cx, ref[1] - cy
    lx, ly = c * dx + s * dy, -s * dx + c * dy
    out = []
    if abs(ly) / max(hy, 1e-3) >= abs(lx) / max(hx, 1e-3):
        edge = yaw
        fixed = math.copysign(hy - inset, ly)
        count = int((2 * hx - 0.3) / 0.04)
        local = [(-hx + 0.15 + 0.04 * i, fixed) for i in range(count + 1)]
    else:
        edge = yaw + math.pi / 2
        fixed = math.copysign(hx - inset, lx)
        count = int((2 * hy - 0.3) / 0.04)
        local = [(fixed, -hy + 0.15 + 0.04 * i) for i in range(count + 1)]
    for px, py in local:
        world = (cx + c * px - s * py, cy + s * px + c * py)
        if all(transport_distance(world, circle[0]) >= circle[1] for circle in keep):
            out.append(world)
    out.sort(key=lambda world: transport_distance(world, prefer) if prefer else transport_distance(world, ref))
    return out, edge


async def transport_place_edge(ego, summary, support, *, at=None, keep_out=(), prefer=None, held_roll=0.0,
                               held_standing=False, quarter=False, plan_only=False, edge_keep=0.08,
                               keep_upright=False, clearance=None, time_budget_s=None, started_t=None):
    """Edge-strip release, then the reach release, then a clearance view from the side."""
    held = transport_held(summary)
    if not held and not plan_only:
        return make_result("unknown", "The hand is empty, so there is nothing to put down.", held_after=held)
    me = [summary["self"]["x"], summary["self"]["y"]]
    ref = me
    obj = next((row for row in summary["objects"] if row["id"] == held), None)
    keep = [((float(circle[0]), float(circle[1])), float(circle[2])) for circle in keep_out if len(circle) >= 3]
    spots, edge = transport_edge_spots(support, ref, keep, prefer)
    if plan_only:
        spot = [round(value, 3) for value in spots[0]] if spots else None
        return {**make_result("complete", "The edge spot was planned.", held_after=held or "unknown"),
                "spot": spot, "edgeYaw": round(edge, 3)}
    hsize = (obj or {}).get("sizeM") or [0.16, 0.04, 0.04]
    insets = []
    for value in (0.10, 0.18, min(hsize[0], hsize[1]) / 2 + 0.06, max(hsize[0], hsize[1]) / 2 + 0.05):
        value = round(max(0.10, min(value, 0.22)), 3)
        if value not in insets:
            insets.append(value)
    candidates = []
    for inset in insets:
        if at:
            candidates.append(transport_inward(support, ref, at[:2], inset))
        more, _ = transport_edge_spots(support, ref, keep, prefer, inset)
        candidates += more[:2]
    seen, ordered = set(), []
    for world in candidates:
        key = (round(world[0], 2), round(world[1], 2))
        if key not in seen:
            seen.add(key)
            ordered.append(world)
    held_yaw = math.radians(obj.get("yawDeg") or 0.0) if obj else 0.0
    hs = (obj or {}).get("sizeM") or [1.0, 0.0, 0.0]
    across = 0.0 if hs[0] >= hs[1] else math.pi / 2
    shaft = held_yaw + across
    target = edge + (math.pi / 2 if quarter else 0.0)
    first, second = transport_wrap(target), transport_wrap(target + math.pi)
    shaft_to = first if abs(transport_wrap(first - shaft)) <= abs(transport_wrap(second - shaft)) else second
    yaw = transport_wrap(shaft_to - across)
    if keep_upright:
        flat = {}
    elif abs(float(held_roll)) > 0.3:
        flat = {"roll": 0.06 if held_roll >= 0 else -0.06}
    elif held_standing:
        flat = {"roll": round(math.pi / 2, 3)}
    else:
        flat = {}
    ego.log(f"edge release {held}: {len(ordered)} clear edge spots; yaw {yaw:.2f}")
    placed = None
    for spot in ordered[:3]:
        result = await transport_place_reach(
            ego, await ego.summary(), support,
            at=[round(spot[0], 3), round(spot[1], 3)], yaw=round(yaw, 3),
            edge_keep=edge_keep, roll=flat.get("roll"), keep_out=keep_out,
            clearance=clearance, time_budget_s=time_budget_s, started_t=started_t,
        )
        if result.get("placed"):
            placed = tuple(result["spot"][:2]) if result.get("spot") else spot
            break
    if placed is None:
        near_at = [round(ordered[0][0], 3), round(ordered[0][1], 3)] if ordered else None
        await transport_place_reach(
            ego, await ego.summary(), support, at=near_at, yaw=round(yaw, 3),
            clearance=clearance, time_budget_s=time_budget_s, started_t=started_t,
            edge_keep=edge_keep, roll=flat.get("roll"), avoid=[circle[0] for circle in keep],
            keep_away=0.15, keep_out=keep_out,
        )
        placed = tuple(near_at) if near_at else None
    side = shaft_to + math.pi / 2
    rx, ry = (placed or me)
    if math.cos(side) * (ref[0] - rx) + math.sin(side) * (ref[1] - ry) < 0:
        side += math.pi
    fresh = await ego.summary()
    target_row = next((row for row in fresh["objects"] if row["id"] == held), None)
    if target_row is None:
        target_row = {"id": held, "position": [rx, ry, 0.0]}
        target_row["sizeM"] = [0.1, 0.1, 0.1]
    await transport_view_clearance(ego, fresh, target_row, 0.75, side=side, looks=2)
    await transport_safe(ego, ego.inspect, held)
    await ego.observe()
    now = await ego.summary()
    return {
        **make_result("complete", "The held track was released along the near edge.",
                      held_after=transport_held(now)),
        "parked": held, "spot": [round(float(value), 3) for value in placed] if placed else None,
        "yaw": round(yaw, 3),
    }


def transport_spread_edge_spots(support, me, keep_pts, keep, bodies=()):
    """Clear points on the strip along the edge nearest the robot, and that edge heading."""
    inset = 0.14
    yaw = math.radians(support.get("yawDeg") or 0.0)
    hx, hy = [value / 2 for value in (support.get("sizeM") or [1.0, 1.0])[:2]]
    cx, cy = support["position"][:2]
    c, s = math.cos(yaw), math.sin(yaw)
    dx, dy = me[0] - cx, me[1] - cy
    lx, ly = c * dx + s * dy, -s * dx + c * dy
    if abs(ly) / max(hy, 1e-3) >= abs(lx) / max(hx, 1e-3):
        edge = yaw
        local = [(-hx + 0.15 + 0.05 * i, math.copysign(hy - inset, ly))
                 for i in range(int((2 * hx - 0.3) / 0.05) + 1)]
    else:
        edge = yaw + math.pi / 2
        local = [(math.copysign(hx - inset, lx), -hy + 0.15 + 0.05 * i)
                 for i in range(int((2 * hy - 0.3) / 0.05) + 1)]
    out = []
    for px, py in local:
        world = (cx + c * px - s * py, cy + s * px + c * py)
        if all(transport_distance(world, point) >= keep for point in keep_pts) and all(
            transport_distance(world, body) >= keep + 0.10 for body in bodies
        ):
            out.append(((round(px, 3), round(py, 3)), world))
    out.sort(key=lambda item: transport_distance(item[1], me))
    return out, edge


def transport_spread_boxed(receipt):
    text = " ".join(str(item) for item in (receipt.get("issues") or []))
    keys = ("no collision-free path to the pre-dock pose", "out of range", "out of reach", "dock pose collides")
    return "no feasible approach" in text and any(key in text for key in keys)


def transport_spread_inside(support, point, margin):
    yaw = math.radians(support.get("yawDeg") or 0.0)
    hx, hy = [value / 2 + margin for value in (support.get("sizeM") or [1.0, 1.0])[:2]]
    dx, dy = point[0] - support["position"][0], point[1] - support["position"][1]
    lx = math.cos(yaw) * dx + math.sin(yaw) * dy
    ly = -math.sin(yaw) * dx + math.cos(yaw) * dy
    return abs(lx) <= hx and abs(ly) <= hy


async def transport_spread_leave(ego, me, supports):
    """Drive out when the robot stands inside a support footprint."""
    point = (float(me.get("x", 0.0)), float(me.get("y", 0.0)))
    for support in supports[:2]:
        if not support.get("position") or not transport_spread_inside(support, point, 0.15):
            continue
        cx, cy = support["position"][:2]
        angle = math.atan2(point[1] - cy, point[0] - cx)
        half = math.hypot(*[value / 2 for value in (support.get("sizeM") or [1.0, 1.0])[:2]])
        for extra in (0.45, 0.7):
            x = cx + (half + extra) * math.cos(angle)
            y = cy + (half + extra) * math.sin(angle)
            receipt = await ego.predict("navigate", x=x, y=y, yaw=math.atan2(cy - y, cx - x))
            ego.log(f"spread: inside {support['id']} footprint; out to {[round(x, 2), round(y, 2)]}")
            if not receipt.get("withinRiskLimit"):
                continue
            try:
                job = await transport_finish(ego, receipt, 900.0, 3, 900.0)
            except SkillError:
                continue
            if job.get("state") == "succeeded":
                return True
    return False


async def transport_spread_escape(ego, index, supports):
    """Look again, then stand off 0.8 m from a support and look once more."""
    for _ in range(3):
        await ego.sleep(0.5)
        await ego.observe()
    try:
        await ego.explore()
    except SkillError as exc:
        ego.log(f"spread: explore refused: {str(exc)[:100]}")
    summary = await ego.summary()
    me = summary.get("self") or {}
    ordered = [row for row in supports if row.get("position")]
    ordered.sort(key=lambda row: transport_distance(row["position"][:2], (me.get("x", 0.0), me.get("y", 0.0))))
    for support in ordered[:2]:
        try:
            await ego.inspect(support["id"])
        except Exception as exc:  # noqa: BLE001 - a track that was just dropped
            ego.log(f"spread: inspect {support['id']}: {str(exc)[:80]}")
    summary = await ego.summary()
    me = summary.get("self") or {}
    moved = await transport_spread_leave(ego, me, ordered)
    for support in ordered[:2]:
        if moved:
            break
        xy = support["position"][:2]
        base = math.atan2(float(me.get("y", xy[1])) - xy[1], float(me.get("x", xy[0])) - xy[0])
        for off in ((index + 1) * math.pi / 2, -(index + 1) * math.pi / 2, math.pi, 0.0):
            angle = base + off
            x, y = xy[0] + 0.8 * math.cos(angle), xy[1] + 0.8 * math.sin(angle)
            receipt = await ego.predict("navigate", x=x, y=y, yaw=math.atan2(xy[1] - y, xy[0] - x))
            if not receipt.get("withinRiskLimit"):
                continue
            try:
                job = await transport_finish(ego, receipt, 900.0, 3, 900.0)
            except SkillError:
                continue
            if job.get("state") == "succeeded":
                moved = True
                break
    for _ in range(2):
        await ego.sleep(0.5)
        await ego.observe()
    ego.log(f"spread: boxed in; escape {index}: moved={moved}")
    return moved


async def transport_spread_once(ego, supports, *, avoid, keep, bodies, roll, want, allow_floor, bail):
    summary = await ego.summary()
    held = transport_held(summary)
    if not held:
        return make_result("unknown", "The hand is empty, so there is nothing to put down.", held_after=held)
    me = (summary["self"]["x"], summary["self"]["y"])
    obj = next((row for row in summary["objects"] if row["id"] == held), None)
    held_yaw = math.radians((obj or {}).get("yawDeg") or 0.0)
    boxed = 0
    support_ids = {row["id"] for row in supports}
    others = []
    for row in summary["objects"]:
        if row["id"] == held or row["id"] in support_ids or not row.get("position"):
            continue
        size = row.get("sizeM") or row.get("extentM")
        pos = row.get("position")
        broad = size and len(size) >= 3 and min(size[0], size[1]) >= 0.5 and 0.5 <= size[2] <= 1.0 \
            and float(pos[2]) - size[2] / 2 <= 0.1
        if not broad:
            others.append(row["position"][:2])
    for support in supports:
        if not support.get("position"):
            continue
        spots, edge = transport_spread_edge_spots(support, me, list(avoid) + others, keep, bodies)
        yaw = None
        if want == "edge":
            first, second = transport_wrap(edge), transport_wrap(edge + math.pi)
            yaw = first if abs(transport_wrap(first - held_yaw)) <= abs(transport_wrap(second - held_yaw)) else second
        elif isinstance(want, (int, float)):
            yaw = float(want)
        tries = [{"offset": list(off)} for off, _ in spots[:4]] + [{}]
        for extra in tries:
            for heading in ([yaw, None] if yaw is not None else [None]):
                kw = {"on": support["id"], "alignHoles": False, **extra}
                if heading is not None:
                    kw["yaw"] = round(heading, 3)
                if roll is not None:
                    kw["roll"] = float(roll)
                receipt = await ego.predict("place", **kw)
                if not receipt.get("withinRiskLimit"):
                    ego.log(f"spread {held} {kw}: {transport_pick_brief(receipt)}")
                    boxed += 1 if transport_spread_boxed(receipt) else 0
                    if bail and boxed >= bail:
                        raise TransportBoxed(f"spread: {boxed} places for {held} refused with no approach")
                    continue
                spot = (receipt.get("plan") or {}).get("spot")
                if not extra and spot and (any(transport_distance(spot, point) < keep for point in avoid)
                                           or any(transport_distance(spot, body) < keep + 0.10 for body in bodies)):
                    continue
                try:
                    job = await transport_finish(ego, receipt, 900.0, 3, 900.0)
                except SkillError as exc:
                    ego.log(f"spread refused: {str(exc)[:120]}")
                    continue
                now = await ego.summary()
                if not transport_held(now):
                    ego.log(f"spread {held}: {job.get('state')} on {support['id']} {kw}")
                    return {
                        **make_result("complete", "The held track was put down.", held_after=None),
                        "placed": held, "on": support["id"], "params": kw,
                    }
    for support in supports:
        if not support.get("position"):
            continue
        yaw_s = math.radians(support.get("yawDeg") or 0.0)
        hx, hy = [value / 2 - 0.08 for value in (support.get("sizeM") or [1.0, 1.0])[:2]]
        c, sn = math.cos(yaw_s), math.sin(yaw_s)
        cx, cy = support["position"][:2]
        grid = []
        for i in range(-4, 5):
            for j in range(-3, 4):
                px, py = i * hx / 4, j * hy / 3
                world = (cx + c * px - sn * py, cy + sn * px + c * py)
                clear = min((transport_distance(world, point) for point in list(avoid) + others), default=1.0)
                if clear >= keep / 2 and all(transport_distance(world, body) >= keep / 2 + 0.10 for body in bodies):
                    grid.append((-clear, [round(px, 3), round(py, 3)]))
        for _, off in sorted(grid)[:6]:
            kw = {"on": support["id"], "alignHoles": False, "offset": off}
            receipt = await ego.predict("place", **kw)
            if not receipt.get("withinRiskLimit"):
                continue
            try:
                await transport_finish(ego, receipt, 900.0, 3, 900.0)
            except SkillError as exc:
                ego.log(f"spread refused: {str(exc)[:120]}")
                continue
            now = await ego.summary()
            if not transport_held(now):
                return {
                    **make_result("complete", "The held track was put down.", held_after=None),
                    "placed": held, "on": support["id"], "params": kw,
                }
    if not allow_floor:
        raise SkillError("spread: no support spot was accepted")
    summary = await ego.summary()
    me = (summary["self"]["x"], summary["self"]["y"])
    heading = math.radians(summary["self"].get("yawDeg") or 0.0)
    held = transport_held(summary)
    for radius in (0.55, 0.75):
        for angle in (math.pi, math.pi / 2, -math.pi / 2, 0.0):
            point = [round(me[0] + radius * math.cos(heading + angle), 3),
                     round(me[1] + radius * math.sin(heading + angle), 3)]
            receipt = await ego.predict("place", at=point)
            if not receipt.get("withinRiskLimit"):
                continue
            try:
                await transport_finish(ego, receipt, 900.0, 3, 900.0)
            except SkillError:
                continue
            now = await ego.summary()
            if not transport_held(now):
                return {
                    **make_result("complete", "The held track was put down.", held_after=None),
                    "placed": held, "on": "floor", "params": {"at": point},
                }
    raise SkillError("spread: every place was refused")


async def transport_place_spread(ego, supports, *, avoid=(), keep=0.10, berth=(), roll=None, heading=None,
                                 allow_floor=False):
    """Edge, interior, then an optional floor release. A boxed-in robot stands off and tries again."""
    bodies = [tuple(point[:2]) for point in berth]
    want = heading if heading not in (None, "keep", "support_edge") else ("edge" if heading == "support_edge" else None)
    if heading == "along_edge":
        want = "edge"
    for index in range(3):
        try:
            return await transport_spread_once(
                ego, supports, avoid=avoid, keep=keep, bodies=bodies, roll=roll, want=want,
                allow_floor=False, bail=2 if index < 2 else None,
            )
        except TransportBoxed as exc:
            ego.log(f"spread: {str(exc)[:120]}")
            await transport_spread_escape(ego, index, supports)
        except SkillError as exc:
            ego.log(f"spread: {str(exc)[:120]}")
            break
    try:
        return await transport_spread_once(
            ego, supports, avoid=avoid, keep=keep, bodies=(), roll=roll, want=want,
            allow_floor=allow_floor, bail=None,
        )
    except SkillError as exc:
        ego.log(f"spread: {str(exc)[:120]}")
        await transport_spread_escape(ego, 2, supports)
        return await transport_spread_once(
            ego, supports, avoid=avoid, keep=keep, bodies=(), roll=roll, want=want,
            allow_floor=allow_floor, bail=None,
        )
