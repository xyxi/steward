"""Active multi-vantage visual search and route-inspection skill."""


def _vantage_occluder_bearings(summary, center_xy, exclude_ids):
    """Bearings (rad from center_xy) of tall nearby tracks that can occlude views toward center_xy."""
    cx, cy = float(center_xy[0]), float(center_xy[1])
    bearings = []
    for row in summary.get("objects") or ():
        rid = row.get("id")
        if not rid or rid in exclude_ids or row.get("existence", 1.0) < 0.5:
            continue
        pos = row.get("position") or ()
        size = row.get("sizeM") or row.get("extentM") or ()
        if len(pos) < 3 or len(size) < 3:
            continue
        if not all(_finite_number(v) for v in (*pos[:3], *size[:3])):
            continue
        dist = math.hypot(float(pos[0]) - cx, float(pos[1]) - cy)
        if dist < 0.08 or dist > 2.2:
            continue
        top_z = float(pos[2]) + float(size[2]) / 2.0
        if top_z >= 0.35 or float(size[2]) >= 0.30:
            bearings.append(math.atan2(float(pos[1]) - cy, float(pos[0]) - cx))
    return bearings


def _vantage_generate_ring(summary, center_xy, distance_m, count, exclude_ids):
    """Build obstacle-clear radial vantages around center_xy, prioritizing views opposite occluders."""
    cx, cy = float(center_xy[0]), float(center_xy[1])
    me = summary.get("self") or {}
    if _finite_number(me.get("x")) and _finite_number(me.get("y")):
        base_ang = math.atan2(float(me["y"]) - cy, float(me["x"]) - cx)
    else:
        base_ang = 0.0
    occluders = _vantage_occluder_bearings(summary, center_xy, exclude_ids)
    raw_angles = [transport_wrap(base_ang + (2.0 * math.pi * i) / count) for i in range(count)]
    if occluders:
        # Score angles by minimum angular separation from tall occluders (largest separation first).
        def sep_score(ang):
            return min(abs(transport_wrap(ang - occ)) for occ in occluders)
        raw_angles.sort(key=lambda ang: (-round(sep_score(ang), 2), abs(transport_wrap(ang - (base_ang + math.pi)))))
    else:
        raw_angles.sort(key=lambda ang: abs(transport_wrap(ang - base_ang)))

    held_cur = transport_held(summary)
    skip_ids = {held_cur} if held_cur not in (None, "unknown") else ()
    boxes = transport_remember_boxes(summary["objects"], exclude_ids=skip_ids)
    vantages = []
    for ang in raw_angles:
        chosen = None
        for margin in (0.50, 0.45, 0.38):
            for scale in (1.0, 1.25, 1.5):
                for off in (0.0, 0.35, -0.35):
                    a = ang + off
                    vx = cx + scale * distance_m * math.cos(a)
                    vy = cy + scale * distance_m * math.sin(a)
                    if transport_clear_of(boxes, vx, vy, margin):
                        chosen = (round(vx, 3), round(vy, 3), round(math.atan2(cy - vy, cx - vx), 4))
                        break
                if chosen is not None:
                    break
            if chosen is not None:
                break
        if chosen is not None:
            vantages.append(chosen)
    return vantages


def _vantage_parse_explicit(raw_vantages, fallback_center):
    """Validate an explicit list of vantage dicts into [(x, y, yaw_rad), ...]."""
    if not isinstance(raw_vantages, list) or not raw_vantages:
        raise SkillError("params.vantages: expected a non-empty list")
    out = []
    for i, item in enumerate(raw_vantages):
        spec = parameter_fields(
            item, f"params.vantages[{i}]",
            required=("xy",), optional=("yaw_rad", "yaw_deg", "look_at"),
        )
        vx, vy = _parameter_xy(spec["xy"], f"params.vantages[{i}].xy")
        yaw_rad = transport_optional_number(spec, "yaw_rad", f"params.vantages[{i}]")
        yaw_deg = transport_optional_number(spec, "yaw_deg", f"params.vantages[{i}]")
        look_at = _parameter_xy(spec["look_at"], f"params.vantages[{i}].look_at") if spec.get("look_at") is not None else None
        given = sum(v is not None for v in (yaw_rad, yaw_deg, look_at))
        if given > 1:
            raise SkillError(f"params.vantages[{i}]: pass at most one of yaw_rad, yaw_deg, look_at")
        if yaw_deg is not None:
            yaw = math.radians(yaw_deg)
        elif yaw_rad is not None:
            yaw = yaw_rad
        elif look_at is not None:
            yaw = math.atan2(look_at[1] - vy, look_at[0] - vx)
        elif fallback_center is not None:
            yaw = math.atan2(fallback_center[1] - vy, fallback_center[0] - vx)
        else:
            yaw = 0.0
        out.append((round(vx, 3), round(vy, 3), round(yaw, 4)))
    return out


def _vantage_generate_frontage(summary, anchor, distance_m, count):
    """Build obstacle-clear stops along the room-facing broad face of an anchor structure."""
    pos = _object_xy(anchor)
    if pos is None:
        return []
    cx, cy = float(pos[0]), float(pos[1])
    size = _object_extent(anchor) or [1.0, 0.6]
    sx, sy = float(size[0]), float(size[1])
    hx, hy = sx / 2.0, sy / 2.0
    yaw = math.radians(float(anchor.get("yawDeg") or 0.0))
    c, s = math.cos(yaw), math.sin(yaw)
    me = summary.get("self") or {}
    mx = float(me["x"]) if _finite_number(me.get("x")) else cx
    my = float(me["y"]) if _finite_number(me.get("y")) else cy - 1.0
    # Local vector from anchor center to robot.
    lx_me = c * (mx - cx) + s * (my - cy)
    ly_me = -s * (mx - cx) + c * (my - cy)
    # Long face runs along local x when sx >= sy (normal is +/-y), else along local y (normal is +/-x).
    along_x = sx >= sy
    long_half = hx if along_x else hy
    depth_half = hy if along_x else hx
    pref_sign = 1.0 if ((ly_me if along_x else lx_me) >= 0.0) else -1.0
    standoff = max(depth_half + 0.85, float(distance_m))

    held_cur = transport_held(summary)
    skip_ids = {held_cur} if held_cur not in (None, "unknown") else ()
    boxes = transport_remember_boxes(summary.get("objects") or (), exclude_ids=skip_ids)

    n = max(1, min(int(count), 6))
    span = max(0.0, long_half * 0.72)
    if n == 1:
        ticks = [0.0]
    else:
        ticks = [round(-span + (2.0 * span * i) / (n - 1), 3) for i in range(n)]

    # Try robot-facing side first; if blocked by walls/obstacles, fall back to opposite broad face.
    for sign in (pref_sign, -pref_sign):
        vantages = []
        for t_along in ticks:
            chosen = None
            for margin in (0.50, 0.44):
                for extra_d in (0.0, 0.20, 0.40):
                    d = standoff + extra_d
                    if along_x:
                        lx, ly = t_along, sign * d
                        look_x, look_y = cx + c * t_along, cy + s * t_along
                    else:
                        lx, ly = sign * d, t_along
                        look_x, look_y = cx - s * t_along, cy + c * t_along
                    vx = cx + c * lx - s * ly
                    vy = cy + s * lx + c * ly
                    if transport_clear_of(boxes, vx, vy, margin):
                        vyaw = math.atan2(look_y - vy, look_x - vx)
                        chosen = (round(vx, 3), round(vy, 3), round(vyaw, 4))
                        break
                if chosen is not None:
                    break
            if chosen is not None:
                vantages.append(chosen)
        if vantages:
            # Order stops nearest to robot first for smooth frontage sweep.
            if math.hypot(vantages[-1][0] - mx, vantages[-1][1] - my) < math.hypot(vantages[0][0] - mx, vantages[0][1] - my):
                vantages.reverse()
            return vantages
    return []


async def transport_survey_vantages_run(ego, params):
    """Visit multiple obstacle-clear viewing vantages to observe occluded targets or inspect stations."""
    data = parameter_fields(
        params if isinstance(params, dict) else {},
        "params",
        optional=(
            "selector", "around", "vantages", "mode", "distance_m", "count",
            "stop_when_found", "dwell_s", "fresh_within_s",
        ),
    )
    if data.get("around") is None and data.get("vantages") is None:
        raise SkillError("params: pass around or vantages")
    mode = _parameter_choice(data.get("mode") or "ring", "params.mode", ("ring", "frontage"))
    if mode == "frontage" and data.get("around") is None:
        raise SkillError("params.mode: 'frontage' requires around")
    selector = transport_selector(data["selector"], "params.selector") if data.get("selector") is not None else None
    distance_m = 1.0 if data.get("distance_m") is None else _parameter_number(
        data["distance_m"], "params.distance_m", minimum=0.4, maximum=3.5,
    )
    default_count = 3 if mode == "frontage" else 4
    count = default_count if data.get("count") is None else int(transport_attempts(data["count"], "params.count", default_count))
    if count > 8:
        raise SkillError("params.count: expected at most 8 vantages")
    stop_when_found = (selector is not None) if data.get("stop_when_found") is None else data["stop_when_found"]
    if type(stop_when_found) is not bool:
        raise SkillError("params.stop_when_found: expected a boolean")
    dwell_s = 0.8 if data.get("dwell_s") is None else _parameter_number(
        data["dwell_s"], "params.dwell_s", minimum=0.0, maximum=10.0,
    )
    fresh_within_s = 15.0 if data.get("fresh_within_s") is None else _parameter_number(
        data["fresh_within_s"], "params.fresh_within_s", minimum=0.5,
    )

    summary = await ego.summary()
    center_xy = None
    anchor_row = None
    exclude_ids = set()
    if data.get("around") is not None:
        around = data["around"]
        if isinstance(around, dict) and ("xy" in around or "frame" in around):
            if mode == "frontage":
                raise SkillError("params.around: 'frontage' mode requires an object selector, not a map point")
            point = _validate_point(around, "params.around")
            center_xy = point["xy"]
        else:
            around_sel = transport_selector(around, "params.around")
            summary, a_matches, _asup, _aflags = await resolve_observed(ego, around_sel, summary=summary)
            anchor = a_matches["selected"]
            if anchor is None:
                if a_matches["candidates"]:
                    return make_result(
                        "ambiguous", "Select one anchor object for `around`.",
                        candidates=a_matches["candidates"], remaining=[dict(data)],
                        held_after=transport_held(summary),
                    )
                return make_result(
                    "unknown", "No track matches `around`.",
                    remaining=[dict(data)], held_after=transport_held(summary),
                )
            pos = _object_xy(anchor)
            if pos is None:
                return make_result(
                    "unknown", f"Anchor track {anchor['id']} has no map position.",
                    remaining=[dict(data)], held_after=transport_held(summary),
                )
            anchor_row = anchor
            center_xy = list(pos)
            exclude_ids.add(anchor["id"])
            size = _object_extent(anchor)
            if size and data.get("distance_m") is None:
                if mode == "frontage":
                    distance_m = max(distance_m, 0.90 + min(float(size[0]), float(size[1])) / 2.0)
                else:
                    distance_m = max(distance_m, 0.55 + max(float(size[0]), float(size[1])) / 2.0)

    if data.get("vantages") is not None:
        plan = _vantage_parse_explicit(data["vantages"], center_xy)
    elif mode == "frontage" and anchor_row is not None:
        plan = _vantage_generate_frontage(summary, anchor_row, distance_m, count)
    else:
        plan = _vantage_generate_ring(summary, center_xy, distance_m, count, exclude_ids)

    if not plan:
        return {
            **make_result("blocked", "No obstacle-clear viewing vantage could be generated.",
                          remaining=[dict(data)], held_after=transport_held(summary)),
            "visited": [],
        }

    visited = []
    unvisited = []
    found_rows = []
    found_selected = None
    for idx, (vx, vy, vyaw) in enumerate(plan):
        arrived = False
        held_cur = transport_held(summary)
        skip_ids = {held_cur} if held_cur not in (None, "unknown") else ()
        fresh_boxes = transport_support_boxes(summary.get("objects") or (), exclude_ids=skip_ids)
        deferred = []
        pass1_attempted = False
        # Pass 1: prefer low-risk paths that keep >= 0.48 m clearance from current obstacles.
        for dx, dy in ((0.0, 0.0), (0.25, 0.0), (-0.25, 0.0), (0.0, 0.25), (0.0, -0.25)):
            tx, ty = round(vx + dx, 3), round(vy + dy, 3)
            receipt = await ego.predict("navigate", x=tx, y=ty, yaw=vyaw)
            if not receipt.get("withinRiskLimit"):
                continue
            r_issues = " ".join(str(item) for item in (receipt.get("issues") or ()))
            r_risk = float(receipt.get("risk") or 0.0)
            p_gap, _, _ = transport_path_clearance((receipt.get("plan") or {}).get("path") or [], fresh_boxes)
            if r_risk > 0.05 or "passes within" in r_issues or p_gap < 0.48:
                deferred.append((r_risk, -p_gap, tx, ty, receipt))
                continue
            pass1_attempted = True
            try:
                job = await transport_finish(ego, receipt, 600.0, 6, 300.0)
            except SkillError as exc:
                ego.log(f"survey_vantages navigate refused: {str(exc)[:120]}")
                continue
            if job.get("state") == "succeeded":
                arrived = True
                visited.append({"xy": [tx, ty], "yaw_rad": vyaw})
                break
        # Pass 2: fallback only to non-grazing verified candidates (departure-forgiving p2_gap >= 0.42).
        if not arrived and deferred:
            deferred.sort(key=lambda item: (item[0], item[1]))
            need_repredict = pass1_attempted
            for _, _, tx, ty, receipt in deferred:
                if need_repredict:
                    snap_now = await ego.summary()
                    fresh_boxes = transport_support_boxes(snap_now.get("objects") or (), exclude_ids=skip_ids)
                    receipt = await ego.predict("navigate", x=tx, y=ty, yaw=vyaw)
                    if not receipt.get("withinRiskLimit"):
                        continue
                p2_gap, _, _ = transport_path_clearance((receipt.get("plan") or {}).get("path") or [], fresh_boxes)
                if p2_gap < 0.42:
                    continue
                try:
                    job = await transport_finish(ego, receipt, 600.0, 6, 300.0)
                except SkillError as exc:
                    ego.log(f"survey_vantages fallback navigate refused: {str(exc)[:120]}")
                    need_repredict = True
                    continue
                if job.get("state") == "succeeded":
                    arrived = True
                    visited.append({"xy": [tx, ty], "yaw_rad": vyaw})
                    break
                need_repredict = True
        if not arrived:
            unvisited.append({"xy": [vx, vy], "yaw_rad": vyaw})
            continue
        if dwell_s > 0.0:
            await transport_sleep(ego, dwell_s)
        await transport_observe(ego)
        summary = await ego.summary()
        if selector is not None:
            resolved = resolve_selector(summary, selector)
            fresh_rows = [
                row for row in resolved["candidates"]
                if (row.get("lastSeenAgoS") is None or float(row.get("lastSeenAgoS")) <= fresh_within_s)
            ]
            if fresh_rows:
                found_rows = fresh_rows
                sel_row = resolved["selected"]
                if sel_row is not None and any(r["id"] == sel_row["id"] for r in fresh_rows):
                    found_selected = sel_row["id"]
                elif len(fresh_rows) == 1:
                    found_selected = fresh_rows[0]["id"]
                else:
                    found_selected = None
                if stop_when_found:
                    break

    held = transport_held(summary)
    facts = [make_fact(
        f"Visited {len(visited)} of {len(plan)} viewing vantage(s).",
        "commanded", {"method": "ego.run", "t": summary.get("t")},
    )]
    if selector is not None:
        if found_rows:
            for row in found_rows[:5]:
                facts.append(make_fact(
                    f"Observed matching track {row['id']} ({row.get('category') or 'track'}).",
                    "observed", {"method": "ego.summary", "id": row["id"], "t": summary.get("t")},
                ))
            return {
                **make_result("complete", f"Observed {len(found_rows)} fresh matching track(s) across {len(visited)} vantage(s).",
                              facts=facts, candidates=found_rows, held_after=held),
                "selected": found_selected,
                "visited": visited,
            }
        status = "unknown" if visited else "blocked"
        msg = (f"No fresh matching track found after visiting {len(visited)} vantage(s)."
               if visited else "No planned viewing vantage was reachable.")
        rem = [dict(data)]
        if unvisited:
            rem = [{"vantages": unvisited, "selector": data["selector"],
                    "dwell_s": dwell_s, "stop_when_found": stop_when_found, "fresh_within_s": fresh_within_s}]
        return {**make_result(status, msg, facts=facts, remaining=rem, held_after=held), "visited": visited}

    if len(visited) == len(plan):
        return {
            **make_result("complete", f"Visited and observed all {len(visited)} vantage(s).",
                          facts=facts, held_after=held),
            "visited": visited,
        }
    status = "partial" if visited else "blocked"
    msg = f"Visited {len(visited)} of {len(plan)} vantage(s)."
    rem = [{"vantages": unvisited, "dwell_s": dwell_s, "stop_when_found": stop_when_found}] if unvisited else [dict(data)]
    return {**make_result(status, msg, facts=facts, remaining=rem, held_after=held), "visited": visited}
