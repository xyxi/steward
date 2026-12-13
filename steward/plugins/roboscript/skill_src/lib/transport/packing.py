"""General container packing, loaded-transit delivery, optional unloading, and empty return recipe."""


def _pack_default_slots(container, count):
    """Compute evenly spaced centreline offsets along the container's longer horizontal axis."""
    size = container.get("extentM") or container.get("sizeM") or [0.30, 0.24, 0.06]
    sx = float(size[0]) if len(size) >= 1 and _finite_number(size[0]) else 0.30
    sy = float(size[1]) if len(size) >= 2 and _finite_number(size[1]) else 0.24
    if count <= 1:
        return [[0.0, 0.0]]
    along_x = sx >= sy
    span = sx if along_x else sy
    # Keep inner items symmetric along centreline and safely inset from short ends.
    half_reach = max(0.04, min(span * 0.25, span / 2.0 - 0.08))
    slots = []
    for i in range(count):
        frac = -1.0 + 2.0 * i / (count - 1)
        coord = round(frac * half_reach, 3)
        slots.append([coord, 0.0] if along_x else [0.0, coord])
    return slots


async def _pack_approach_broadside(ego, dest_sel):
    """Best-effort pre-positioning to destination's nearest broadside so loaded reach is minimal."""
    snap = await ego.summary()
    dest = resolve_selector(snap, dest_sel).get("selected")
    if dest is None:
        return
    pos = dest.get("position") or ()
    size = dest.get("extentM") or dest.get("sizeM") or ()
    me = snap.get("self") or {}
    if len(pos) < 2 or len(size) < 2 or not (_finite_number(me.get("x")) and _finite_number(me.get("y"))):
        return
    sx, sy = float(size[0]), float(size[1])
    if max(sx, sy) < 0.45:
        return
    cx, cy = float(pos[0]), float(pos[1])
    mx, my = float(me["x"]), float(me["y"])
    yaw = math.radians(float(dest.get("yawDeg") or 0.0))
    c, s = math.cos(yaw), math.sin(yaw)
    hx, hy = sx / 2.0, sy / 2.0
    # Broadside normal faces across the shorter horizontal dimension to minimize arm reach to centre.
    if sx >= sy:
        ly_me = -s * (mx - cx) + c * (my - cy)
        signs = (1.0, -1.0) if ly_me >= 0.0 else (-1.0, 1.0)
        stand = hy + 0.56
        normals = [(0.0, sg * stand) for sg in signs]
    else:
        lx_me = c * (mx - cx) + s * (my - cy)
        signs = (1.0, -1.0) if lx_me >= 0.0 else (-1.0, 1.0)
        stand = hx + 0.56
        normals = [(sg * stand, 0.0) for sg in signs]
    held_cur = transport_held(snap)
    skip_ids = {held_cur} if held_cur not in (None, "unknown") else ()
    boxes = transport_support_boxes(snap.get("objects") or (), exclude_ids=skip_ids)
    for lx, ly in normals:
        wx = cx + c * lx - s * ly
        wy = cy + s * lx + c * ly
        if math.hypot(wx - mx, wy - my) <= 0.30:
            return
        if boxes and not transport_clear_of(boxes, wx, wy, 0.46):
            continue
        nav_yaw = math.atan2(cy - wy, cx - wx)
        receipt = await ego.predict("navigate", x=round(wx, 3), y=round(wy, 3), yaw=round(nav_yaw, 4))
        if not receipt.get("withinRiskLimit") or float(receipt.get("risk") or 0.0) > 0.08:
            continue
        p_gap, _, _ = transport_path_clearance((receipt.get("plan") or {}).get("path") or [], boxes)
        if p_gap < 0.44:
            continue
        try:
            job = await transport_finish(ego, receipt, 600.0, 6, 300.0)
        except SkillError:
            continue
        if job.get("state") == "succeeded":
            return


def _pack_clamp_slot(container, slot, item_obj=None):
    """Clamp caller-supplied local slot safely inside the container's usable interior margin."""
    size = container.get("extentM") or container.get("sizeM") or ()
    if len(size) < 2 or not (_finite_number(size[0]) and _finite_number(size[1])):
        return [round(float(slot[0]), 3), round(float(slot[1]), 3)]
    isz = (item_obj or {}).get("extentM") or (item_obj or {}).get("sizeM") or ()
    item_half = (
        max(float(isz[0]), float(isz[1])) / 2.0
        if len(isz) >= 2 and _finite_number(isz[0]) and _finite_number(isz[1]) else 0.0
    )
    margin = max(0.08, item_half + 0.025)
    max_x = max(0.0, float(size[0]) / 2.0 - margin)
    max_y = max(0.0, float(size[1]) / 2.0 - margin)
    cx = max(-max_x, min(max_x, float(slot[0])))
    cy = max(-max_y, min(max_y, float(slot[1])))
    return [round(cx, 3), round(cy, 3)]


def _pack_verify_delivery(snap, dest_sel, cid, dest_offset, item_count, orig_cat, orig_fp, packed_slots=()):
    """Verify delivered container sits near requested destination offset and retains inner items before unload."""
    dest = resolve_selector(snap, dest_sel).get("selected")
    if dest is None or not dest.get("position"):
        return False, "Destination support could not be resolved; delivery cannot be verified"
    dpos = dest["position"]
    dyaw = math.radians(float(dest.get("yawDeg") or 0.0))
    c, s = math.cos(dyaw), math.sin(dyaw)
    ox, oy = float(dest_offset[0]), float(dest_offset[1])
    target_xy = (float(dpos[0]) + c * ox - s * oy, float(dpos[1]) + s * ox + c * oy)
    container = resolve_selector(snap, {"id": cid}).get("selected")
    if container is None:
        all_on_dest = [
            r for r in (snap.get("objects") or ())
            if r.get("id") != dest["id"] and r.get("existence", 1.0) >= 0.5 and r.get("position")
            and support_matches(r, [dest], allow_inferred=True)
        ]
        if orig_fp is not None:
            fp_all = [
                r for r in all_on_dest
                if (sz := (r.get("extentM") or r.get("sizeM") or ())) and len(sz) >= 2
                and abs(max(float(sz[0]), float(sz[1])) - orig_fp) <= 0.06
            ]
            cands = [r for r in fp_all if not orig_cat or r.get("category") == orig_cat] or fp_all
        else:
            cands = [r for r in all_on_dest if not orig_cat or r.get("category") == orig_cat]
        if len(cands) == 1:
            container = cands[0]
    if container is None or not container.get("position"):
        return False, f"Delivered container {cid} was not observed at destination; delivery cannot be verified"
    cpos = container["position"]
    err_m = math.hypot(float(cpos[0]) - target_xy[0], float(cpos[1]) - target_xy[1])
    if err_m > 0.095:
        return False, f"Delivered container {container['id']} landed {err_m:.3f} m from target offset (limit 0.095 m)"
    csize = container.get("extentM") or container.get("sizeM") or ()
    if len(csize) >= 2 and len(cpos) >= 3 and item_count > 0:
        csx, csy = float(csize[0]), float(csize[1])
        c_area = csx * csy
        hx, hy = csx / 2.0 + 0.03, csy / 2.0 + 0.03
        cyaw = math.radians(float(container.get("yawDeg") or 0.0))
        cc, cs = math.cos(cyaw), math.sin(cyaw)
        inside_pts = []
        for row in snap.get("objects") or ():
            if row.get("id") in (container["id"], dest["id"]) or row.get("existence", 1.0) < 0.5:
                continue
            rpos = row.get("position") or ()
            if len(rpos) < 3 or float(rpos[2]) < float(cpos[2]) - 0.04 or float(rpos[2]) > float(cpos[2]) + 0.28:
                continue
            rsz = row.get("extentM") or row.get("sizeM") or ()
            if len(rsz) >= 2 and float(rsz[0]) * float(rsz[1]) >= c_area * 0.92:
                continue
            dx, dy = float(rpos[0]) - float(cpos[0]), float(rpos[1]) - float(cpos[1])
            lx, ly = cc * dx + cs * dy, -cs * dx + cc * dy
            if abs(lx) <= hx and abs(ly) <= hy:
                inside_pts.append((lx, ly))
        if len(inside_pts) < item_count:
            return False, f"Only {len(inside_pts)} of {item_count} packed item(s) observed inside {container['id']} after delivery"
        if packed_slots:
            best_worst = math.inf
            for sign in (1.0, -1.0):
                unused = list(range(len(inside_pts)))
                worst_err = 0.0
                for sx_t, sy_t in packed_slots:
                    if not unused:
                        worst_err = math.inf
                        break
                    best_i = min(unused, key=lambda idx_p: math.hypot(sign * inside_pts[idx_p][0] - sx_t,
                                                                      sign * inside_pts[idx_p][1] - sy_t))
                    err_p = math.hypot(sign * inside_pts[best_i][0] - sx_t, sign * inside_pts[best_i][1] - sy_t)
                    unused.remove(best_i)
                    worst_err = max(worst_err, err_p)
                best_worst = min(best_worst, worst_err)
            if best_worst > 0.055:
                return False, f"Packed item shifted {best_worst:.3f} m from assigned slot inside {container['id']}"
    return True, None


def _pack_validate_container(summary, container, items):
    """Fail fast before motion if container matches an item, sits inside a larger carrier, or cannot enclose items."""
    cid = container.get("id")
    csz = container.get("extentM") or container.get("sizeM") or ()
    cpos = container.get("position") or ()
    csx = float(csz[0]) if len(csz) >= 1 and _finite_number(csz[0]) else 0.0
    csy = float(csz[1]) if len(csz) >= 2 and _finite_number(csz[1]) else 0.0
    c_area = csx * csy
    for idx, entry in enumerate(items):
        cand = resolve_selector(summary, entry["object"]).get("selected")
        if cand is not None and cand.get("id") == cid:
            return f"Container {cid} matches item {idx + 1}; pass the enclosing carrier container instead.", ()
    if len(cpos) >= 3 and c_area > 1e-4:
        cx, cy, cz = float(cpos[0]), float(cpos[1]), float(cpos[2])
        for row in summary.get("objects") or ():
            rid = row.get("id")
            if not rid or rid == cid or row.get("existence", 1.0) < 0.5:
                continue
            psz = row.get("extentM") or row.get("sizeM") or ()
            ppos = row.get("position") or ()
            if len(psz) < 3 or len(ppos) < 3:
                continue
            psx, psy, psz_h = float(psz[0]), float(psz[1]), float(psz[2])
            if max(psx, psy) >= 0.70 or psz_h >= 0.45 or (psx * psy) < c_area * 1.5:
                continue
            p_affs = set(row.get("affordances") or ())
            if "pullable" in p_affs or "support-surface" in p_affs:
                continue
            if not (p_affs & {"graspable", "container", "receptacle", "pourable"}):
                continue
            on_parent = container.get("on") == rid
            if not on_parent:
                pyaw = math.radians(float(row.get("yawDeg") or 0.0))
                pc, ps = math.cos(pyaw), math.sin(pyaw)
                dx, dy = cx - float(ppos[0]), cy - float(ppos[1])
                lx, ly = pc * dx + ps * dy, -ps * dx + pc * dy
                on_parent = (abs(lx) <= psx / 2.0 + 0.02 and abs(ly) <= psy / 2.0 + 0.02
                             and abs(cz - float(ppos[2])) <= 0.14)
            if on_parent:
                return (
                    f"Selected container {cid} rests inside larger carrier {rid}; pass {rid} as container.",
                    (row,),
                )
    for idx, entry in enumerate(items):
        cand = resolve_selector(summary, entry["object"]).get("selected")
        if cand is None:
            continue
        isz = cand.get("extentM") or cand.get("sizeM") or ()
        if len(isz) >= 2 and c_area > 1e-4:
            isx, isy = float(isz[0]), float(isz[1])
            if (max(isx, isy) >= max(csx, csy) * 0.88
                    or min(isx, isy) >= min(csx, csy) * 0.88
                    or (isx * isy) >= c_area * 0.65):
                return (
                    f"Container {cid} ({csx:.2f}x{csy:.2f} m) cannot enclose item {idx + 1} "
                    f"({cand['id']}, {isx:.2f}x{isy:.2f} m); select the enclosing carrier.",
                    (),
                )
    return None, ()


def _pack_item_already_in_slot(summary, container, item_sel, slot, is_default_slot):
    """Return (matched, flipped) when item already rests inside container near its assigned slot."""
    cand = resolve_selector(summary, item_sel).get("selected")
    if cand is None or cand.get("id") == transport_held(summary):
        return False, False
    cpos = container.get("position") or ()
    ipos = cand.get("position") or ()
    csz = container.get("extentM") or container.get("sizeM") or ()
    if len(cpos) < 3 or len(ipos) < 3 or len(csz) < 2:
        return False, False
    cid = container.get("id")
    cz, iz = float(cpos[2]), float(ipos[2])
    if cand.get("on") != cid and not (cz - 0.04 <= iz <= cz + 0.28):
        return False, False
    chx, chy = float(csz[0]) / 2.0, float(csz[1]) / 2.0
    cyaw = math.radians(float(container.get("yawDeg") or 0.0))
    c, s = math.cos(cyaw), math.sin(cyaw)
    dx, dy = float(ipos[0]) - float(cpos[0]), float(ipos[1]) - float(cpos[1])
    lx, ly = c * dx + s * dy, -s * dx + c * dy
    if abs(lx) > chx + 0.02 or abs(ly) > chy + 0.02:
        return False, False
    d1 = math.hypot(lx - float(slot[0]), ly - float(slot[1]))
    if d1 <= 0.045:
        return True, False
    if is_default_slot:
        d2 = math.hypot(lx + float(slot[0]), ly + float(slot[1]))
        if d2 <= 0.045:
            return True, True
    return False, False


def _pack_deep_dest_end_approach(summary, container, dest_sel, dest_offset):
    """For deep supports (>= 0.78 m physical extent) and centred delivery, return unobstructed short-end approach_yaw."""
    if math.hypot(float(dest_offset[0]), float(dest_offset[1])) > 0.025:
        return None
    dest = resolve_selector(summary, dest_sel).get("selected")
    if dest is None:
        return None
    dsz = dest.get("extentM")
    if not dsz or len(dsz) < 2:
        raw_dsz = dest.get("sizeM") or ()
        if len(raw_dsz) >= 2 and _finite_number(raw_dsz[0]) and _finite_number(raw_dsz[1]):
            d_unc = max(0.0, float(dest.get("uncertaintyM") or 0.0))
            dsz = [max(0.0, float(raw_dsz[0]) - 2.0 * d_unc), max(0.0, float(raw_dsz[1]) - 2.0 * d_unc)]
        else:
            dsz = ()
    if len(dsz) < 2 or min(float(dsz[0]), float(dsz[1])) < 0.78:
        return None
    csz = container.get("extentM") or container.get("sizeM") or ()
    cpos = container.get("position") or ()
    if len(csz) < 2 or len(cpos) < 3:
        return None
    csx, csy = float(csz[0]), float(csz[1])
    if max(csx, csy) <= min(csx, csy) * 1.12:
        return None
    c_area = csx * csy
    cz = float(cpos[2])
    cyaw = math.radians(float(container.get("yawDeg") or 0.0))
    chx, chy = csx / 2.0, csy / 2.0
    c, s = math.cos(cyaw), math.sin(cyaw)
    inner_pts = []
    cid = container.get("id")
    c_parent = container.get("on")
    objects = summary.get("objects") or ()
    parent_row = next((r for r in objects if r.get("id") == c_parent), None) if c_parent else None
    for row in objects:
        rid = row.get("id")
        if not rid or rid == cid or rid == c_parent or row.get("existence", 1.0) < 0.5:
            continue
        rpos = row.get("position") or ()
        if len(rpos) < 3 or not (cz - 0.04 <= float(rpos[2]) <= cz + 0.28):
            continue
        rsz = row.get("extentM") or row.get("sizeM") or ()
        if len(rsz) >= 2 and (float(rsz[0]) * float(rsz[1])) >= c_area * 0.92:
            continue
        dx, dy = float(rpos[0]) - float(cpos[0]), float(rpos[1]) - float(cpos[1])
        lx, ly = c * dx + s * dy, -s * dx + c * dy
        if abs(lx) <= chx + 0.02 and abs(ly) <= chy + 0.02:
            inner_pts.append((lx, ly))
    other_boxes = list(transport_support_boxes(objects, exclude_ids={cid, c_parent}))
    for row in objects:
        if row.get("category") != "wall" or row.get("existence", 1.0) < 0.5:
            continue
        wpos = row.get("position") or ()
        wsz = row.get("extentM") or row.get("sizeM") or ()
        if len(wpos) >= 2 and len(wsz) >= 2:
            wyaw = math.radians(float(row.get("yawDeg") or 0.0))
            other_boxes.append((row.get("id"), float(wpos[0]), float(wpos[1]), wyaw, float(wsz[0]) / 2.0, float(wsz[1]) / 2.0))
    ends = ((chx, 0.0, 0.0), (-chx, 0.0, math.pi)) if csx >= csy else ((0.0, chy, math.pi / 2.0), (0.0, -chy, -math.pi / 2.0))
    me = summary.get("self") or {}
    cur_ang = math.atan2(float(me.get("y", cpos[1])) - float(cpos[1]), float(me.get("x", cpos[0])) - float(cpos[0]))
    best = None
    for rx, ry, local_ang in ends:
        min_d = min((math.hypot(rx - lx, ry - ly) for lx, ly in inner_pts), default=0.12)
        if min_d < 0.072:
            continue
        ang_w = cyaw + local_ang
        world_bearing = math.atan2(math.sin(ang_w), math.cos(ang_w))
        ux, uy = math.cos(world_bearing), math.sin(world_bearing)
        wx_rim = float(cpos[0]) + c * rx - s * ry
        wy_rim = float(cpos[1]) + s * rx + c * ry
        d_stand = 0.55
        if parent_row is not None and parent_row.get("position"):
            psz = parent_row.get("extentM") or parent_row.get("sizeM") or ()
            if len(psz) >= 2 and _finite_number(psz[0]) and _finite_number(psz[1]):
                ppos = parent_row["position"]
                pyaw = math.radians(float(parent_row.get("yawDeg") or 0.0))
                pc, ps = math.cos(pyaw), math.sin(pyaw)
                pdx, pdy = wx_rim - float(ppos[0]), wy_rim - float(ppos[1])
                lx0, ly0 = pc * pdx + ps * pdy, -ps * pdx + pc * pdy
                dlx, dly = pc * ux + ps * uy, -ps * ux + pc * uy
                phx, phy = float(psz[0]) / 2.0, float(psz[1]) / 2.0
                tx = (phx - lx0) / dlx if dlx > 1e-6 else ((-phx - lx0) / dlx if dlx < -1e-6 else math.inf)
                ty = (phy - ly0) / dly if dly > 1e-6 else ((-phy - ly0) / dly if dly < -1e-6 else math.inf)
                edge_depth = max(0.0, min(tx, ty))
                if edge_depth > 0.42:
                    continue
                d_stand = edge_depth + 0.46
        end_clear = 1.0
        for d_probe in (d_stand, d_stand + 0.20):
            sx_w, sy_w = wx_rim + d_probe * ux, wy_rim + d_probe * uy
            gap_here = min((transport_gap(b, sx_w, sy_w) for b in other_boxes), default=1.0)
            end_clear = min(end_clear, gap_here)
        if end_clear < 0.42:
            continue
        diff_w = world_bearing - cur_ang
        turn_cost = abs(math.atan2(math.sin(diff_w), math.cos(diff_w)))
        score = (1 if end_clear >= 0.55 else 0, round(min_d, 3), round(min(end_clear, 1.0), 2), -round(turn_cost, 2))
        opp_w = world_bearing + math.pi
        if best is None or score > best[0]:
            best = (score, math.atan2(math.sin(opp_w), math.cos(opp_w)))
    return best[1] if best is not None else None


async def transport_pack_and_carry_run(ego, params):
    """Pack items along a container's centreline, carry the loaded container, and optionally unload/return."""
    raw_params = params if isinstance(params, dict) else {}
    if "remaining" in raw_params and raw_params["remaining"] is not None:
        rem = raw_params["remaining"]
        if isinstance(rem, list) and rem and isinstance(rem[0], dict):
            raw_params = dict(rem[0])
        elif isinstance(rem, dict):
            raw_params = dict(rem)
        else:
            raise SkillError("params.remaining: expected a list containing the remaining pack_and_carry dict")
    data = parameter_fields(
        raw_params,
        "params",
        required=("container", "items", "destination"),
        optional=("waypoints", "destination_offset", "unload", "return_to", "attempts", "remaining"),
    )
    container_sel = transport_selector(data["container"], "params.container")
    dest_sel = transport_selector(data["destination"], "params.destination")
    attempts = 3 if data.get("attempts") is None else transport_attempts(data["attempts"], "params.attempts", 1)
    dest_offset = (
        [0.0, 0.0] if data.get("destination_offset") is None
        else _parameter_xy(data["destination_offset"], "params.destination_offset")
    )

    raw_items = data["items"]
    if not isinstance(raw_items, list) or not raw_items:
        raise SkillError("params.items: expected a non-empty list")
    items = []
    for i, raw in enumerate(raw_items):
        spec = parameter_fields(raw, f"params.items[{i}]", required=("object",), optional=("offset", "yaw_deg"))
        entry = {"object": transport_selector(spec["object"], f"params.items[{i}].object")}
        if spec.get("offset") is not None:
            entry["offset"] = _parameter_xy(spec["offset"], f"params.items[{i}].offset")
        if spec.get("yaw_deg") is not None:
            entry["yaw_deg"] = _parameter_number(spec["yaw_deg"], f"params.items[{i}].yaw_deg")
        items.append(entry)

    waypoints = None
    if data.get("waypoints") is not None:
        raw_wps = data["waypoints"]
        if not isinstance(raw_wps, list) or not raw_wps:
            raise SkillError("params.waypoints: expected a non-empty list")
        waypoints = []
        for i, wp in enumerate(raw_wps):
            if isinstance(wp, list) and len(wp) == 2 and all(_finite_number(v) for v in wp):
                waypoints.append({"xy": [float(wp[0]), float(wp[1])]})
            elif isinstance(wp, dict):
                waypoints.append(dict(wp))
            else:
                raise SkillError(f"params.waypoints[{i}]: expected an object or [x, y]")

    unload_list = []
    if data.get("unload") is not None:
        raw_unload = data["unload"]
        if not isinstance(raw_unload, list):
            raise SkillError("params.unload: expected a list")
        for i, raw in enumerate(raw_unload):
            spec = parameter_fields(
                raw, f"params.unload[{i}]",
                required=("object", "destination"), optional=("fit", "offset"),
            )
            fit_mode = "centred" if spec.get("fit") is None else _parameter_choice(
                spec["fit"], f"params.unload[{i}].fit", ("given", "free", "front", "centred"),
            )
            u_entry = {
                "object": transport_selector(spec["object"], f"params.unload[{i}].object"),
                "destination": transport_selector(spec["destination"], f"params.unload[{i}].destination"),
                "fit": fit_mode,
            }
            if spec.get("offset") is not None:
                u_entry["offset"] = _parameter_xy(spec["offset"], f"params.unload[{i}].offset")
            unload_list.append(u_entry)

    return_spec = None
    if data.get("return_to") is not None:
        rs = parameter_fields(data["return_to"], "params.return_to", required=("support",), optional=("at", "offset"))
        return_spec = {"support": transport_selector(rs["support"], "params.return_to.support")}
        if rs.get("at") is not None:
            return_spec["at"] = _parameter_xy(rs["at"], "params.return_to.at")
        if rs.get("offset") is not None:
            return_spec["offset"] = _parameter_xy(rs["offset"], "params.return_to.offset")

    summary, c_matches, _csup, _cflags = await resolve_observed(ego, container_sel)
    container = c_matches["selected"]
    if container is None:
        if c_matches["candidates"]:
            return make_result(
                "ambiguous", "Select one container by id or a decisive ordering.",
                candidates=c_matches["candidates"], remaining=[dict(data)], held_after=transport_held(summary),
            )
        return make_result("unknown", "No container matches the selector.", remaining=[dict(data)],
                           held_after=transport_held(summary))

    val_err, val_cands = _pack_validate_container(summary, container, items)
    if val_err is not None:
        return make_result(
            "blocked", val_err, candidates=val_cands, remaining=[dict(data)],
            held_after=transport_held(summary),
        )

    cid = container["id"]
    orig_xy = list(container["position"][:2]) if container.get("position") else None
    orig_cat = container.get("category")
    orig_color = container.get("color")
    orig_sz = container.get("extentM") or container.get("sizeM") or ()
    orig_fp = max(float(orig_sz[0]), float(orig_sz[1])) if len(orig_sz) >= 2 else None
    default_slots = _pack_default_slots(container, len(items))
    facts = []
    progressed = False

    def refresh_cid_near(snap, xy_hint):
        if resolve_selector(snap, {"id": cid})["selected"] is not None:
            return cid
        if xy_hint is not None:
            near_sel = {"near": {"of": {"frame": "map", "xy": xy_hint}, "radius_m": 0.25}, "order_by": "nearest"}
            if orig_cat:
                near_sel["category"] = [orig_cat]
            found = resolve_selector(snap, near_sel)["selected"]
            if found is not None:
                return found["id"]
        return cid

    # Phase 1: Pack every item along the container's centreline (or clamped caller offsets).
    packed_slots = []
    for i, entry in enumerate(items):
        snap_p1 = await ego.summary()
        cid = refresh_cid_near(snap_p1, orig_xy)
        cur_cont = resolve_selector(snap_p1, {"id": cid}).get("selected") or container
        is_default_slot = entry.get("offset") is None
        raw_slot = default_slots[i] if is_default_slot else entry["offset"]
        item_obj = resolve_selector(snap_p1, entry["object"]).get("selected")
        slot = raw_slot if is_default_slot else _pack_clamp_slot(cur_cont, raw_slot, item_obj=item_obj)
        already, flipped = _pack_item_already_in_slot(snap_p1, cur_cont, entry["object"], slot, is_default_slot)
        if already:
            if flipped and is_default_slot:
                slot = [-float(slot[0]), -float(slot[1])]
                for j in range(i + 1, len(default_slots)):
                    default_slots[j] = [-float(default_slots[j][0]), -float(default_slots[j][1])]
            packed_slots.append(slot)
            facts.append(make_fact(
                f"Item {i + 1} already seated inside {cid} near slot {slot}.",
                "observed", {"method": "ego.summary", "id": cid, "t": snap_p1.get("t")},
            ))
            continue
        call_kw = {
            "object": entry["object"],
            "destination": {"id": cid},
            "relation": "inside",
            "fit": "given",
            "offset": slot,
            "attempts": attempts,
        }
        if "yaw_deg" in entry:
            call_kw["yaw_deg"] = entry["yaw_deg"]
        res = await ego.call("transfer_object", **call_kw)
        if not res.get("ok") and math.hypot(float(slot[0]), float(slot[1])) > 0.02:
            # If the container rejected the initial offset near a wall, retry once shrunk inward.
            norm_s = math.hypot(float(slot[0]), float(slot[1]))
            scale_s = max(0.0, norm_s - max(0.025, 0.30 * norm_s)) / norm_s
            inward_slot = [round(float(slot[0]) * scale_s, 3), round(float(slot[1]) * scale_s, 3)]
            call_kw_in = dict(call_kw)
            call_kw_in["offset"] = inward_slot
            res_in = await ego.call("transfer_object", **call_kw_in)
            if res_in.get("ok"):
                res = res_in
                slot = inward_slot
        if not res.get("ok"):
            snap = await ego.summary()
            return make_result(
                "partial" if progressed else (res.get("status") or "blocked"),
                f"Failed to pack item {i + 1} into {cid}: {res.get('message') or ''}",
                facts=facts, candidates=res.get("candidates") or (),
                remaining=[dict(data)], held_after=transport_held(snap),
            )
        actual_slot = slot
        rpos = res.get("position")
        cpos_now = cur_cont.get("position")
        csz_now = cur_cont.get("extentM") or cur_cont.get("sizeM") or ()
        if (isinstance(rpos, (list, tuple)) and len(rpos) >= 2 and isinstance(cpos_now, (list, tuple))
                and len(cpos_now) >= 2 and len(csz_now) >= 2):
            cy = math.radians(float(cur_cont.get("yawDeg") or 0.0))
            cc, cs = math.cos(cy), math.sin(cy)
            dx_s, dy_s = float(rpos[0]) - float(cpos_now[0]), float(rpos[1]) - float(cpos_now[1])
            lx_s, ly_s = cc * dx_s + cs * dy_s, -cs * dx_s + cc * dy_s
            if abs(lx_s) <= float(csz_now[0]) / 2.0 + 0.02 and abs(ly_s) <= float(csz_now[1]) / 2.0 + 0.02:
                actual_slot = [round(lx_s, 3), round(ly_s, 3)]
        packed_slots.append(actual_slot)
        progressed = True
        facts.append(make_fact(
            f"Packed item {i + 1} into {cid} at local offset {actual_slot}.",
            "commanded", {"method": "ego.call", "id": cid},
        ))

    # Phase 2: Carry loaded container (via waypoints if given, else direct with keep_contents=True).
    snap_p2 = await ego.summary()
    cid = refresh_cid_near(snap_p2, orig_xy)
    cur_cont_p2 = resolve_selector(snap_p2, {"id": cid}).get("selected") or container
    end_yaw = _pack_deep_dest_end_approach(snap_p2, cur_cont_p2, dest_sel, dest_offset)
    if waypoints is not None:
        used_end_yaw = end_yaw is not None
        pick_kw = {"object": {"id": cid}, "attempts": attempts, "keep_contents": True}
        if end_yaw is not None:
            pick_kw["approach_yaw_rad"] = round(end_yaw, 4)
            pick_kw["approach_tol_deg"] = 22.0
        picked = await ego.call("pick_object", **pick_kw)
        if not picked.get("ok") and end_yaw is not None:
            used_end_yaw = False
            picked = await ego.call("pick_object", object={"id": cid}, attempts=attempts, keep_contents=True)
        if not picked.get("ok"):
            snap = await ego.summary()
            return make_result(
                "partial" if progressed else "blocked",
                f"Failed to pick loaded container {cid}: {picked.get('message') or ''}",
                facts=facts, remaining=[dict(data)], held_after=transport_held(snap),
            )
        if picked.get("held_after") not in (None, "unknown"):
            cid = picked["held_after"]
        moved = await ego.call("move_base", waypoints=waypoints, require_held=True, attempts=attempts)
        if not moved.get("ok"):
            snap = await ego.summary()
            return make_result(
                "partial",
                f"Loaded transit through waypoints stopped: {moved.get('message') or ''}",
                facts=facts, remaining=[dict(data)], held_after=transport_held(snap),
            )
        if moved.get("held_after") not in (None, "unknown"):
            cid = moved["held_after"]
        await _pack_approach_broadside(ego, dest_sel)
        place_kw = {"support": dest_sel, "settle": "reach", "offset": dest_offset}
        if not used_end_yaw:
            place_kw["heading"] = "support_edge"
        placed = await ego.call("place_held", **place_kw)
        if not placed.get("ok"):
            snap = await ego.summary()
            return make_result(
                "partial",
                f"Failed to place loaded container {cid} at destination: {placed.get('message') or ''}",
                facts=facts, remaining=[dict(data)], held_after=transport_held(snap),
            )
        if placed.get("placed"):
            cid = placed["placed"]
        await transport_sleep(ego, 0.5)
        await transport_observe(ego)
    else:
        deliv_kw = {
            "object": {"id": cid},
            "destination": dest_sel,
            "relation": "on",
            "fit": "given",
            "offset": dest_offset,
            "square": True,
            "keep_contents": True,
            "attempts": attempts,
        }
        if end_yaw is not None:
            deliv_kw["approach_yaw_rad"] = round(end_yaw, 4)
            deliv_kw["approach_tol_deg"] = 22.0
        delivered = await ego.call("transfer_object", **deliv_kw)
        if not delivered.get("ok") and end_yaw is not None and transport_held(await ego.summary()) is None:
            deliv_kw.pop("approach_yaw_rad", None)
            deliv_kw.pop("approach_tol_deg", None)
            delivered = await ego.call("transfer_object", **deliv_kw)
        if not delivered.get("ok"):
            snap = await ego.summary()
            return make_result(
                "partial" if progressed else (delivered.get("status") or "blocked"),
                f"Failed to deliver loaded container {cid}: {delivered.get('message') or ''}",
                facts=facts, remaining=[dict(data)], held_after=transport_held(snap),
            )
        deliv_id = delivered.get("object")
        if not deliv_id:
            res_list = delivered.get("results") or ()
            if res_list and isinstance(res_list[0], dict) and res_list[0].get("object"):
                deliv_id = res_list[0]["object"]
        if not deliv_id:
            for fct in reversed(delivered.get("facts") or ()):
                src_id = (fct.get("source") or {}).get("id") if isinstance(fct, dict) else None
                if src_id:
                    deliv_id = src_id
                    break
        if deliv_id:
            cid = deliv_id
        await transport_sleep(ego, 0.5)
        await transport_observe(ego)
    facts.append(make_fact(
        f"Delivered loaded container {cid} to destination.",
        "commanded", {"method": "ego.call", "id": cid},
    ))

    # Post-delivery verification gate (unconditional so disturbed payloads are caught before unload or finish).
    snap_post = await ego.summary()
    deliv_ok, deliv_err = _pack_verify_delivery(
        snap_post, dest_sel, cid, dest_offset, len(items), orig_cat, orig_fp,
        packed_slots=packed_slots,
    )
    if not deliv_ok and any(k in (deliv_err or "") for k in ("observed inside", "shifted")):
        try:
            await ego.inspect(cid)
        except Exception:  # noqa: BLE001
            pass
        await transport_observe(ego)
        snap_post = await ego.summary()
        deliv_ok, deliv_err = _pack_verify_delivery(
            snap_post, dest_sel, cid, dest_offset, len(items), orig_cat, orig_fp,
            packed_slots=packed_slots,
        )
    if not deliv_ok:
        return make_result(
            "partial",
            f"Delivery verification failed: {deliv_err}.",
            facts=facts, remaining=[dict(data)], held_after=transport_held(snap_post),
        )

    # Phase 3: Optional unloading after delivery.
    for i, u_entry in enumerate(unload_list):
        u_kw = {
            "object": u_entry["object"],
            "destination": u_entry["destination"],
            "relation": "on",
            "fit": u_entry["fit"],
            "attempts": attempts,
        }
        if "offset" in u_entry:
            u_kw["offset"] = u_entry["offset"]
            u_kw["fit"] = "given"
        ures = await ego.call("transfer_object", **u_kw)
        if not ures.get("ok"):
            snap = await ego.summary()
            return make_result(
                "partial",
                f"Failed to unload item {i + 1}: {ures.get('message') or ''}",
                facts=facts, remaining=[dict(data)], held_after=transport_held(snap),
            )
        facts.append(make_fact(f"Unloaded item {i + 1} to destination.", "commanded", {"method": "ego.call"}))

    # Phase 4: Optional empty container return (verify container is actually on dest_sel to avoid ID-churn mistakes).
    if return_spec is not None:
        snap = await ego.summary()
        ret_sel = None
        cid_on_dest = {"id": cid, "on": dest_sel, "on_evidence": "allow_inferred"}
        if resolve_selector(snap, {"id": cid})["selected"] is not None:
            row = resolve_selector(snap, {"id": cid})["selected"]
            dest_cands = resolve_selector(snap, dest_sel)["candidates"]
            if dest_cands and support_matches(row, dest_cands, allow_inferred=True):
                ret_sel = {"id": cid}
        if ret_sel is None:
            base_sel = {"on": dest_sel, "on_evidence": "allow_inferred"}
            if orig_cat:
                base_sel["category"] = [orig_cat]
            cands = resolve_selector(snap, base_sel)["candidates"]
            if orig_fp is not None:
                fp_matches = [
                    r for r in cands
                    if (sz := (r.get("extentM") or r.get("sizeM") or ())) and len(sz) >= 2
                    and abs(max(float(sz[0]), float(sz[1])) - orig_fp) <= 0.06
                ]
                if fp_matches:
                    cands = fp_matches
            if orig_color:
                col_matches = [r for r in cands if r.get("color") == orig_color]
                if col_matches:
                    cands = col_matches
            if len(cands) == 1:
                ret_sel = {"id": cands[0]["id"]}
            elif len(cands) > 1:
                return make_result(
                    "ambiguous",
                    "Multiple matching containers found on destination for return_to; select one by id.",
                    facts=facts, candidates=cands, remaining=[dict(data)], held_after=transport_held(snap),
                )
            else:
                ret_sel = base_sel
        r_kw = {
            "object": ret_sel,
            "destination": return_spec["support"],
            "relation": "on",
            "fit": "given",
            "attempts": attempts,
        }
        if "offset" in return_spec:
            r_kw["offset"] = return_spec["offset"]
        elif "at" in return_spec:
            r_kw["spot"] = return_spec["at"]
        elif orig_xy is not None:
            r_kw["spot"] = orig_xy
        rres = await ego.call("transfer_object", **r_kw)
        if not rres.get("ok"):
            snap = await ego.summary()
            return make_result(
                "partial",
                f"Failed to return empty container: {rres.get('message') or ''}",
                facts=facts, remaining=[dict(data)], held_after=transport_held(snap),
            )
        facts.append(make_fact("Returned empty container to return support.", "commanded", {"method": "ego.call"}))

    snap = await ego.summary()
    return make_result(
        "complete", "Completed pack, loaded delivery, and requested post-delivery steps.",
        facts=facts, held_after=transport_held(snap),
    )
