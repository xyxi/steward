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


def transport_edge_yaw(support, me, held_yaw, held_size=None, long_edge=False):
    """Target yaw aligning the held object's long axis with the support edge (closest half-turn to held_yaw)."""
    yaw = math.radians(support.get("yawDeg") or 0.0)
    sx, sy = (support.get("sizeM") or support.get("extentM") or [1.0, 1.0])[:2]
    if long_edge:
        edge = yaw if float(sx) >= float(sy) else yaw + math.pi / 2.0
    else:
        dx, dy = me[0] - support["position"][0], me[1] - support["position"][1]
        lx = math.cos(yaw) * dx + math.sin(yaw) * dy
        ly = -math.sin(yaw) * dx + math.cos(yaw) * dy
        edge = yaw if abs(ly) / max(sy / 2, 1e-3) >= abs(lx) / max(sx / 2, 1e-3) else yaw + math.pi / 2
    across = 0.0
    if held_size and len(held_size) >= 2:
        hsx, hsy = float(held_size[0]), float(held_size[1])
        if max(hsx, hsy) > min(hsx, hsy) * 1.15 and hsy > hsx:
            across = math.pi / 2.0
    shaft = held_yaw + across
    first, second = transport_wrap(edge), transport_wrap(edge + math.pi)
    target_shaft = first if abs(transport_wrap(first - shaft)) <= abs(transport_wrap(second - shaft)) else second
    return transport_wrap(target_shaft - across)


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


def transport_face_toward_yaw(summary, place_xy, face_toward, feature_axis_rad=math.pi / 2.0):
    """Compute world release yaw so a local feature axis points from place_xy toward face_toward."""
    if place_xy is None or face_toward is None:
        return None, "missing reference point for face_toward"
    ref_xy = None
    if isinstance(face_toward, dict) and ("xy" in face_toward or "frame" in face_toward):
        ref_xy = face_toward.get("xy")
    else:
        resolved = resolve_selector(summary, face_toward)
        selected = resolved.get("selected")
        if selected is None:
            if resolved.get("candidates"):
                return None, "ambiguous face_toward selector"
            return None, "no track matches face_toward selector"
        ref_xy = _object_xy(selected)
    if ref_xy is None or len(ref_xy) < 2:
        return None, "face_toward target has no map position"
    dx = float(ref_xy[0]) - float(place_xy[0])
    dy = float(ref_xy[1]) - float(place_xy[1])
    if math.hypot(dx, dy) < 1e-4:
        return None, "face_toward reference coincides with placement point"
    bearing = math.atan2(dy, dx)
    return transport_wrap(bearing - float(feature_axis_rad)), None


async def transport_approach_broadside(ego, summary, support):
    """Best-effort move to a large support's broadside when holding a pourable load on a narrow end."""
    if not support or not support.get("position"):
        return summary
    sz = support.get("sizeM") or support.get("extentM") or ()
    me = summary.get("self") or {}
    if len(sz) < 2 or not (_finite_number(me.get("x")) and _finite_number(me.get("y"))):
        return summary
    sx, sy = float(sz[0]), float(sz[1])
    if max(sx, sy) < 0.80 or abs(sx - sy) < 0.15:
        return summary
    cx, cy = float(support["position"][0]), float(support["position"][1])
    mx, my = float(me["x"]), float(me["y"])
    yaw = math.radians(float(support.get("yawDeg") or 0.0))
    c, s = math.cos(yaw), math.sin(yaw)
    lx_me = c * (mx - cx) + s * (my - cy)
    ly_me = -s * (mx - cx) + c * (my - cy)
    hx, hy = sx / 2.0, sy / 2.0
    # Only reposition if currently approaching from the narrow/short end (long reach to centre).
    if sx >= sy:
        if abs(ly_me) / max(hy, 1e-3) >= abs(lx_me) / max(hx, 1e-3):
            return summary
        signs = (1.0, -1.0) if ly_me >= 0.0 else (-1.0, 1.0)
        targets = [(0.0, sg * (hy + 0.56)) for sg in signs]
    else:
        if abs(lx_me) / max(hx, 1e-3) >= abs(ly_me) / max(hy, 1e-3):
            return summary
        signs = (1.0, -1.0) if lx_me >= 0.0 else (-1.0, 1.0)
        targets = [(sg * (hx + 0.56), 0.0) for sg in signs]
    held_cur = transport_held(summary)
    skip_ids = {held_cur} if held_cur not in (None, "unknown") else ()
    boxes = transport_support_boxes(summary.get("objects") or (), exclude_ids=skip_ids)
    for lx, ly in targets:
        wx = cx + c * lx - s * ly
        wy = cy + s * lx + c * ly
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
            return await ego.summary()
    return summary


async def transport_refresh_support(ego, summary, support, *, close_rel=False, strict_offset=False):
    """Refresh stale or distant destination support localization before placing."""
    pos = support.get("position") or ()
    if len(pos) < 2 or not (_finite_number(pos[0]) and _finite_number(pos[1])):
        return summary, support
    me_row = summary.get("self") or {}
    me = [float(me_row.get("x", pos[0])), float(me_row.get("y", pos[1]))]
    ssz = support.get("sizeM") or support.get("extentM") or ()
    sx = float(ssz[0]) if len(ssz) >= 1 and _finite_number(ssz[0]) else 0.0
    sy = float(ssz[1]) if len(ssz) >= 2 and _finite_number(ssz[1]) else 0.0
    small_sup = (len(ssz) < 2) or (min(sx, sy) <= 0.55)
    sup_unc = float(support.get("uncertaintyM") or 0.0)
    sup_age = float(support.get("lastSeenAgoS") or 0.0)
    dist = transport_distance(me, pos[:2])
    need_refresh = (small_sup and sup_unc >= 0.05) or (
        (close_rel or strict_offset) and (sup_unc >= 0.025 or dist > 1.5 or sup_age > 15.0)
    )
    if not need_refresh:
        if close_rel:
            summary = await transport_approach_broadside(ego, summary, support)
            support = next((row for row in summary.get("objects") or () if row.get("id") == support["id"]), support)
        return summary, support
    side_ang = None
    abs_side = False
    if close_rel and max(sx, sy) >= 0.80 and abs(sx - sy) >= 0.08:
        syaw = math.radians(float(support.get("yawDeg") or 0.0))
        c, s = math.cos(syaw), math.sin(syaw)
        dx, dy = me[0] - float(pos[0]), me[1] - float(pos[1])
        lx, ly = c * dx + s * dy, -s * dx + c * dy
        if sx >= sy:
            side_ang = transport_wrap(syaw + (math.pi / 2.0 if ly >= 0.0 else -math.pi / 2.0))
        else:
            side_ang = transport_wrap(syaw + (0.0 if lx >= 0.0 else math.pi))
        abs_side = True
    ego.log(f"refresh support {support['id']}: unc={sup_unc:.3f} m dist={dist:.2f} m age={sup_age:.1f} s")
    await transport_view_approach(ego, summary, support, 1.1, side=side_ang, absolute=abs_side)
    summary = await ego.summary()
    support = next((row for row in summary.get("objects") or () if row.get("id") == support["id"]), support)
    return summary, support


async def _place_optimize_gentle_reach(
    ego, support, extra, receipt, *, center_target=False, spot_excluded=None, allow_180_flip=False,
    predict_budget=None, time_budget_s=None, started_t=None, held_obj=None,
):
    """Minimize reach on gentle-load placements via near-side rim 180-deg flip and footprint-bounded inward bias."""
    if not extra.get("closeRelease"):
        return extra, receipt

    async def _can_probe(need=1):
        if predict_budget is not None:
            limit = predict_budget.get("limit")
            if limit is not None and predict_budget["used"] + int(need) > limit:
                return False
        if time_budget_s is not None:
            clock = await ego.summary()
            if transport_budget_issue(started_t, clock.get("t"), time_budget_s):
                return False
        return True

    def _plan_path_len(p):
        pl = (p or {}).get("pathLength")
        if _finite_number(pl) and float(pl) >= 0.0:
            return float(pl)
        pts = (p or {}).get("path")
        if not isinstance(pts, (list, tuple)) or not pts:
            return None
        for pt in pts:
            if not (isinstance(pt, (list, tuple)) and len(pt) >= 2 and _finite_number(pt[0]) and _finite_number(pt[1])):
                return None
        if len(pts) == 1:
            return 0.0
        total = 0.0
        for i in range(len(pts) - 1):
            a, b = pts[i], pts[i + 1]
            total += math.hypot(float(b[0]) - float(a[0]), float(b[1]) - float(a[1]))
        return total

    plan = receipt.get("plan") or {}
    plan_reach = plan.get("reach")
    plan_yaw = plan.get("yaw")
    if not (_finite_number(plan_reach) and _finite_number(plan_yaw)):
        return extra, receipt
    plan_reach = float(plan_reach)
    plan_path_len = _plan_path_len(plan)
    safe_target = 0.350
    long_drive = allow_180_flip and extra.get("yaw") is not None and plan_path_len is not None and plan_path_len > 1.0
    if plan_reach <= 0.352 and not long_drive:
        return extra, receipt
    # Step 1: When orientation is symmetric (auto-squared/along_edge, never explicit caller yaw), test a 180-deg
    # flip so the gripped rim sits on the near side while preserving exact edge alignment — triggered both when
    # reach > 0.352 m (even with wristPitch >= 0.15) and when the initial yaw forces a long (> 1.0 m) drive-around.
    if allow_180_flip and extra.get("yaw") is not None and await _can_probe():
        fy = round(transport_wrap(float(extra["yaw"]) + math.pi), 4)
        cand_extra = dict(extra)
        cand_extra["yaw"] = fy
        if predict_budget is not None:
            predict_budget["used"] += 1
        try:
            cand = await ego.predict("place", on=support["id"], **cand_extra)
        except Exception:  # noqa: BLE001
            cand = None
        if cand and cand.get("withinRiskLimit"):
            cand_plan = cand.get("plan") or {}
            cand_spot = cand_plan.get("spot")
            cand_reach = cand_plan.get("reach")
            cand_yaw = cand_plan.get("yaw")
            cand_path_len = _plan_path_len(cand_plan)
            shorter_reach = _finite_number(cand_reach) and float(cand_reach) < plan_reach - 0.05
            risk_ok = float(cand.get("risk") or 0.0) <= float(receipt.get("risk") or 0.0) + 0.05
            shorter_drive = (
                long_drive and risk_ok and cand_path_len is not None and _finite_number(cand_reach)
                and float(cand_reach) <= max(plan_reach + 0.02, 0.355)
                and cand_path_len < plan_path_len - 0.60
            )
            if (spot_excluded is None or not spot_excluded(cand_spot)) and (shorter_reach or shorter_drive):
                p_from = f"{plan_path_len:.2f}" if plan_path_len is not None else "?"
                p_to = f"{cand_path_len:.2f}" if cand_path_len is not None else "?"
                ego.log(
                    f"gentle rim flip on {support['id']}: reach {plan_reach:.3f} -> {float(cand_reach):.3f} m, "
                    f"path {p_from} -> {p_to} m (yaw={fy})"
                )
                extra, receipt = cand_extra, cand
                plan = cand_plan
                plan_reach = float(cand_reach)
                if _finite_number(cand_yaw):
                    plan_yaw = cand_yaw
                if plan_reach <= 0.352:
                    return extra, receipt
    if plan_reach <= 0.352:
        return extra, receipt
    # Step 1b: When an explicit heading was requested (cannot flip yaw) and the gripped rim sits on the far side
    # (reach > 0.46 m or tilted wrist), reposition the base to the opposite broadside so exact yaw is preserved
    # while bringing the gripped rim to the near side. Reserve budget for navigate + post-move place before moving.
    pitch_now = (receipt.get("plan") or {}).get("wristPitch")
    far_side_rim = plan_reach > 0.46 or (pitch_now is not None and _finite_number(pitch_now) and abs(float(pitch_now)) >= 0.15)
    if (not allow_180_flip and extra.get("yaw") is not None and far_side_rim and await _can_probe(need=2)):
        sup_sz_b = support.get("extentM") or support.get("sizeM") or ()
        sup_pos_b = support.get("position") or ()
        if len(sup_sz_b) >= 2 and len(sup_pos_b) >= 2 and max(float(sup_sz_b[0]), float(sup_sz_b[1])) >= 0.60:
            snap_b = await ego.summary()
            me_b = snap_b.get("self") or {}
            if _finite_number(me_b.get("x")) and _finite_number(me_b.get("y")):
                sx_b, sy_b = float(sup_sz_b[0]), float(sup_sz_b[1])
                cx_b, cy_b = float(sup_pos_b[0]), float(sup_pos_b[1])
                mx_b, my_b = float(me_b["x"]), float(me_b["y"])
                syaw_b = math.radians(float(support.get("yawDeg") or 0.0))
                cb, sb = math.cos(syaw_b), math.sin(syaw_b)
                lx_b = cb * (mx_b - cx_b) + sb * (my_b - cy_b)
                ly_b = -sb * (mx_b - cx_b) + cb * (my_b - cy_b)
                # Project planned dock forward (+cos(plan_yaw), +sin(plan_yaw)) across support to find opposite broadside.
                fwd_x, fwd_y = math.cos(float(plan_yaw)), math.sin(float(plan_yaw))
                dlx_p = cb * fwd_x + sb * fwd_y
                dly_p = -sb * fwd_x + cb * fwd_y
                if sx_b >= sy_b:
                    opp_sign = (1.0 if dly_p >= 0.0 else -1.0) if abs(dly_p) >= 0.25 else (-1.0 if ly_b >= 0.0 else 1.0)
                    opp_lx, opp_ly = 0.0, opp_sign * (sy_b / 2.0 + 0.56)
                else:
                    opp_sign = (1.0 if dlx_p >= 0.0 else -1.0) if abs(dlx_p) >= 0.25 else (-1.0 if lx_b >= 0.0 else 1.0)
                    opp_lx, opp_ly = opp_sign * (sx_b / 2.0 + 0.56), 0.0
                wx_b = cx_b + cb * opp_lx - sb * opp_ly
                wy_b = cy_b + sb * opp_lx + cb * opp_ly
                held_b = transport_held(snap_b)
                skip_b = {held_b} if held_b not in (None, "unknown") else ()
                boxes_b = transport_support_boxes(snap_b.get("objects") or (), exclude_ids=skip_b)
                if not boxes_b or transport_clear_of(boxes_b, wx_b, wy_b, 0.46):
                    nav_yaw_b = math.atan2(cy_b - wy_b, cx_b - wx_b)
                    if predict_budget is not None:
                        predict_budget["used"] += 1
                    try:
                        nav_r = await ego.predict("navigate", x=round(wx_b, 3), y=round(wy_b, 3), yaw=round(nav_yaw_b, 4))
                    except Exception:  # noqa: BLE001
                        nav_r = None
                    nav_risk = (nav_r or {}).get("risk")
                    nav_path = ((nav_r or {}).get("plan") or {}).get("path") or []
                    if (nav_r and nav_r.get("feasible") and nav_r.get("withinRiskLimit")
                            and _finite_number(nav_risk) and float(nav_risk) <= 0.08 and nav_path):
                        p_gap_b, _, _ = transport_path_clearance(nav_path, boxes_b)
                        if p_gap_b >= 0.44:
                            moved_ok = False
                            try:
                                nav_job = await transport_finish(ego, nav_r, 600.0, 6, 300.0)
                                moved_ok = nav_job.get("state") == "succeeded"
                            except SkillError:
                                moved_ok = False
                            if moved_ok:
                                snap_after = await ego.summary()
                                if transport_held(snap_after) in (None, "unknown"):
                                    return extra, {"withinRiskLimit": False, "feasible": False, "issues": ["held item lost during reposition"]}
                                if predict_budget is not None:
                                    predict_budget["used"] += 1
                                try:
                                    cand = await ego.predict("place", on=support["id"], **extra)
                                except Exception:  # noqa: BLE001
                                    cand = None
                                if cand and cand.get("withinRiskLimit"):
                                    cand_plan = cand.get("plan") or {}
                                    cand_spot = cand_plan.get("spot")
                                    cand_reach = cand_plan.get("reach")
                                    cand_yaw = cand_plan.get("yaw")
                                    if (spot_excluded is None or not spot_excluded(cand_spot)) and _finite_number(cand_reach):
                                        ego.log(f"gentle opposite-side reposition on {support['id']}: reach {plan_reach:.3f} -> {float(cand_reach):.3f} m")
                                        receipt = cand
                                        plan = cand_plan
                                        plan_reach = float(cand_reach)
                                        if _finite_number(cand_yaw):
                                            plan_yaw = cand_yaw
                                        if plan_reach <= 0.352:
                                            return extra, receipt
                                    else:
                                        return extra, {"withinRiskLimit": False, "feasible": False, "issues": ["repositioned placement spot excluded"]}
                                else:
                                    # Pose changed: invalidate stale pre-navigation receipt rather than executing it.
                                    return extra, (cand if isinstance(cand, dict) else {"withinRiskLimit": False, "feasible": False, "issues": ["repositioned placement plan unavailable"]})
    pitch = (receipt.get("plan") or {}).get("wristPitch")
    if pitch is not None and _finite_number(pitch) and abs(float(pitch)) >= 0.15:
        return extra, receipt
    if not center_target or plan_reach <= 0.352 or not await _can_probe():
        return extra, receipt
    hsz = (held_obj or {}).get("extentM") or (held_obj or {}).get("sizeM") or ()
    if len(hsz) >= 2 and _finite_number(hsz[0]) and _finite_number(hsz[1]):
        hx_h, hy_h = float(hsz[0]) / 2.0, float(hsz[1]) / 2.0
        held_fp = max(float(hsz[0]), float(hsz[1]))
        max_bias = min(0.072, max(0.030, 0.25 * held_fp))
    else:
        hx_h, hy_h = 0.0, 0.0
        max_bias = 0.055
    bias = min(max_bias, plan_reach - safe_target)
    if bias < 0.008:
        return extra, receipt
    # Step 2: Shift opposite plan["yaw"] (toward the docked base) in support-local coordinates, bounded by support interior.
    syaw = math.radians(float(support.get("yawDeg") or 0.0))
    ux_w = -math.cos(float(plan_yaw))
    uy_w = -math.sin(float(plan_yaw))
    c, s = math.cos(syaw), math.sin(syaw)
    dir_lx = c * ux_w + s * uy_w
    dir_ly = -s * ux_w + c * uy_w
    base_off = extra.get("offset") or [0.0, 0.0]
    bx, by = float(base_off[0]), float(base_off[1])
    sup_sz = support.get("extentM") or support.get("sizeM") or ()
    if len(sup_sz) >= 2 and _finite_number(sup_sz[0]) and _finite_number(sup_sz[1]) and max(hx_h, hy_h) > 0.0:
        sup_unc = float(support.get("uncertaintyM") or 0.0)
        edge_keep = float(extra.get("edgeKeep") or 0.03)
        cand_yaw = extra.get("yaw")
        if cand_yaw is not None and _finite_number(cand_yaw):
            rel_yaw = float(cand_yaw) - syaw
            rc, rs = abs(math.cos(rel_yaw)), abs(math.sin(rel_yaw))
            proj_hx = rc * hx_h + rs * hy_h
            proj_hy = rs * hx_h + rc * hy_h
        else:
            proj_hx = proj_hy = max(hx_h, hy_h)
        pad = edge_keep + 2.0 * sup_unc + 0.005
        lim_x = max(0.0, float(sup_sz[0]) / 2.0 - (proj_hx + pad))
        lim_y = max(0.0, float(sup_sz[1]) / 2.0 - (proj_hy + pad))
        avail = bias
        if abs(dir_lx) > 1e-6:
            edge_x = (lim_x - bx) / dir_lx if dir_lx > 0.0 else (-lim_x - bx) / dir_lx
            avail = min(avail, max(0.0, edge_x))
        if abs(dir_ly) > 1e-6:
            edge_y = (lim_y - by) / dir_ly if dir_ly > 0.0 else (-lim_y - by) / dir_ly
            avail = min(avail, max(0.0, edge_y))
        bias = avail
        if bias < 0.008:
            return extra, receipt
    new_off = [round(bx + dir_lx * bias, 4), round(by + dir_ly * bias, 4)]
    if math.hypot(new_off[0], new_off[1]) > max_bias + 0.002:
        return extra, receipt
    cand_extra = dict(extra)
    cand_extra["offset"] = new_off
    if predict_budget is not None:
        predict_budget["used"] += 1
    try:
        cand = await ego.predict("place", on=support["id"], **cand_extra)
    except Exception:  # noqa: BLE001
        return extra, receipt
    if not cand.get("withinRiskLimit"):
        return extra, receipt
    cand_spot = (cand.get("plan") or {}).get("spot")
    if spot_excluded is not None and spot_excluded(cand_spot):
        return extra, receipt
    cand_reach = (cand.get("plan") or {}).get("reach")
    crossed_safe = _finite_number(cand_reach) and float(cand_reach) <= 0.355 < plan_reach
    if _finite_number(cand_reach) and (crossed_safe or float(cand_reach) < plan_reach - 0.016):
        ego.log(f"gentle reach optimize on {support['id']}: reach {plan_reach:.3f} -> {float(cand_reach):.3f} m at offset {new_off}")
        return cand_extra, cand
    return extra, receipt


def transport_place_kwargs(offset, yaw, edge_keep, roll, align=False, flip=False, close_release=False):
    extra = {}
    if offset is not None:
        extra["offset"] = offset
        if edge_keep is not None:
            extra["edgeKeep"] = edge_keep
    if yaw is not None:
        extra["yaw"] = round(yaw, 3)
    if flip:
        extra["flip"] = True
    elif roll is not None:
        extra["roll"] = float(roll)
    if align:
        extra["alignHoles"] = False
    if close_release:
        extra["closeRelease"] = True
    return extra


async def transport_place_reach(ego, summary, support, *, at=None, yaw=None, edge_keep=None, roll=None, flip=False,
                                avoid=(), keep_away=0.1, keep_out=(), use_edge_yaw=False, long_edge=False,
                                clearance=None, time_budget_s=None, started_t=None, predict_limit=None,
                                plan_only=False, strict_yaw=False):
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
    support = next((row for row in summary["objects"] if row["id"] == support["id"]), support)
    old_sup_pos = list(support["position"][:2]) if support.get("position") and len(support["position"]) >= 2 else None
    obj = next((row for row in summary["objects"] if row["id"] == held), None)
    close_rel = bool(obj and "pourable" in (obj.get("affordances") or ()))
    if not plan_only:
        summary, support = await transport_refresh_support(
            ego, summary, support, close_rel=close_rel, strict_offset=(at is not None),
        )
        me = [summary["self"]["x"], summary["self"]["y"]]
        obj = next((row for row in summary["objects"] if row["id"] == held), obj)
        new_sup_pos = support.get("position") or ()
        if at and len(at) >= 2 and old_sup_pos is not None and len(new_sup_pos) >= 2:
            at = [
                float(at[0]) + (float(new_sup_pos[0]) - float(old_sup_pos[0])),
                float(at[1]) + (float(new_sup_pos[1]) - float(old_sup_pos[1])),
            ]
    if use_edge_yaw and obj is not None and not strict_yaw:
        yaw = transport_edge_yaw(
            support, me, math.radians(obj.get("yawDeg") or 0.0),
            held_size=obj.get("sizeM") or obj.get("extentM"), long_edge=long_edge,
        )
    fails = transport_fail_store().get(held, 0)
    if fails >= 3 and (at or yaw is not None) and not strict_yaw:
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
        if yaw is not None:
            tries.append((off, yaw))
            if use_edge_yaw:
                tries.append((off, transport_wrap(yaw + math.pi)))
        if not strict_yaw:
            tries.append((off, None))
    reach = transport_reach_spots(support, me, blocked, at)
    if reach:
        start = (fails * 4) % len(reach)
        picked = (reach[start:] + reach[:start])[:4]
        ego.log(f"reach {held}: {len(reach)} reachable spots on {support['id']}; trying "
                f"{[[round(world[0], 3), round(world[1], 3)] for world in picked]}")
        tries += [(transport_local_offset(support, world), yaw) for world in picked]
        if yaw is not None and not strict_yaw:
            tries.append((transport_local_offset(support, picked[0]), None))
    free_from = len(tries)
    tries += ([(None, yaw)] if yaw is not None else []) + ([] if (strict_yaw and yaw is not None) else [(None, None)])
    if len(tries) > 10:
        raise SkillError("reach release built more than 10 place tries")
    predicts = 0
    saw_edge_risk = False
    saw_no_spot = False
    flat_annotated = False
    for index, (off, heading) in enumerate(tries):
        if predict_limit is not None and predicts >= predict_limit:
            break
        if time_budget_s is not None:
            clock = await ego.summary()
            issue = transport_budget_issue(started_t, clock.get("t"), time_budget_s)
            if issue:
                return make_result("unknown", issue, held_after=transport_held(clock))
        extra = transport_place_kwargs(off, heading, edge_keep, roll, flip=flip, close_release=close_rel)
        receipt = await ego.predict("place", on=support["id"], **extra)
        predicts += 1
        if not receipt.get("withinRiskLimit"):
            issues_txt = " ".join(str(item) for item in (receipt.get("issues") or []))
            if not plan_only and not flat_annotated and any(
                k in issues_txt for k in ("does not nest", "too large to nest", "not a support", "neither a surface")
            ):
                ssz = support.get("sizeM") or support.get("extentM") or ()
                orig_saff = list(support.get("affordances") or ())
                saff = set(orig_saff)
                if (len(ssz) >= 3 and float(ssz[2]) <= 0.075 and min(float(ssz[0]), float(ssz[1])) >= 0.20
                        and "pullable" not in saff and "pourable" not in saff
                        and ("receptacle" in saff or "support-surface" not in saff)):
                    flat_annotated = True
                    new_saff = sorted((saff - {"receptacle", "container"}) | {"support-surface"})
                    try:
                        await ego.annotate(support["id"], affordances=new_saff)
                        retry_rcpt = await ego.predict("place", on=support["id"], **extra)
                        predicts += 1
                        if retry_rcpt.get("withinRiskLimit"):
                            receipt = retry_rcpt
                        else:
                            await ego.annotate(support["id"], affordances=orig_saff)
                    except Exception:  # noqa: BLE001
                        try:
                            await ego.annotate(support["id"], affordances=orig_saff)
                        except Exception:  # noqa: BLE001
                            pass
        if not receipt.get("withinRiskLimit"):
            ego.log(f"set down {held} {extra}: {transport_pick_brief(receipt)}")
            issues_l = " ".join(str(item) for item in (receipt.get("issues") or []))
            if "from the edge" in issues_l or "support uncertainty" in issues_l:
                saw_edge_risk = True
            if "no free spot" in issues_l or "occupied by" in issues_l:
                saw_no_spot = True
            continue
        spot = (receipt.get("plan") or {}).get("spot")
        if spot_excluded(spot):
            ego.log(f"set down {held}: spot {spot} is inside a caller exclusion zone; trying the next option")
            continue
        if plan_only:
            return {
                **make_result("complete", "Dry-run plan only (no physical release executed).", held_after=held),
                "plan_only": True, "feasible": True, "on": support["id"], "params": extra,
                "spot": [round(float(value), 3) for value in spot[:2]] if spot else None,
            }
        if index >= free_from:
            ego.log(f"reach {held}: no spot on the reachable strip was accepted; using the host free spot {spot}")
        is_center_off = (off is not None and len(off) >= 2 and math.hypot(float(off[0]), float(off[1])) <= 0.025)
        if not avoid and not keep_out:
            probe_budget = {"used": predicts, "limit": predict_limit}
            extra, receipt = await _place_optimize_gentle_reach(
                ego, support, extra, receipt, center_target=is_center_off,
                spot_excluded=spot_excluded, allow_180_flip=(use_edge_yaw and not strict_yaw),
                predict_budget=probe_budget, time_budget_s=time_budget_s, started_t=started_t,
                held_obj=obj,
            )
            predicts = probe_budget["used"]
            if not receipt.get("withinRiskLimit"):
                continue
            spot = (receipt.get("plan") or {}).get("spot")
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
    if (saw_edge_risk or saw_no_spot) and yaw is None and not flip and roll is None and (predict_limit is None or predicts < predict_limit):
        # Tight/uncertain-support recovery: approach if distant or uncertain, refresh observations, then try centre squared yaws.
        cur_obs = await ego.summary()
        cur_me = [cur_obs["self"]["x"], cur_obs["self"]["y"]]
        sup_pos = support.get("position") or ()
        sup_unc = float(support.get("uncertaintyM") or 0.0)
        if not plan_only and len(sup_pos) >= 2 and (transport_distance(cur_me, sup_pos[:2]) > 1.5 or sup_unc >= 0.03):
            await transport_view_approach(ego, cur_obs, support, 1.1)
        await transport_observe(ego)
        await transport_observe(ego)
        fresh_obs = await ego.summary()
        refreshed_sup = next((row for row in fresh_obs.get("objects") or () if row.get("id") == support["id"]), None)
        if refreshed_sup is not None:
            support = refreshed_sup
        sup_yaw = math.radians(float(support.get("yawDeg") or 0.0))
        recovery_tries = [
            {"offset": [0.0, 0.0], "yaw": round(transport_wrap(sup_yaw + k * (math.pi / 2.0)), 4)}
            for k in range(4)
        ]
        if saw_no_spot:
            recovery_tries.append({})
        for base_extra in recovery_tries:
            if predict_limit is not None and predicts >= predict_limit:
                break
            if time_budget_s is not None:
                clock = await ego.summary()
                issue = transport_budget_issue(started_t, clock.get("t"), time_budget_s)
                if issue:
                    return make_result("unknown", issue, held_after=transport_held(clock))
            extra = dict(base_extra)
            if edge_keep is not None and "offset" in extra:
                extra["edgeKeep"] = edge_keep
            if close_rel:
                extra["closeRelease"] = True
            receipt = await ego.predict("place", on=support["id"], **extra)
            predicts += 1
            if not receipt.get("withinRiskLimit"):
                continue
            spot = (receipt.get("plan") or {}).get("spot")
            if spot_excluded(spot):
                continue
            if plan_only:
                return {
                    **make_result("complete", "Dry-run plan only (no physical release executed).", held_after=held),
                    "plan_only": True, "feasible": True, "on": support["id"], "params": extra,
                    "spot": [round(float(value), 3) for value in spot[:2]] if spot else None,
                }
            try:
                job = await transport_finish(ego, receipt, 1200.0, 3, 1200.0)
            except SkillError:
                continue
            now = await ego.summary()
            if not transport_held(now):
                transport_fail_store().pop(held, None)
                return {
                    **make_result("complete", "The held track was put down.", held_after=None, facts=[make_fact(
                        "The held track was released centred and squared on the support.", "observed",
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
        fb_extra = {}
        if strict_yaw and yaw is not None:
            fb_extra["yaw"] = round(yaw, 3)
        if close_rel:
            fb_extra["closeRelease"] = True
        receipt = await ego.predict("place", on=support["id"], **fb_extra)
        spot = (receipt.get("plan") or {}).get("spot")
        if receipt.get("withinRiskLimit") and not spot_excluded(spot):
            if plan_only:
                return {
                    **make_result("complete", "The placement spot was planned.", held_after=held),
                    "feasible": True, "on": support["id"], "params": fb_extra,
                    "spot": [round(float(value), 3) for value in spot[:2]] if spot else None,
                }
            await transport_finish(ego, receipt, 1200.0, 3, 1200.0)
            now = await ego.summary()
            if not transport_held(now):
                transport_fail_store().pop(held, None)
                return {
                    **make_result("complete", "The held track was put down.", held_after=None),
                    "placed": held, "on": support["id"], "params": fb_extra,
                }
    if not plan_only:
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
