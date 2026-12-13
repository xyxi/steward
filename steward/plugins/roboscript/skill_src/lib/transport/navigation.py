"""Closed-loop base navigation to a caller-supplied map pose or ordered waypoint route."""


def _nav_wrap_deg(angle_deg):
    rad = math.radians(float(angle_deg))
    return math.degrees(math.atan2(math.sin(rad), math.cos(rad)))


def _nav_outward_point(box, pt, clearance):
    """Push 2D point pt outward along box's nearest face normal to reach the given clearance."""
    _, cx, cy, yaw, hx, hy = box
    c, s = math.cos(yaw), math.sin(yaw)
    dx, dy = float(pt[0]) - cx, float(pt[1]) - cy
    lx = c * dx + s * dy
    ly = -s * dx + c * dy
    ex = max(abs(lx) - hx, 0.0)
    ey = max(abs(ly) - hy, 0.0)
    if ex > 1e-6 or ey > 1e-6:
        nx = (1.0 if lx >= 0.0 else -1.0) * ex
        ny = (1.0 if ly >= 0.0 else -1.0) * ey
        norm = math.hypot(nx, ny)
        nx, ny = nx / norm, ny / norm
        ux = max(-hx, min(hx, lx)) + nx * clearance
        uy = max(-hy, min(hy, ly)) + ny * clearance
    else:
        if (hx - abs(lx)) <= (hy - abs(ly)):
            ux = (hx + clearance) if lx >= 0.0 else -(hx + clearance)
            uy = ly
        else:
            ux = lx
            uy = (hy + clearance) if ly >= 0.0 else -(hy + clearance)
    return (cx + c * ux - s * uy, cy + s * ux + c * uy)


def _nav_safe_gap(snap):
    """Required clearance from obstacles, scaling monotonically with wide carried loads."""
    held = transport_held(snap)
    if not held or held == "unknown":
        return 0.40
    extra = 0.0
    for row in snap.get("objects") or ():
        if row.get("id") == held:
            sz = row.get("sizeM") or row.get("extentM") or ()
            if len(sz) >= 2:
                extra = min(0.06, max(0.0, max(float(sz[0]), float(sz[1])) / 2.0 - 0.14))
            break
    return 0.40 + extra


def _nav_parse_leg(raw, path, default_pos_tol, default_yaw_tol):
    if isinstance(raw, list) and len(raw) == 2 and all(_finite_number(v) for v in raw):
        raw = {"xy": raw}
    leg = parameter_fields(
        raw, path, required=("xy",), optional=("yaw_deg", "yaw_rad", "pos_tol_m", "yaw_tol_deg"),
    )
    if leg.get("yaw_deg") is not None and leg.get("yaw_rad") is not None:
        raise SkillError(f"{path}: pass yaw_deg or yaw_rad, not both")
    tx, ty = _parameter_xy(leg["xy"], f"{path}.xy")
    target_yaw_rad = None
    target_yaw_deg = None
    if leg.get("yaw_deg") is not None:
        target_yaw_deg = _nav_wrap_deg(_parameter_number(leg["yaw_deg"], f"{path}.yaw_deg"))
        target_yaw_rad = math.radians(target_yaw_deg)
    elif leg.get("yaw_rad") is not None:
        raw_rad = _parameter_number(leg["yaw_rad"], f"{path}.yaw_rad")
        target_yaw_rad = math.atan2(math.sin(raw_rad), math.cos(raw_rad))
        target_yaw_deg = math.degrees(target_yaw_rad)
    pos_tol = (default_pos_tol if leg.get("pos_tol_m") is None
               else _parameter_number(leg["pos_tol_m"], f"{path}.pos_tol_m", minimum=0.01))
    yaw_tol = (default_yaw_tol if leg.get("yaw_tol_deg") is None
               else _parameter_number(leg["yaw_tol_deg"], f"{path}.yaw_tol_deg", minimum=0.5))
    return {"xy": [tx, ty], "yaw_rad": target_yaw_rad, "yaw_deg": target_yaw_deg,
            "pos_tol_m": pos_tol, "yaw_tol_deg": yaw_tol, "raw": dict(leg)}


async def transport_move_base_run(ego, params):
    """Move the robot base to a map [x, y] or ordered waypoints, verifying measured residuals."""
    raw_params = params if isinstance(params, dict) else {}
    if "remaining" in raw_params and raw_params["remaining"] is not None:
        rem = raw_params["remaining"]
        if isinstance(rem, list) and rem and isinstance(rem[0], dict):
            raw_params = dict(rem[0])
        elif isinstance(rem, dict):
            raw_params = dict(rem)
        else:
            raise SkillError("params.remaining: expected a list containing the remaining move_base dict")
    data = parameter_fields(
        raw_params,
        "params",
        optional=("xy", "waypoints", "yaw_deg", "yaw_rad", "pos_tol_m", "yaw_tol_deg", "attempts", "require_held", "strict_clearance", "remaining"),
    )
    if data.get("xy") is None and data.get("waypoints") is None:
        raise SkillError("params: pass xy or waypoints")
    if data.get("yaw_deg") is not None and data.get("yaw_rad") is not None:
        raise SkillError("params: pass yaw_deg or yaw_rad, not both")
    if "require_held" in data and data["require_held"] is not None and type(data["require_held"]) is not bool:
        raise SkillError("params.require_held: expected a boolean")
    if "strict_clearance" in data and data["strict_clearance"] is not None and type(data["strict_clearance"]) is not bool:
        raise SkillError("params.strict_clearance: expected a boolean")
    require_held = bool(data.get("require_held"))
    strict_clearance = bool(data.get("strict_clearance"))
    default_pos_tol = (0.15 if data.get("pos_tol_m") is None
                       else _parameter_number(data["pos_tol_m"], "params.pos_tol_m", minimum=0.01))
    default_yaw_tol = (4.0 if data.get("yaw_tol_deg") is None
                       else _parameter_number(data["yaw_tol_deg"], "params.yaw_tol_deg", minimum=0.5))
    attempts = 3 if data.get("attempts") is None else transport_attempts(data["attempts"], "params.attempts", 1)

    legs = []
    if data.get("waypoints") is not None:
        raw_wps = data["waypoints"]
        if not isinstance(raw_wps, list) or not raw_wps:
            raise SkillError("params.waypoints: expected a non-empty list")
        for i, wp in enumerate(raw_wps):
            legs.append(_nav_parse_leg(wp, f"params.waypoints[{i}]", default_pos_tol, default_yaw_tol))
    if data.get("xy") is not None:
        final_raw = {"xy": data["xy"]}
        for key in ("yaw_deg", "yaw_rad", "pos_tol_m", "yaw_tol_deg"):
            if data.get(key) is not None:
                final_raw[key] = data[key]
        legs.append(_nav_parse_leg(final_raw, "params", default_pos_tol, default_yaw_tol))

    def measure(snap, leg):
        me = snap.get("self")
        if not isinstance(me, dict):
            return None
        raw_x, raw_y = me.get("x"), me.get("y")
        if not (_finite_number(raw_x) and _finite_number(raw_y)):
            return None
        raw_yaw = me.get("yawDeg")
        if leg["yaw_deg"] is not None and not _finite_number(raw_yaw):
            return None
        mx, my = float(raw_x), float(raw_y)
        myaw = float(raw_yaw) if _finite_number(raw_yaw) else 0.0
        tx, ty = leg["xy"]
        dpos = math.hypot(mx - tx, my - ty)
        dyaw = abs(_nav_wrap_deg(myaw - leg["yaw_deg"])) if leg["yaw_deg"] is not None else 0.0
        ok = dpos <= leg["pos_tol_m"] and (leg["yaw_deg"] is None or dyaw <= leg["yaw_tol_deg"])
        return mx, my, myaw, dpos, dyaw, ok

    snap = await ego.summary()
    held_start = transport_held(snap)
    if require_held and (not held_start or held_start == "unknown"):
        return make_result(
            "blocked",
            "require_held is set but the hand is not holding a verified track.",
            remaining=[dict(data)],
            held_after=held_start,
        )

    facts = []
    def rem_for(start_idx):
        if len(legs) == 1:
            return [dict(data)]
        item = {"waypoints": [leg_item["raw"] for leg_item in legs[start_idx:]],
                "pos_tol_m": default_pos_tol, "yaw_tol_deg": default_yaw_tol, "attempts": attempts,
                "require_held": require_held, "strict_clearance": strict_clearance}
        return [item]

    for idx, leg in enumerate(legs):
        measured = measure(snap, leg)
        if measured is None:
            return make_result(
                "unknown",
                "Robot self pose fields are missing from ego_summary.",
                facts=facts,
                remaining=[{"waypoints": [item["raw"] for item in legs[idx:]],
                            "require_held": require_held, "strict_clearance": strict_clearance}],
                held_after=transport_held(snap),
            )
        mx, my, myaw, dpos, dyaw, ok = measured
        if ok:
            facts.append(make_fact(
                f"Leg {idx + 1}/{len(legs)} already at ({mx:.3f}, {my:.3f}), yaw {myaw:.1f} deg.",
                "observed", {"method": "ego.summary", "t": snap.get("t")},
            ))
            continue

        tx, ty = leg["xy"]
        target_yaw_rad = leg["yaw_rad"]
        pos_tol = leg["pos_tol_m"]
        last_issues = []
        progressed = False
        leg_done = False
        detoured_leg = False
        escaped_leg = False
        for attempt in range(attempts):
            held_cur = transport_held(snap)
            skip_ids = {held_cur} if held_cur not in (None, "unknown") else ()
            fresh_boxes = transport_support_boxes(snap.get("objects") or (), exclude_ids=skip_ids)
            safe_gap = _nav_safe_gap(snap)
            kw = {"x": tx, "y": ty}
            if target_yaw_rad is not None:
                kw["yaw"] = round(target_yaw_rad, 4)
            receipt = await ego.predict("navigate", **kw)
            issues_str = " ".join(str(item) for item in (receipt.get("issues") or ())).lower()
            plan_path = (receipt.get("plan") or {}).get("path") or []
            min_gap, worst_pt, worst_box = transport_path_clearance(plan_path, fresh_boxes)
            # Mid-path grazing detour: when a valid path passes too close to an obstacle mid-way, step around it once.
            if (receipt.get("withinRiskLimit") and not detoured_leg and worst_box is not None
                    and worst_pt is not None and math.hypot(worst_pt[0] - tx, worst_pt[1] - ty) > 0.35
                    and (float(receipt.get("risk") or 0.0) >= 0.2 or "passes within" in issues_str or min_gap < safe_gap)):
                detour_rcpt = None
                for clear_d in (max(0.60, safe_gap + 0.14), max(0.75, safe_gap + 0.28), 1.15, 1.50):
                    wx, wy = _nav_outward_point(worst_box, worst_pt, clear_d)
                    if not transport_clear_of(fresh_boxes, wx, wy, safe_gap + 0.02):
                        continue
                    cand = await ego.predict("navigate", x=round(wx, 3), y=round(wy, 3))
                    if not cand.get("withinRiskLimit"):
                        continue
                    c_issues = " ".join(str(item) for item in (cand.get("issues") or ())).lower()
                    c_gap, _, _ = transport_path_clearance((cand.get("plan") or {}).get("path") or [], fresh_boxes)
                    if float(cand.get("risk") or 0.0) <= 0.05 and "passes within" not in c_issues and c_gap >= safe_gap:
                        detour_rcpt = cand
                        break
                if detour_rcpt is not None:
                    detoured_leg = True
                    ego.log(f"move_base leg {idx + 1}: taking mid-path clearance detour around {worst_box[0]} (gap {min_gap:.2f} m)")
                    try:
                        djob = await transport_finish(ego, detour_rcpt, 600.0, 6, 300.0)
                        if djob.get("state") == "succeeded":
                            progressed = True
                    except SkillError as exc:
                        ego.log(f"move_base leg {idx + 1}: detour refused: {str(exc)[:100]}")
                    await transport_sleep(ego, 0.3)
                    snap = await ego.summary()
                    if require_held and transport_held(snap) in (None, "unknown"):
                        return make_result(
                            "blocked",
                            f"Held track {held_start} was lost during clearance detour on leg {idx + 1}.",
                            facts=facts, remaining=rem_for(idx), held_after=transport_held(snap),
                        )
                    measured = measure(snap, leg)
                    if measured is not None:
                        mx, my, myaw, dpos, dyaw, ok = measured
                        if ok:
                            leg_done = True
                            break
                    held_cur = transport_held(snap)
                    skip_ids = {held_cur} if held_cur not in (None, "unknown") else ()
                    fresh_boxes = transport_support_boxes(snap.get("objects") or (), exclude_ids=skip_ids)
                    safe_gap = _nav_safe_gap(snap)
                    receipt = await ego.predict("navigate", **kw)
                    issues_str = " ".join(str(item) for item in (receipt.get("issues") or ())).lower()
                    plan_path = (receipt.get("plan") or {}).get("path") or []
                    min_gap, worst_pt, worst_box = transport_path_clearance(plan_path, fresh_boxes)
            # Dead-end start escape: if stuck tight against an obstacle with no path, step clear first.
            if (not receipt.get("withinRiskLimit") and not escaped_leg
                    and "no collision-free path" in issues_str and fresh_boxes):
                start_gap, _, near_box = transport_path_clearance([[mx, my]], fresh_boxes)
                if near_box is not None and start_gap < safe_gap + 0.06:
                    for esc_d in (max(0.55, safe_gap + 0.12), max(0.72, safe_gap + 0.28)):
                        ex, ey = _nav_outward_point(near_box, (mx, my), esc_d)
                        esc = await ego.predict("navigate", x=round(ex, 3), y=round(ey, 3))
                        esc_issues = " ".join(str(item) for item in (esc.get("issues") or ())).lower()
                        esc_ok = bool(esc.get("withinRiskLimit")) and (
                            (not strict_clearance)
                            or (float(esc.get("risk") or 0.0) <= 0.05 and "passes within" not in esc_issues)
                        )
                        if esc_ok:
                            escaped_leg = True
                            ego.log(f"move_base leg {idx + 1}: stepping clear of {near_box[0]} before retrying")
                            try:
                                ejob = await transport_finish(ego, esc, 600.0, 6, 300.0)
                                if ejob.get("state") == "succeeded":
                                    progressed = True
                            except SkillError:
                                pass
                            await transport_sleep(ego, 0.3)
                            snap = await ego.summary()
                            if require_held and transport_held(snap) in (None, "unknown"):
                                return make_result(
                                    "blocked",
                                    f"Held track {held_start} was lost during escape step on leg {idx + 1}.",
                                    facts=facts, remaining=rem_for(idx), held_after=transport_held(snap),
                                )
                            measured = measure(snap, leg)
                            if measured is not None:
                                mx, my, myaw, dpos, dyaw, ok = measured
                                if ok:
                                    leg_done = True
                                    break
                            held_cur = transport_held(snap)
                            skip_ids = {held_cur} if held_cur not in (None, "unknown") else ()
                            fresh_boxes = transport_support_boxes(snap.get("objects") or (), exclude_ids=skip_ids)
                            safe_gap = _nav_safe_gap(snap)
                            receipt = await ego.predict("navigate", **kw)
                            issues_str = " ".join(str(item) for item in (receipt.get("issues") or ())).lower()
                            plan_path = (receipt.get("plan") or {}).get("path") or []
                            min_gap, worst_pt, worst_box = transport_path_clearance(plan_path, fresh_boxes)
                            break
                    if leg_done:
                        break
            clean_ok = (
                (not strict_clearance)
                and bool(receipt.get("withinRiskLimit")) and not (receipt.get("issues") or ())
                and float(receipt.get("risk") or 0.0) <= 0.05
                and min_gap >= (safe_gap if require_held else max(0.36, safe_gap - 0.04))
            )
            needs_nudge = (not clean_ok) and (
                (not receipt.get("withinRiskLimit"))
                or (float(receipt.get("risk") or 0.0) >= 0.2 and "passes within" in issues_str)
                or ((strict_clearance or require_held) and (float(receipt.get("risk") or 0.0) > 0.05 or "passes within" in issues_str))
                or (min_gap < safe_gap and worst_pt is not None and math.hypot(worst_pt[0] - tx, worst_pt[1] - ty) <= 0.35)
            )
            if needs_nudge:
                orig_ok = bool(receipt.get("withinRiskLimit"))
                last_issues = list(receipt.get("issues") or [])[:3]
                ego.log(f"move_base leg {idx + 1} attempt {attempt + 1}: probing standoff nudge ({last_issues})")
                max_step = min(pos_tol * 0.95, max(0.04, pos_tol - 0.02))
                steps = [min(0.10, max_step)]
                if max_step > steps[0] + 0.01:
                    steps.append(max_step)
                nudged = None
                nudged_clean = False
                nudged_meta = None
                dirs = []
                if worst_box is not None:
                    ox, oy = _nav_outward_point(worst_box, (tx, ty), safe_gap + 0.05)
                    od = math.hypot(ox - tx, oy - ty)
                    if od > 1e-4:
                        dirs.append(((ox - tx) / od, (oy - ty) / od))
                dirs.extend(((1.0, 0.0), (-1.0, 0.0), (0.0, 1.0), (0.0, -1.0)))
                for step in steps:
                    for ux, uy in dirs:
                        cand = await ego.predict("navigate", x=round(tx + ux * step, 3), y=round(ty + uy * step, 3),
                                                 **({"yaw": round(target_yaw_rad, 4)} if target_yaw_rad is not None else {}))
                        if not cand.get("withinRiskLimit"):
                            continue
                        c_issues = " ".join(str(item) for item in (cand.get("issues") or ())).lower()
                        c_gap, _, _ = transport_path_clearance((cand.get("plan") or {}).get("path") or [], fresh_boxes)
                        if float(cand.get("risk") or 0.0) <= 0.05 and "passes within" not in c_issues and c_gap >= safe_gap:
                            nudged = cand
                            nudged_clean = True
                            nudged_meta = (c_issues, c_gap)
                            break
                        if not orig_ok and nudged is None:
                            nudged = cand
                            nudged_meta = (c_issues, c_gap)
                    if nudged_clean:
                        break
                if nudged is not None and (nudged_clean or not strict_clearance):
                    receipt = nudged
                    if nudged_meta is not None:
                        issues_str, min_gap = nudged_meta
                elif not orig_ok and not strict_clearance:
                    break
            if strict_clearance and (
                not receipt.get("withinRiskLimit")
                or float(receipt.get("risk") or 0.0) > 0.05
                or "passes within" in issues_str
                or min_gap < safe_gap
            ):
                if min_gap < safe_gap:
                    reason = f"path clearance {min_gap:.2f} m below {safe_gap:.2f} m"
                elif not receipt.get("withinRiskLimit"):
                    reason = "navigate exceeds risk limit"
                else:
                    reason = f"navigate risk {float(receipt.get('risk') or 0.0):.2f} exceeds strict clearance limit"
                last_issues = list(receipt.get("issues") or [reason])[:3]
                ego.log(f"move_base leg {idx + 1} attempt {attempt + 1}: strict_clearance refused ({last_issues[0]})")
                break
            try:
                job = await transport_finish(ego, receipt, 600.0, 6, 300.0)
            except SkillError as exc:
                last_issues = [str(exc)[:140]]
                ego.log(f"move_base leg {idx + 1} attempt {attempt + 1}: execute refused: {last_issues[0]}")
                snap = await ego.summary()
                if require_held and transport_held(snap) in (None, "unknown"):
                    return make_result(
                        "blocked",
                        f"Held track {held_start} was lost during leg {idx + 1}.",
                        facts=facts,
                        remaining=rem_for(idx),
                        held_after=transport_held(snap),
                    )
                measured = measure(snap, leg)
                if measured is not None:
                    mx, my, myaw, dpos, dyaw, ok = measured
                    if ok:
                        leg_done = True
                        break
                continue
            if job.get("state") == "succeeded":
                last_issues = []
                progressed = True
            else:
                last_issues = [str(job.get("message") or job.get("state"))[:140]]
                ego.log(f"move_base leg {idx + 1} attempt {attempt + 1}: {job.get('state')}: {last_issues[0]}")
            await transport_sleep(ego, 0.5)
            snap = await ego.summary()
            if require_held and transport_held(snap) in (None, "unknown"):
                return make_result(
                    "blocked",
                    f"Held track {held_start} was lost during leg {idx + 1}.",
                    facts=facts,
                    remaining=rem_for(idx),
                    held_after=transport_held(snap),
                )
            measured = measure(snap, leg)
            if measured is None:
                return make_result(
                    "unknown",
                    "Robot self pose fields were unavailable after navigation.",
                    facts=facts,
                    remaining=rem_for(idx),
                    held_after=transport_held(snap),
                )
            mx, my, myaw, dpos, dyaw, ok = measured
            if ok:
                leg_done = True
                break

        if not leg_done:
            facts.append(make_fact(
                f"Leg {idx + 1}/{len(legs)} ended at ({mx:.3f}, {my:.3f}), yaw {myaw:.1f} deg (err {dpos:.3f} m, {dyaw:.1f} deg).",
                "observed", {"method": "ego.summary", "t": snap.get("t")},
            ))
            detail = f"Leg {idx + 1}/{len(legs)} residual is {dpos:.3f} m, {dyaw:.1f} deg."
            if last_issues:
                detail += f" Last issues: {last_issues}"
            status = "blocked" if (last_issues and not progressed and idx == 0) else "partial"
            return make_result(status, detail, facts=facts, remaining=rem_for(idx), held_after=transport_held(snap))
        facts.append(make_fact(
            f"Leg {idx + 1}/{len(legs)} reached ({mx:.3f}, {my:.3f}), yaw {myaw:.1f} deg (err {dpos:.3f} m, {dyaw:.1f} deg).",
            "observed", {"method": "ego.summary", "t": snap.get("t")},
        ))

    return make_result(
        "complete",
        f"Base reached all {len(legs)} requested pose(s) within tolerances.",
        facts=facts,
        held_after=transport_held(snap),
    )
