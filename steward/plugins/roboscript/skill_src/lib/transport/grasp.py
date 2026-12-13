"""Grasp a bound track. Requires math and SkillError. Put-back uses the reach release."""


def transport_pick_brief(receipt):
    return (f"feasible={receipt.get('feasible')} risk={receipt.get('risk')} within={receipt.get('withinRiskLimit')} "
            f"issues={[str(item)[:160] for item in (receipt.get('issues') or [])[:3]]}")


def _grasp_inner_tracks(summary, obj):
    """Other non-held tracks resting inside obj's oriented XY footprint."""
    pos = obj.get("position") or ()
    size = obj.get("sizeM") or obj.get("extentM") or ()
    if len(pos) < 3 or len(size) < 2:
        return []
    affs = set(obj.get("affordances") or ())
    if "flat" in affs or (len(size) >= 3 and float(size[2]) < 0.025):
        return []
    ox, oy, oz = float(pos[0]), float(pos[1]), float(pos[2])
    sx, sy = float(size[0]), float(size[1])
    hx, hy = sx / 2.0, sy / 2.0
    hz = float(size[2]) / 2.0 if len(size) >= 3 else 0.03
    if min(hx, hy) < 0.02:
        return []
    obj_area = sx * sy
    yaw = math.radians(float(obj.get("yawDeg") or 0.0))
    c, s = math.cos(yaw), math.sin(yaw)
    inner = []
    for row in summary.get("objects") or ():
        rid = row.get("id")
        if not rid or rid == obj.get("id") or row.get("existence", 1.0) < 0.5:
            continue
        rpos = row.get("position") or ()
        if len(rpos) < 3 or float(rpos[2]) < oz - hz - 0.003 or float(rpos[2]) > oz + hz + 0.35:
            continue
        rsize = row.get("sizeM") or row.get("extentM") or ()
        if len(rsize) >= 2:
            rsx, rsy = float(rsize[0]), float(rsize[1])
            if (rsx * rsy >= obj_area * 0.92
                    or max(rsx, rsy) >= max(sx, sy) + 0.01
                    or min(rsx, rsy) >= min(sx, sy) + 0.02):
                continue
        dx, dy = float(rpos[0]) - ox, float(rpos[1]) - oy
        lx = c * dx + s * dy
        ly = -s * dx + c * dy
        if abs(lx) <= hx + 0.015 and abs(ly) <= hy + 0.015:
            inner.append((row, lx, ly))
    return inner


def _grasp_safest_rim_bearing(summary, obj):
    """World bearing from obj toward the rim midpoint farthest from inner tracks (broadside on tie)."""
    inner = _grasp_inner_tracks(summary, obj)
    if not inner:
        return None
    size = obj.get("sizeM") or obj.get("extentM") or ()
    hx, hy = float(size[0]) / 2.0, float(size[1]) / 2.0
    yaw = math.radians(float(obj.get("yawDeg") or 0.0))
    # Rim midpoints in local frame: (rx, ry, local_normal_angle, edge_length)
    rims = (
        (hx, 0.0, 0.0, 2.0 * hy),
        (-hx, 0.0, math.pi, 2.0 * hy),
        (0.0, hy, math.pi / 2.0, 2.0 * hx),
        (0.0, -hy, -math.pi / 2.0, 2.0 * hx),
    )
    me = summary.get("self") or {}
    pos = obj.get("position") or (0.0, 0.0)
    cur_ang = math.atan2(float(me.get("y", pos[1])) - float(pos[1]),
                         float(me.get("x", pos[0])) - float(pos[0]))
    best = None
    for rx, ry, local_ang, edge_len in rims:
        min_d = min(math.hypot(rx - lx, ry - ly) for _, lx, ly in inner)
        world_ang = transport_wrap(yaw + local_ang)
        turn_cost = abs(transport_wrap(world_ang - cur_ang))
        score = (round(min_d, 3), round(edge_len, 3), -round(turn_cost, 2))
        if best is None or score > best[0]:
            best = (score, world_ang)
    return best[1] if best is not None else None


async def _grasp_ensure_pourable(ego, summary, obj, *, had_inner=False, keep_contents=False, protected_ids=()):
    """Annotate ONLY 'pourable' (never 'container') on a loaded open container so pick uses rim + gentle motion.

    Compact closed containers (< 0.25 m) without visible inner tracks defer 'pourable' until after lift so
    native pick uses a balanced center grasp instead of extreme rim leverage.
    """
    orig_affs = list(obj.get("affordances") or ())
    affs = set(orig_affs)
    if "pullable" in affs or "support-surface" in affs or "flat" in affs:
        return False, orig_affs
    if "receptacle" in affs and not keep_contents:
        return False, orig_affs
    size = obj.get("sizeM") or obj.get("extentM") or ()
    pos = obj.get("position") or ()
    if len(size) < 3 or len(pos) < 3:
        return False, orig_affs
    sx, sy, sz = float(size[0]), float(size[1]), float(size[2])
    if max(sx, sy) >= 0.70 or sz >= 0.45 or sz < (0.02 if keep_contents else 0.035):
        return False, orig_affs
    protected_inside = False
    if protected_ids:
        ox, oy, oz = float(pos[0]), float(pos[1]), float(pos[2])
        hx, hy, hz = sx / 2.0, sy / 2.0, sz / 2.0
        yaw = math.radians(float(obj.get("yawDeg") or 0.0))
        c, s = math.cos(yaw), math.sin(yaw)
        pid_set = set(protected_ids)
        for row in summary.get("objects") or ():
            if row.get("id") not in pid_set or row.get("id") == obj.get("id"):
                continue
            rpos = row.get("position") or ()
            if len(rpos) < 3 or float(rpos[2]) < oz - hz - 0.04 or float(rpos[2]) > oz + hz + 0.35:
                continue
            dx, dy = float(rpos[0]) - ox, float(rpos[1]) - oy
            lx = c * dx + s * dy
            ly = -s * dx + c * dy
            if abs(lx) <= hx + 0.03 and abs(ly) <= hy + 0.03:
                protected_inside = True
                break
    compact_closed = bool(
        keep_contents and not had_inner and not protected_inside
        and "receptacle" not in affs and max(sx, sy) < 0.25
    )
    if compact_closed:
        if "pourable" in affs:
            try:
                await ego.annotate(obj["id"], affordances=sorted(affs - {"pourable"}))
                ego.log(f"pick {obj['id']}: temporarily cleared 'pourable' for compact center grasp")
                return True, orig_affs
            except Exception:  # noqa: BLE001
                return False, orig_affs
        return False, orig_affs
    if "pourable" in affs:
        return False, orig_affs
    should_mark = bool(had_inner or protected_inside or keep_contents)
    if not should_mark:
        return False, orig_affs
    new_affs = sorted(affs | {"pourable"})
    try:
        await ego.annotate(obj["id"], affordances=new_affs)
        ego.log(f"pick {obj['id']}: annotated 'pourable' for rim-safe gentle carry")
        return True, orig_affs
    except Exception as exc:  # noqa: BLE001 - best-effort gentle rim hint
        ego.log(f"pick {obj['id']}: pourable annotate skipped: {str(exc)[:100]}")
        return False, orig_affs


async def _grasp_mark_held_pourable(ego, summary, held_id, orig_obj):
    """Ensure a held keep_contents container has 'pourable' active post-lift for gentle transit and release."""
    row = next((r for r in summary.get("objects") or () if r.get("id") == held_id), None) or orig_obj or {}
    affs = set(row.get("affordances") or ())
    if "pourable" in affs or "pullable" in affs or "support-surface" in affs or "flat" in affs:
        return
    size = row.get("sizeM") or row.get("extentM") or (orig_obj or {}).get("sizeM") or ()
    if len(size) < 3:
        return
    sx, sy, sz = float(size[0]), float(size[1]), float(size[2])
    if max(sx, sy) >= 0.70 or sz >= 0.45 or sz < 0.02:
        return
    try:
        await ego.annotate(held_id, affordances=sorted(affs | {"pourable"}))
        ego.log(f"pick {held_id}: post-lift annotated 'pourable' for gentle carry")
    except Exception:  # noqa: BLE001
        pass


def _grasp_container_left_behind(summary, orig_obj, start_xy):
    """Return container track still freshly resting at start_xy (same z, category, color & footprint) after a pick."""
    if start_xy is None or not orig_obj:
        return None
    orig_pos = orig_obj.get("position") or ()
    orig_z = float(orig_pos[2]) if len(orig_pos) >= 3 else None
    orig_size = orig_obj.get("sizeM") or orig_obj.get("extentM") or ()
    orig_fp = max(float(orig_size[0]), float(orig_size[1])) if len(orig_size) >= 2 else 0.0
    if orig_fp < 0.20:
        return None
    orig_cat = orig_obj.get("category")
    orig_color = orig_obj.get("color")
    held = transport_held(summary)
    for row in summary.get("objects") or ():
        if row.get("id") == held or row.get("existence", 1.0) < 0.5:
            continue
        seen_ago = row.get("lastSeenAgoS")
        if seen_ago is not None and float(seen_ago) > 5.0:
            continue
        if orig_color and row.get("color") and row.get("color") != orig_color:
            continue
        rpos = row.get("position") or ()
        rsize = row.get("sizeM") or row.get("extentM") or ()
        if len(rpos) < 2 or len(rsize) < 2:
            continue
        if orig_z is not None and len(rpos) >= 3 and abs(float(rpos[2]) - orig_z) > 0.08:
            continue
        rfp = max(float(rsize[0]), float(rsize[1]))
        if math.hypot(float(rpos[0]) - start_xy[0], float(rpos[1]) - start_xy[1]) <= 0.08:
            if abs(rfp - orig_fp) <= 0.05 and (not orig_cat or row.get("category") == orig_cat):
                return row
    return None


async def transport_put_back(ego, support, at):
    """Release the held track onto a support. True when the hand is empty afterwards."""
    if support is None:
        return False
    summary = await ego.summary()
    result = await transport_place_reach(
        ego, summary, support, at=at, avoid=(), keep_away=0.1, keep_out=(),
    )
    return result.get("status") == "complete"


def _grasp_on_approach_ray(summary, obj, approach_yaw, approach_tol_rad):
    """True when robot already stands cleanly on the requested approach ray with a fresh low-uncertainty track."""
    if approach_yaw is None or float(obj.get("uncertaintyM") or 0.0) > 0.02 or float(obj.get("lastSeenAgoS") or 0.0) > 30.0:
        return False
    me = summary.get("self") or {}
    pos = obj.get("position") or ()
    if len(pos) < 2 or not (_finite_number(me.get("x")) and _finite_number(me.get("y")) and _finite_number(me.get("yawDeg"))):
        return False
    dx = float(pos[0]) - float(me["x"])
    dy = float(pos[1]) - float(me["y"])
    dist = math.hypot(dx, dy)
    if dist < 0.55 or dist > 1.55:
        return False
    ray_err = abs(transport_wrap(math.atan2(dy, dx) - float(approach_yaw)))
    face_err = abs(transport_wrap(math.radians(float(me["yawDeg"])) - float(approach_yaw)))
    return ray_err <= min(float(approach_tol_rad), 0.15) and face_err <= float(approach_tol_rad)


def _grasp_approach_distance(summary, obj, stand_ang, base_dist=0.85):
    """Ensure pre-position distance along stand_ang clears obj's support half-extent."""
    sup_id = obj.get("on")
    if not sup_id:
        return base_dist
    sup = next((row for row in (summary.get("objects") or ()) if row.get("id") == sup_id), None)
    sz = (sup or {}).get("sizeM") or (sup or {}).get("extentM") or ()
    if not sup or len(sz) < 2:
        return base_dist
    syaw = math.radians(float(sup.get("yawDeg") or 0.0))
    rel = stand_ang - syaw
    edge_r = abs((float(sz[0]) / 2.0) * math.cos(rel)) + abs((float(sz[1]) / 2.0) * math.sin(rel))
    return max(base_dist, edge_r + 0.50)


def _grasp_approach_ok(receipt, approach_yaw, approach_tol_rad):
    """True when no approach heading was requested or receipt.plan.yaw is within tolerance."""
    if approach_yaw is None:
        return True, None
    plan = (receipt or {}).get("plan") or {}
    plan_yaw = plan.get("yaw")
    if plan_yaw is None or not _finite_number(plan_yaw):
        return False, None
    err = abs(transport_wrap(float(plan_yaw) - float(approach_yaw)))
    return err <= float(approach_tol_rad), float(plan_yaw)


async def transport_pick_direct(ego, summary, obj, attempts=3, support=None, home=None, protected_ids=(),
                                keep_contents=False, approach_yaw=None, approach_tol_rad=0.2618):
    """Grasp one bound track. An acceptable prediction is run for 1200 s, with up to 3 polls."""
    held = transport_held(summary)
    if held == obj["id"]:
        return make_result(
            "complete", "The hand already holds the selected track.",
            held_after=held, facts=[make_fact(
                "The selected track is already held.", "observed",
                {"method": "ego.summary", "id": obj["id"], "t": summary.get("t")},
            )],
        )
    if held not in (None, "unknown"):
        await transport_put_back(ego, support, home)
        summary = await ego.summary()
        return make_result(
            "blocked", "The hand held a different track, so it was put back.",
            held_after=transport_held(summary),
            remaining=["clear the hand and grasp the selected track"],
        )
    orig_obj = dict(obj)
    start_xy = [float(obj["position"][0]), float(obj["position"][1])] if obj.get("position") else None
    had_inner = bool(_grasp_inner_tracks(summary, obj))
    need_rim_prepos = had_inner and approach_yaw is None
    need_heading_prepos = approach_yaw is not None
    heading_offsets = (0.0, 0.16, -0.16, 0.30, -0.30)
    last = None
    last_heading_msg = None
    for attempt in range(max(1, int(attempts))):
        if need_heading_prepos and approach_yaw is not None:
            if attempt > 0 or not _grasp_on_approach_ray(summary, obj, approach_yaw, approach_tol_rad):
                stand_ang = transport_wrap(float(approach_yaw) + math.pi + heading_offsets[attempt % len(heading_offsets)])
                dist_pre = _grasp_approach_distance(summary, obj, stand_ang, 0.85 if attempt % 2 == 0 else 0.96)
                ego.log(f"pick {obj['id']}: pre-positioning for approach_yaw={math.degrees(approach_yaw):.1f} deg")
                await transport_view_approach(ego, summary, obj, dist_pre, side=stand_ang, absolute=True)
                summary = await ego.summary()
                obj = next((row for row in summary["objects"] if row["id"] == obj["id"]), obj)
        elif need_rim_prepos:
            need_rim_prepos = False
            safe_bearing = _grasp_safest_rim_bearing(summary, obj)
            if safe_bearing is not None:
                ego.log(f"pick {obj['id']}: loaded container; approaching safest rim bearing {safe_bearing:.2f} rad")
                await transport_view_approach(ego, summary, obj, 0.85, side=safe_bearing, absolute=True)
                summary = await ego.summary()
                obj = next((row for row in summary["objects"] if row["id"] == obj["id"]), obj)
        annotated_id = obj["id"]
        marked_pourable, orig_affs = await _grasp_ensure_pourable(
            ego, summary, obj, had_inner=had_inner, keep_contents=keep_contents, protected_ids=protected_ids,
        )
        try:
            receipt = await ego.predict("pick", target=obj["id"])
        except Exception:
            if marked_pourable:
                try:
                    await ego.annotate(annotated_id, affordances=orig_affs)
                except Exception:  # noqa: BLE001
                    pass
            raise
        if not receipt.get("withinRiskLimit") and marked_pourable:
            try:
                await ego.annotate(annotated_id, affordances=orig_affs)
                marked_pourable = False
                receipt = await ego.predict("pick", target=obj["id"])
            except Exception:  # noqa: BLE001
                pass
        if not receipt.get("withinRiskLimit"):
            ego.log(f"pick {obj['id']} try {attempt}: {transport_pick_brief(receipt)}")
            last = receipt
            fresh = await ego.summary()
            look_side = transport_wrap(float(approach_yaw) + math.pi) if approach_yaw is not None else None
            await transport_view_clearance(ego, fresh, obj, 0.85, side=look_side, looks=2)
            fresh = await ego.summary()
            obj = next((row for row in fresh["objects"] if row["id"] == obj["id"]), None)
            if obj is None:
                return make_result(
                    "unknown", "The selected track was not seen after looking.",
                    remaining=["locate the selected track"], held_after=transport_held(fresh),
                )
            annotated_id = obj["id"]
            marked_pourable, orig_affs = await _grasp_ensure_pourable(
                ego, fresh, obj, had_inner=had_inner, keep_contents=keep_contents, protected_ids=protected_ids,
            )
            try:
                receipt = await ego.predict("pick", target=obj["id"])
            except Exception:
                if marked_pourable:
                    try:
                        await ego.annotate(annotated_id, affordances=orig_affs)
                    except Exception:  # noqa: BLE001
                        pass
                raise
            if not receipt.get("withinRiskLimit") and marked_pourable:
                try:
                    await ego.annotate(annotated_id, affordances=orig_affs)
                    marked_pourable = False
                    receipt = await ego.predict("pick", target=obj["id"])
                except Exception:  # noqa: BLE001
                    pass
            if not receipt.get("withinRiskLimit"):
                ego.log(f"pick {obj['id']} after look: {transport_pick_brief(receipt)}")
                last = receipt
                continue
        heading_ok, plan_yaw = _grasp_approach_ok(receipt, approach_yaw, approach_tol_rad)
        if not heading_ok:
            if marked_pourable:
                try:
                    await ego.annotate(annotated_id, affordances=orig_affs)
                except Exception:  # noqa: BLE001
                    pass
                marked_pourable = False
            got_txt = "missing" if plan_yaw is None else f"{math.degrees(plan_yaw):.1f} deg"
            want_txt = f"{math.degrees(float(approach_yaw)):.1f} deg (+/-{math.degrees(float(approach_tol_rad)):.1f})"
            last_heading_msg = f"Planned pick heading {got_txt} did not match requested {want_txt}."
            ego.log(f"pick {obj['id']} try {attempt}: {last_heading_msg} Refusing execution.")
            summary = await ego.summary()
            continue
        try:
            job = await transport_finish(ego, receipt, 1200.0, 3, 1200.0)
        except SkillError as exc:
            if marked_pourable:
                try:
                    await ego.annotate(annotated_id, affordances=orig_affs)
                except Exception:  # noqa: BLE001
                    pass
                marked_pourable = False
            ego.log(f"pick {obj['id']}: receipt refused: {str(exc)[:120]}")
            continue
        summary = await ego.summary()
        held = transport_held(summary)
        ego.log(f"pick {obj['id']}: {job.get('state')} {str(job.get('message'))[:140]} holding={held}")
        if held == obj["id"]:
            if had_inner or keep_contents:
                await transport_observe(ego)
                summary = await ego.summary()
                left_box = _grasp_container_left_behind(summary, orig_obj, start_xy)
                if left_box is not None:
                    if marked_pourable:
                        try:
                            await ego.annotate(annotated_id, affordances=orig_affs)
                        except Exception:  # noqa: BLE001
                            pass
                        marked_pourable = False
                    ego.log(f"pick {obj['id']}: container {left_box['id']} stayed behind (inner item attached); putting back")
                    put_ok = await transport_put_back(ego, left_box, None)
                    summary = await ego.summary()
                    if not put_ok or transport_held(summary) not in (None, "unknown"):
                        return make_result(
                            "blocked",
                            f"Grasped an inner item instead of container {left_box['id']} and could not put it back.",
                            held_after=transport_held(summary),
                            remaining=["set down the inner item and grasp the container rim"],
                        )
                    obj = next((row for row in summary["objects"] if row["id"] == left_box["id"]), left_box)
                    need_rim_prepos = True
                    continue
            if keep_contents:
                await _grasp_mark_held_pourable(ego, summary, held, orig_obj)
            return make_result(
                "complete", "The selected track is held.",
                held_after=held, facts=[make_fact(
                    "The grasp closed on the selected track.", "observed",
                    {"method": "ego.summary", "id": held, "t": summary.get("t")},
                )],
            )
        if marked_pourable:
            try:
                await ego.annotate(annotated_id, affordances=orig_affs)
            except Exception:  # noqa: BLE001
                pass
            marked_pourable = False
        if held not in (None, "unknown"):
            back = home
            if back is None and obj.get("position"):
                back = [float(obj["position"][0]), float(obj["position"][1])]
            await transport_put_back(ego, support, back)
            summary = await ego.summary()
            return make_result(
                "blocked", "The hand closed on a different track, so it was put back.",
                held_after=transport_held(summary),
                remaining=["grasp the selected track"],
            )
        summary = await ego.summary()
        obj = next((row for row in summary["objects"] if row["id"] == obj["id"]), None)
        if obj is None:
            return make_result(
                "unknown", "The selected track was not seen after a failed grasp.",
                remaining=["locate the selected track"], held_after=transport_held(summary),
            )
    summary = await ego.summary()
    reason = last_heading_msg or f"The grasp was not accepted: {transport_pick_brief(last or {})}"
    return make_result(
        "blocked", reason,
        held_after=transport_held(summary), remaining=["grasp the selected track"],
    )


async def transport_pick_tracked(ego, obj, hint, attempt, exclude=(), keep_contents=False,
                                 approach_yaw=None, approach_tol_rad=0.2618):
    """Grasp used by a transfer. A fresh first try does not look unless heading or rim positioning applies."""
    summary = await ego.summary()
    orig_obj = dict(obj)
    start_xy = [float(obj["position"][0]), float(obj["position"][1])] if obj.get("position") else None
    had_inner = bool(_grasp_inner_tracks(summary, obj))
    stale = (obj.get("uncertaintyM") or 0.0) > 0.02 or (obj.get("lastSeenAgoS") or 0.0) > 30.0
    if approach_yaw is not None:
        if attempt > 1 or not _grasp_on_approach_ray(summary, obj, approach_yaw, approach_tol_rad):
            heading_offsets = (0.0, 0.16, -0.16)
            stand_ang = transport_wrap(float(approach_yaw) + math.pi + heading_offsets[(max(1, int(attempt)) - 1) % len(heading_offsets)])
            dist_pre = _grasp_approach_distance(summary, obj, stand_ang, 0.85)
            ego.log(f"pick {obj['id']}: pre-positioning for approach_yaw={math.degrees(approach_yaw):.1f} deg")
            await transport_view_approach(ego, summary, obj, dist_pre, side=stand_ang, absolute=True)
            summary = await ego.summary()
            obj = transport_rematch(summary["objects"], obj["id"], hint, exclude=exclude) or obj
    elif had_inner or keep_contents:
        safe_bearing = _grasp_safest_rim_bearing(summary, obj)
        if safe_bearing is not None:
            ego.log(f"pick {obj['id']}: loaded container; pre-positioning to safest rim {safe_bearing:.2f} rad")
            await transport_view_approach(ego, summary, obj, 0.85, side=safe_bearing, absolute=True)
            summary = await ego.summary()
            obj = transport_rematch(summary["objects"], obj["id"], hint, exclude=exclude) or obj
    elif attempt > 1 or stale:
        await transport_view_approach(ego, summary, obj, 0.9, None if attempt < 3 else 1.0)
        summary = await ego.summary()
        obj = transport_rematch(summary["objects"], obj["id"], hint, exclude=exclude) or obj
    annotated_id = obj["id"]
    marked_pourable, orig_affs = await _grasp_ensure_pourable(
        ego, summary, obj, had_inner=had_inner, keep_contents=keep_contents,
    )
    try:
        receipt, obj = await transport_predict_pick(ego, obj, hint, exclude)
    except Exception:
        if marked_pourable:
            try:
                await ego.annotate(annotated_id, affordances=orig_affs)
            except Exception:  # noqa: BLE001
                pass
        raise
    if not receipt.get("withinRiskLimit") and marked_pourable:
        try:
            await ego.annotate(annotated_id, affordances=orig_affs)
            marked_pourable = False
            receipt, obj = await transport_predict_pick(ego, obj, hint, exclude)
        except Exception:  # noqa: BLE001
            pass
    tries = 0
    emptied = False
    while not receipt.get("withinRiskLimit") and tries < 3:
        inner = [] if keep_contents else transport_held_contents(receipt, obj["id"])
        if inner and not emptied and obj.get("on"):
            emptied = True
            for cid in inner:
                ego.log(f"pick {obj['id']}: it holds {cid}; taking that out first")
                try:
                    await transport_fit_given(ego, {
                        "object": {"id": cid}, "destination": {"id": obj["on"]}, "attempts": 2, "fit": "given",
                    })
                except SkillError as exc:
                    ego.log(f"taking {cid} out of {obj['id']}: {str(exc)[:120]}")
            summary = await ego.summary()
            obj = transport_rematch(summary["objects"], obj["id"], hint, exclude=exclude) or obj
            had_inner = bool(_grasp_inner_tracks(summary, obj))
            receipt, obj = await transport_predict_pick(ego, obj, hint, exclude)
            continue
        tries += 1
        ego.log(f"pick {obj['id']}: {transport_short(receipt)}; looking closer")
        summary = await ego.summary()
        if approach_yaw is not None:
            retry_ang = transport_wrap(float(approach_yaw) + math.pi + (0.0, 0.18, -0.18)[tries - 1])
            await transport_view_approach(ego, summary, obj, 0.85, side=retry_ang, absolute=True)
        else:
            await transport_view_approach(
                ego, summary, obj, 0.9 if tries < 3 else 0.75, [None, 0.8, -0.8][tries - 1],
            )
        summary = await ego.summary()
        obj = transport_rematch(summary["objects"], obj["id"], hint, exclude=exclude) or obj
        had_inner = bool(_grasp_inner_tracks(summary, obj))
        annotated_id = obj["id"]
        marked_pourable, orig_affs = await _grasp_ensure_pourable(
            ego, summary, obj, had_inner=had_inner, keep_contents=keep_contents,
        )
        try:
            receipt, obj = await transport_predict_pick(ego, obj, hint, exclude)
        except Exception:
            if marked_pourable:
                try:
                    await ego.annotate(annotated_id, affordances=orig_affs)
                except Exception:  # noqa: BLE001
                    pass
            raise
        if not receipt.get("withinRiskLimit") and marked_pourable:
            try:
                await ego.annotate(annotated_id, affordances=orig_affs)
                marked_pourable = False
                receipt, obj = await transport_predict_pick(ego, obj, hint, exclude)
            except Exception:  # noqa: BLE001
                pass
    if not receipt.get("withinRiskLimit"):
        if marked_pourable:
            try:
                await ego.annotate(annotated_id, affordances=orig_affs)
            except Exception:  # noqa: BLE001
                pass
        return None, obj, transport_short(receipt)
    heading_ok, plan_yaw = _grasp_approach_ok(receipt, approach_yaw, approach_tol_rad)
    if not heading_ok:
        if marked_pourable:
            try:
                await ego.annotate(annotated_id, affordances=orig_affs)
            except Exception:  # noqa: BLE001
                pass
        got_txt = "missing" if plan_yaw is None else f"{math.degrees(plan_yaw):.1f} deg"
        want_txt = f"{math.degrees(float(approach_yaw)):.1f} deg (+/-{math.degrees(float(approach_tol_rad)):.1f})"
        ego.log(f"pick {obj['id']}: planned heading {got_txt} != requested {want_txt}; refusing execution")
        return None, obj, f"approach heading mismatch ({got_txt} vs {want_txt})"
    try:
        job = await transport_finish(ego, receipt, 600.0, 6, 300.0)
    except SkillError as exc:
        if marked_pourable:
            try:
                await ego.annotate(annotated_id, affordances=orig_affs)
            except Exception:  # noqa: BLE001
                pass
        return None, obj, f"receipt refused: {str(exc)[:120]}"
    summary = await ego.summary()
    held = transport_held(summary)
    if held is not None and (had_inner or keep_contents):
        await transport_observe(ego)
        summary = await ego.summary()
        left_box = _grasp_container_left_behind(summary, orig_obj, start_xy)
        if left_box is not None:
            if marked_pourable:
                try:
                    await ego.annotate(annotated_id, affordances=orig_affs)
                except Exception:  # noqa: BLE001
                    pass
            ego.log(f"pick {obj['id']}: container {left_box['id']} remained at source; putting inner item back")
            put_ok = await transport_put_back(ego, left_box, None)
            if not put_ok:
                return None, left_box, "grasped inner item instead of container and put-back failed"
            return None, left_box, "grasped inner item instead of container"
    if held not in (None, "unknown") and keep_contents:
        await _grasp_mark_held_pourable(ego, summary, held, orig_obj)
    if held is None and marked_pourable:
        try:
            await ego.annotate(annotated_id, affordances=orig_affs)
        except Exception:  # noqa: BLE001
            pass
    ego.log(f"pick {obj['id']}: {job.get('state')} {str(job.get('message'))[:120]} holding={held}")
    return held, obj, f"{job.get('state')}: {str(job.get('message'))[:120]}"
