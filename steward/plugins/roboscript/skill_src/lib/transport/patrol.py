"""General station-patrol and safe non-contact inspection recipe skill."""


def _patrol_parse_station(raw, path):
    """Parse one station entry: selector, bare [x, y], map point, or {station, target?, standoff_m?}."""
    if isinstance(raw, str):
        raw = transport_load_object(raw, path)
    if isinstance(raw, str):
        return {"station": transport_selector(raw, path), "target": None, "standoff_m": None}
    if isinstance(raw, (list, tuple)):
        xy = _parameter_xy(list(raw), path)
        return {"station": {"frame": "map", "xy": xy}, "target": None, "standoff_m": None}
    if not isinstance(raw, dict):
        raise SkillError(f"{path}: expected a selector, [x, y], or station object")
    if "station" in raw:
        spec = parameter_fields(raw, path, required=("station",), optional=("target", "standoff_m"))
        st = spec["station"]
        if isinstance(st, (list, tuple)):
            station = {"frame": "map", "xy": _parameter_xy(list(st), f"{path}.station")}
        elif isinstance(st, dict) and ("xy" in st or "frame" in st):
            station = _validate_point(st, f"{path}.station")
        else:
            station = transport_selector(st, f"{path}.station")
        target = transport_selector(spec["target"], f"{path}.target") if spec.get("target") is not None else None
        standoff = (
            None if spec.get("standoff_m") is None
            else _parameter_number(spec["standoff_m"], f"{path}.standoff_m", minimum=0.65, maximum=2.6)
        )
        return {"station": station, "target": target, "standoff_m": standoff}
    if "xy" in raw or "frame" in raw:
        return {"station": _validate_point(raw, path), "target": None, "standoff_m": None}
    return {"station": transport_selector(raw, path), "target": None, "standoff_m": None}


def _patrol_inflated_obstacles(summary, clear_of_sels, exclude_ids=()):
    """Collect remembered obstacle regions with uncertainty inflation for safe non-contact transit."""
    skip = set(exclude_ids or ())
    raw_regions = transport_remember_boxes(summary.get("objects") or (), exclude_ids=skip)
    by_id = {row.get("id"): row for row in (summary.get("objects") or ()) if row.get("id")}
    seen_ids = {r[0] for r in raw_regions}
    for sel in clear_of_sels:
        for row in resolve_selector(summary, sel).get("candidates") or ():
            rid = row.get("id")
            if not rid or rid in skip or rid in seen_ids:
                continue
            pos = row.get("position") or ()
            sz = row.get("sizeM") or row.get("extentM") or ()
            if len(pos) >= 2 and len(sz) >= 2:
                raw_regions.append((
                    rid, float(pos[0]), float(pos[1]),
                    math.radians(float(row.get("yawDeg") or 0.0)),
                    max(float(sz[0]) / 2.0, 0.08), max(float(sz[1]) / 2.0, 0.08),
                ))
                seen_ids.add(rid)
    inflated = []
    for rid, cx, cy, yaw, hx, hy in raw_regions:
        row = by_id.get(rid) or {}
        unc = float(row.get("uncertaintyM") or 0.0)
        # Inflate uncertain partial-view footprints so standoffs never clip true edges.
        pad = min(0.24, max(0.0, unc * 2.5 + (0.14 if unc >= 0.03 else 0.0)))
        inflated.append((rid, cx, cy, yaw, hx + pad, hy + pad))
    return inflated


def _patrol_detour_waypoints(me_xy, goal_xy, worst_region, regions, clearance_m):
    """Generate 1-2 open-aisle intermediate waypoints around a blocking obstacle region."""
    if worst_region is None:
        return []
    _, cx, cy, yaw, hx, hy = worst_region
    c, s = math.cos(yaw), math.sin(yaw)
    pad = max(float(clearance_m), 0.58) + 0.24
    mid_x = (me_xy[0] + goal_xy[0]) / 2.0
    mid_y = (me_xy[1] + goal_xy[1]) / 2.0
    # Candidate waypoints: open-aisle corridor points off the obstacle plus its 4 sides/corners.
    world_pts = [
        (mid_x, cy - (hy + pad)), (mid_x, cy + (hy + pad)),
        (cx - (hx + pad), mid_y), (cx + (hx + pad), mid_y),
    ]
    local_pts = (
        (hx + pad, 0.0), (-(hx + pad), 0.0),
        (0.0, hy + pad), (0.0, -(hy + pad)),
        (hx + pad, hy + pad), (hx + pad, -(hy + pad)),
        (-(hx + pad), hy + pad), (-(hx + pad), -(hy + pad)),
    )
    for lx, ly in local_pts:
        world_pts.append((cx + c * lx - s * ly, cy + s * lx + c * ly))
    cands = []
    seen = set()
    for wx, wy in world_pts:
        key = (round(wx, 2), round(wy, 2))
        if key in seen:
            continue
        seen.add(key)
        if math.hypot(wx - me_xy[0], wy - me_xy[1]) < 0.35:
            continue
        if not transport_clear_of(regions, wx, wy, max(0.44, float(clearance_m) - 0.12)):
            continue
        seg_gap, _, _ = transport_path_clearance([me_xy, (wx, wy), goal_xy], regions)
        if seg_gap < max(0.40, float(clearance_m) - 0.18):
            continue
        cost = math.hypot(wx - me_xy[0], wy - me_xy[1]) + math.hypot(goal_xy[0] - wx, goal_xy[1] - wy)
        cands.append((cost, round(wx, 3), round(wy, 3)))
    cands.sort(key=lambda item: item[0])
    return [(wx, wy) for _, wx, wy in cands[:4]]


def _patrol_station_spots(summary, center_xy, station_row, standoff_m, clearance_m, regions):
    """Generate ordered obstacle-clear inspection viewpoints facing center_xy, prioritizing cardinal broadsides."""
    cx, cy = float(center_xy[0]), float(center_xy[1])
    me = summary.get("self") or {}
    mx = float(me.get("x", cx))
    my = float(me.get("y", cy - 1.5))
    base_ang = math.atan2(my - cy, mx - cx)
    sz = (station_row or {}).get("sizeM") or (station_row or {}).get("extentM") or ()
    hx = float(sz[0]) / 2.0 if len(sz) >= 1 and _finite_number(sz[0]) else 0.0
    hy = float(sz[1]) / 2.0 if len(sz) >= 2 and _finite_number(sz[1]) else 0.0
    syaw = math.radians(float((station_row or {}).get("yawDeg") or 0.0))
    diag_r = math.hypot(hx, hy)
    raw_unc = (station_row or {}).get("uncertaintyM")
    unc = max(0.0, float(raw_unc)) if _finite_number(raw_unc) else 0.0
    unc_pad = min(float(clearance_m) * 0.25, unc * 3.0) if unc > 0.0 else 0.0
    eff_edge_clear = float(clearance_m)

    # Order cardinal face normals first (broadsides yield shortest center-to-robot standoff at full clearance).
    if hx > 0.0 and hy > 0.0:
        broadsides = (syaw + math.pi / 2.0, syaw - math.pi / 2.0) if hx >= hy else (syaw, syaw + math.pi)
        ends = (syaw, syaw + math.pi) if hx >= hy else (syaw + math.pi / 2.0, syaw - math.pi / 2.0)
        cardinals = sorted((transport_wrap(a) for a in broadsides), key=lambda a: abs(transport_wrap(a - base_ang)))
        cardinals += sorted((transport_wrap(a) for a in ends), key=lambda a: abs(transport_wrap(a - base_ang)))
    else:
        cardinals = []
    obliques = [transport_wrap(base_ang + off) for off in (0.0, 0.35, -0.35, 0.75, -0.75, 1.25, -1.25, 1.85, -1.85, 2.45, -2.45, math.pi)]
    angles = cardinals + obliques

    obs_cap = max(float(standoff_m) + 0.15, 1.55)
    strict_spots = []
    relaxed_spots = []
    seen = set()
    for scale in (1.0, 1.15, 1.32):
        for ang in angles:
            rel = ang - syaw
            if hx > 0.0 and hy > 0.0:
                # Exact ray-to-oriented-rectangle boundary distance (avoids L1 diagonal over-inflation).
                edge_r = min(hx / max(abs(math.cos(rel)), 1e-6), hy / max(abs(math.sin(rel)), 1e-6), diag_r)
            else:
                edge_r = 0.0
            rad = max(float(standoff_m), edge_r + unc_pad + eff_edge_clear) * scale
            vx = round(cx + rad * math.cos(ang), 3)
            vy = round(cy + rad * math.sin(ang), 3)
            key = (round(vx, 2), round(vy, 2))
            if key in seen:
                continue
            seen.add(key)
            vyaw = round(math.atan2(cy - vy, cx - vx), 4)
            rank = (rad > obs_cap, round(rad, 2), abs(transport_wrap(ang - base_ang)))
            if transport_clear_of(regions, vx, vy, float(clearance_m)):
                strict_spots.append((rank, (vx, vy, vyaw)))
            elif transport_clear_of(regions, vx, vy, max(0.46, float(clearance_m) - 0.16)):
                relaxed_spots.append((rank, (vx, vy, vyaw)))
    strict_spots.sort(key=lambda item: item[0])
    relaxed_spots.sort(key=lambda item: item[0])
    return [spot for _, spot in strict_spots] + [spot for _, spot in relaxed_spots]


async def _patrol_navigate_safe(ego, summary, goal_x, goal_y, goal_yaw, regions, clearance_m):
    """Navigate to (goal_x, goal_y, goal_yaw) with path-clearance gating and automatic open-aisle detour."""
    # Hard clearance floor: robot base radius (~0.26 m) + 0.20 m arm-swing safety margin around corners.
    min_safe_gap = 0.46
    path_min = max(min_safe_gap, float(clearance_m) - 0.18)
    leg_min = max(min_safe_gap, path_min - 0.02)
    receipt = await ego.predict("navigate", x=goal_x, y=goal_y, yaw=goal_yaw)
    issues_txt = " ".join(str(item) for item in (receipt.get("issues") or ())).lower()
    risk_val = float(receipt.get("risk") or 0.0)
    path = (receipt.get("plan") or {}).get("path") or []
    p_gap, _, worst_region = transport_path_clearance(path, regions)
    if receipt.get("withinRiskLimit") and risk_val <= 0.05 and "passes within" not in issues_txt and p_gap >= path_min:
        try:
            job = await transport_finish(ego, receipt, 600.0, 6, 300.0)
        except SkillError as exc:
            ego.log(f"patrol: navigate refused: {str(exc)[:120]}")
            return False, receipt, False
        return job.get("state") == "succeeded", receipt, job.get("state") == "succeeded"

    # Direct path is risky or grazes an obstacle: try a 2-leg open-aisle detour around worst_region.
    me = summary.get("self") or {}
    me_xy = (float(me.get("x", 0.0)), float(me.get("y", 0.0)))
    if worst_region is None and regions:
        _, _, worst_region = transport_path_clearance([me_xy, (goal_x, goal_y)], regions)
    detours = _patrol_detour_waypoints(me_xy, (goal_x, goal_y), worst_region, regions, clearance_m)
    moved = False
    for wx, wy in detours:
        wyaw = round(math.atan2(goal_y - wy, goal_x - wx), 4)
        leg1 = await ego.predict("navigate", x=wx, y=wy, yaw=wyaw)
        if not leg1.get("withinRiskLimit") or float(leg1.get("risk") or 0.0) > 0.05:
            continue
        leg1_issues = " ".join(str(item) for item in (leg1.get("issues") or ())).lower()
        g1, _, _ = transport_path_clearance((leg1.get("plan") or {}).get("path") or [], regions)
        if "passes within" in leg1_issues or g1 < leg_min:
            continue
        try:
            j1 = await transport_finish(ego, leg1, 600.0, 6, 300.0)
        except SkillError:
            continue
        if j1.get("state") != "succeeded":
            continue
        moved = True
        leg2 = await ego.predict("navigate", x=goal_x, y=goal_y, yaw=goal_yaw)
        if not leg2.get("withinRiskLimit") or float(leg2.get("risk") or 0.0) > 0.05:
            return False, leg2, moved
        leg2_issues = " ".join(str(item) for item in (leg2.get("issues") or ())).lower()
        g2, _, _ = transport_path_clearance((leg2.get("plan") or {}).get("path") or [], regions)
        if "passes within" in leg2_issues or g2 < leg_min:
            return False, leg2, moved
        try:
            j2 = await transport_finish(ego, leg2, 600.0, 6, 300.0)
        except SkillError:
            return False, leg2, moved
        if j2.get("state") == "succeeded":
            return True, leg2, moved
        return False, leg2, moved
    return False, receipt, moved


def _patrol_station_items(summary, station_row, fresh_within_s=12.0):
    """Summarize freshly visible items resting on or near a station support."""
    if station_row is None:
        return []
    sid = station_row.get("id")
    items = []
    for row in summary.get("objects") or ():
        rid = row.get("id")
        if not rid or rid == sid or row.get("existence", 1.0) < 0.5:
            continue
        seen_ago = row.get("lastSeenAgoS")
        if seen_ago is not None and float(seen_ago) > float(fresh_within_s):
            continue
        if row.get("on") == sid or support_matches(row, [station_row], allow_inferred=True):
            items.append({
                "id": rid,
                "category": row.get("category"),
                "color": row.get("color"),
                "position": row.get("position"),
                "on": row.get("on"),
            })
    return items


async def transport_patrol_stations_run(ego, params):
    """Visit and visually inspect a list of stations in order while keeping wide obstacle clearance."""
    raw_params = dict(params) if isinstance(params, dict) else {}
    if "remaining" in raw_params and raw_params["remaining"] is not None:
        rem = raw_params["remaining"]
        if isinstance(rem, list) and rem and isinstance(rem[0], dict):
            base = dict(rem[0])
        elif isinstance(rem, dict):
            base = dict(rem)
        else:
            raise SkillError("params.remaining: expected a list containing the remaining patrol_stations dict")
        # Honor explicit top-level tuning overrides without clobbering the saved unfinished stations list.
        for key in ("standoff_m", "clearance_m", "dwell_s", "attempts", "clear_of"):
            if raw_params.get(key) is not None:
                base[key] = raw_params[key]
        raw_params = base
    data = parameter_fields(
        raw_params,
        "params",
        required=("stations",),
        optional=("standoff_m", "clearance_m", "clear_of", "dwell_s", "attempts", "remaining"),
    )
    raw_stations = data["stations"]
    if not isinstance(raw_stations, list) or not raw_stations:
        raise SkillError("params.stations: expected a non-empty list")
    parsed_stations = [_patrol_parse_station(s, f"params.stations[{i}]") for i, s in enumerate(raw_stations)]
    standoff_m = 1.35 if data.get("standoff_m") is None else _parameter_number(
        data["standoff_m"], "params.standoff_m", minimum=0.65, maximum=2.6,
    )
    clearance_m = 0.72 if data.get("clearance_m") is None else _parameter_number(
        data["clearance_m"], "params.clearance_m", minimum=0.45, maximum=1.5,
    )
    clear_of_sels = []
    if data.get("clear_of") is not None:
        clear_of_sels = transport_selector_list(data["clear_of"], "params.clear_of")
    dwell_s = 1.0 if data.get("dwell_s") is None else _parameter_number(
        data["dwell_s"], "params.dwell_s", minimum=0.0, maximum=5.0,
    )
    attempts = 3 if data.get("attempts") is None else transport_attempts(data["attempts"], "params.attempts", 3)

    visited = []
    facts = []
    for idx, spec in enumerate(parsed_stations):
        summary = await ego.summary()
        st_spec = spec["station"]
        station_row = None
        center_xy = None
        if isinstance(st_spec, dict) and ("xy" in st_spec or "frame" in st_spec):
            center_xy = list(st_spec["xy"])
            # Bind nearby floor-standing support track so map-point standoffs still clear true support extents.
            best_d = 0.65
            for row in summary.get("objects") or ():
                if row.get("existence", 1.0) < 0.5 or row.get("on") is not None:
                    continue
                if row.get("category") in ("wall", "floor", "ceiling", "room"):
                    continue
                affs = set(row.get("affordances") or ())
                if "graspable" in affs and "support-surface" not in affs:
                    continue
                rpos = row.get("position") or ()
                rsz = row.get("sizeM") or row.get("extentM") or ()
                if (len(rpos) < 2 or len(rsz) < 2
                        or not (_finite_number(rpos[0]) and _finite_number(rpos[1])
                                and _finite_number(rsz[0]) and _finite_number(rsz[1]))):
                    continue
                sx, sy = float(rsz[0]), float(rsz[1])
                sz = float(rsz[2]) if len(rsz) >= 3 and _finite_number(rsz[2]) else 0.50
                if max(sx, sy) < 0.35 or min(sx, sy) < 0.18 or (max(sx, sy) >= 4.0 and sz <= 0.15):
                    continue
                dist = math.hypot(float(rpos[0]) - center_xy[0], float(rpos[1]) - center_xy[1])
                if dist < best_d:
                    best_d = dist
                    station_row = row
        else:
            resolved = resolve_selector(summary, st_spec)
            station_row = resolved.get("selected")
            if station_row is None and not resolved.get("candidates"):
                # Safe in-place scan only; never trigger un-gated room touring during non-contact patrol.
                try:
                    await _explore(ego)
                except SkillError:
                    await transport_observe(ego)
                summary = await ego.summary()
                resolved = resolve_selector(summary, st_spec)
                station_row = resolved.get("selected")
            if station_row is None:
                rem_payload = dict(data)
                rem_payload["stations"] = raw_stations[idx:]
                status = "partial" if visited else ("ambiguous" if resolved.get("candidates") else "unknown")
                msg = (f"Station {idx + 1} was ambiguous; select one candidate."
                       if resolved.get("candidates") else f"Station {idx + 1} was not found.")
                return {
                    **make_result(
                        status, msg, facts=facts, candidates=resolved.get("candidates") or (),
                        remaining=[rem_payload], held_after=transport_held(summary),
                    ),
                    "visited": visited,
                }
            center_xy = _object_xy(station_row)
            if center_xy is None:
                rem_payload = dict(data)
                rem_payload["stations"] = raw_stations[idx:]
                return {
                    **make_result(
                        "partial" if visited else "unknown",
                        f"Station {station_row['id']} has no map position.",
                        facts=facts, remaining=[rem_payload], held_after=transport_held(summary),
                    ),
                    "visited": visited,
                }

        st_standoff = spec["standoff_m"] if spec["standoff_m"] is not None else standoff_m
        arrived = False
        chosen_pose = None
        for try_idx in range(attempts):
            summary = await ego.summary()
            if station_row is not None:
                refreshed = resolve_selector(summary, {"id": station_row["id"]}).get("selected")
                if refreshed is not None:
                    station_row = refreshed
                    center_xy = _object_xy(station_row) or center_xy
            held_cur = transport_held(summary)
            skip_ids = {held_cur} if held_cur not in (None, "unknown") else ()
            regions = _patrol_inflated_obstacles(summary, clear_of_sels, exclude_ids=skip_ids)
            eff_clear = clearance_m
            spots = _patrol_station_spots(summary, center_xy, station_row, st_standoff, eff_clear, regions)
            for vx, vy, vyaw in spots[:12]:
                ok, _, moved = await _patrol_navigate_safe(ego, summary, vx, vy, vyaw, regions, eff_clear)
                if ok:
                    arrived = True
                    chosen_pose = [vx, vy, vyaw]
                    break
                if moved:
                    break
            if arrived:
                break
        if not arrived:
            snap = await ego.summary()
            rem_payload = dict(data)
            rem_payload["stations"] = raw_stations[idx:]
            return {
                **make_result(
                    "partial" if visited else "blocked",
                    f"Could not reach a safe standoff for station {idx + 1}.",
                    facts=facts, remaining=[rem_payload], held_after=transport_held(snap),
                ),
                "visited": visited,
            }

        if dwell_s > 0.0:
            await transport_sleep(ego, dwell_s)
        await transport_observe(ego)
        snap = await ego.summary()
        if station_row is not None:
            station_row = resolve_selector(snap, {"id": station_row["id"]}).get("selected") or station_row
            center_xy = _object_xy(station_row) or center_xy
        # If initial uncertainty forced a distant standoff, step in once to a closer safe broadside vantage.
        actual_d = math.hypot(chosen_pose[0] - center_xy[0], chosen_pose[1] - center_xy[1]) if chosen_pose else 0.0
        if chosen_pose is not None and actual_d > max(st_standoff + 0.15, 1.55):
            held_cur = transport_held(snap)
            skip_ids = {held_cur} if held_cur not in (None, "unknown") else ()
            fresh_regions = _patrol_inflated_obstacles(snap, clear_of_sels, exclude_ids=skip_ids)
            closer_spots = [
                sp for sp in _patrol_station_spots(snap, center_xy, station_row, st_standoff, clearance_m, fresh_regions)
                if math.hypot(sp[0] - center_xy[0], sp[1] - center_xy[1]) < actual_d - 0.15
            ]
            for vx, vy, vyaw in closer_spots[:4]:
                ok_in, _, moved_in = await _patrol_navigate_safe(ego, snap, vx, vy, vyaw, fresh_regions, clearance_m)
                if ok_in:
                    chosen_pose = [vx, vy, vyaw]
                    if dwell_s > 0.0:
                        await transport_sleep(ego, min(dwell_s, 0.8))
                    await transport_observe(ego)
                    snap = await ego.summary()
                    if station_row is not None:
                        station_row = resolve_selector(snap, {"id": station_row["id"]}).get("selected") or station_row
                    break
                if moved_in:
                    snap = await ego.summary()
                    break
        target_matches = []
        if spec["target"] is not None:
            t_res = resolve_selector(snap, spec["target"])
            fresh_t = [
                r for r in t_res["candidates"]
                if r.get("lastSeenAgoS") is None or float(r.get("lastSeenAgoS")) <= 12.0
            ]
            if not fresh_t and t_res["candidates"]:
                try:
                    await ego.inspect(t_res["candidates"][0]["id"])
                    await transport_observe(ego)
                    snap = await ego.summary()
                    t_res = resolve_selector(snap, spec["target"])
                    fresh_t = [
                        r for r in t_res["candidates"]
                        if r.get("lastSeenAgoS") is None or float(r.get("lastSeenAgoS")) <= 12.0
                    ]
                except Exception:  # noqa: BLE001
                    pass
            target_matches = [
                {"id": r["id"], "category": r.get("category"), "color": r.get("color"), "position": r.get("position")}
                for r in fresh_t
            ]
        seen_items = _patrol_station_items(snap, station_row)
        if not seen_items and station_row is not None and spec["target"] is None:
            try:
                await ego.inspect(station_row["id"])
                await transport_observe(ego)
                snap = await ego.summary()
                station_row = resolve_selector(snap, {"id": station_row["id"]}).get("selected") or station_row
                seen_items = _patrol_station_items(snap, station_row)
            except Exception:  # noqa: BLE001
                pass
        entry = {
            "index": idx,
            "station_id": station_row["id"] if station_row is not None else None,
            "at": chosen_pose[:2] if chosen_pose else None,
            "seen_items": seen_items,
        }
        if spec["target"] is not None:
            entry["target_matches"] = target_matches
        visited.append(entry)
        st_label = station_row["id"] if station_row is not None else f"point {center_xy}"
        facts.append(make_fact(
            f"Inspected station {st_label} from standoff {chosen_pose[:2]}; saw {len(seen_items)} fresh item(s).",
            "observed", {"method": "ego.summary", "id": entry["station_id"], "t": snap.get("t")},
        ))

    final_snap = await ego.summary()
    return {
        **make_result(
            "complete",
            f"Safely inspected all {len(visited)} station(s).",
            facts=facts, held_after=transport_held(final_snap),
        ),
        "visited": visited,
    }
