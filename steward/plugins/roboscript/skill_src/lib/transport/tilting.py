"""General held-container tilting/pouring skill over Steward's native pour primitive."""


def _tilt_long_axis(obj):
    """World heading (rad) of an elongated track's longer horizontal axis, or None if nearly square."""
    size = obj.get("sizeM") or obj.get("extentM") or ()
    if len(size) < 2 or not _finite_number(size[0]) or not _finite_number(size[1]):
        return None
    sx, sy = float(size[0]), float(size[1])
    lo, hi = min(sx, sy), max(sx, sy)
    if lo <= 1e-4 or hi / lo < 1.15:
        return None
    yaw = math.radians(float(obj.get("yawDeg") or 0.0))
    return transport_wrap(yaw if sx >= sy else yaw + math.pi / 2.0)


def _tilt_aligned(grip_yaw, long_yaw, axis):
    """True when roll about gripper +x tips along the requested container axis."""
    if axis == "current" or long_yaw is None:
        return True
    diff = transport_wrap(long_yaw - grip_yaw)
    if axis == "long_axis":
        return abs(math.sin(diff)) >= 0.707
    return abs(math.cos(diff)) >= 0.707


def _tilt_pick_sign(grip_yaw, down_dir):
    """Choose roll sign (+1 or -1) so the lowered side points closest to world angle down_dir."""
    # R_z(grip_yaw) @ R_x(roll): +roll lowers gripper -y (grip_yaw - pi/2); -roll lowers +y (grip_yaw + pi/2).
    return 1.0 if math.cos(down_dir - (grip_yaw - math.pi / 2.0)) >= 0.0 else -1.0


def _tilt_approach_bearing(long_yaw, axis, me_xy, obj_xy):
    """Choose broadside (long_axis) or end-on (short_axis) world bearing from object toward robot."""
    if axis == "long_axis":
        cands = (transport_wrap(long_yaw + math.pi / 2.0), transport_wrap(long_yaw - math.pi / 2.0))
    else:
        cands = (transport_wrap(long_yaw), transport_wrap(long_yaw + math.pi))
    cur = math.atan2(me_xy[1] - obj_xy[1], me_xy[0] - obj_xy[0])
    return min(cands, key=lambda ang: abs(transport_wrap(ang - cur)))


async def _tilt_wrist_yaw(ego):
    """Read current wrist yaw (rad) from ego.state() when exposed, else 0.0."""
    try:
        st = await ego.state()
    except Exception:  # noqa: BLE001 - optional runtime telemetry
        return 0.0
    if not isinstance(st, dict):
        return 0.0
    for container in (st, st.get("joints"), st.get("arm"), st.get("self")):
        if isinstance(container, dict):
            for key in ("wrist_yaw", "wristYaw"):
                val = container.get(key)
                if _finite_number(val):
                    return float(val)
    return 0.0


async def transport_tilt_container_run(ego, params):
    """Tilt or pour a held (or selected) container over a support while keeping it in the gripper."""
    data = parameter_fields(
        params if isinstance(params, dict) else {},
        "params",
        required=("support",),
        optional=(
            "container", "axis", "roll_rad", "down_direction_rad", "down_direction_deg",
            "offset", "allow_regrasp", "attempts",
        ),
    )
    support_sel = transport_selector(data["support"], "params.support")
    container_sel = transport_selector(data["container"], "params.container") if data.get("container") is not None else None
    axis = "current" if data.get("axis") is None else _parameter_choice(
        data["axis"], "params.axis", ("current", "long_axis", "short_axis"),
    )
    roll_rad = transport_optional_number(data, "roll_rad", "params")
    if roll_rad is not None and (abs(roll_rad) < 0.3 or abs(roll_rad) > math.pi):
        raise SkillError("params.roll_rad: expected magnitude between 0.3 and pi rad")
    down_rad = transport_optional_number(data, "down_direction_rad", "params")
    down_deg = transport_optional_number(data, "down_direction_deg", "params")
    if down_rad is not None and down_deg is not None:
        raise SkillError("params: pass down_direction_rad or down_direction_deg, not both")
    down_dir = math.radians(down_deg) if down_deg is not None else down_rad
    offset = _parameter_xy(data["offset"], "params.offset") if data.get("offset") is not None else None
    allow_regrasp = True if data.get("allow_regrasp") is None else data["allow_regrasp"]
    if type(allow_regrasp) is not bool:
        raise SkillError("params.allow_regrasp: expected a boolean")
    attempts = 2 if data.get("attempts") is None else transport_attempts(data["attempts"], "params.attempts", 1)

    summary, matches, _sup, _flags = await resolve_observed(ego, support_sel)
    held = transport_held(summary)
    support = matches["selected"]
    if support is None:
        if matches["candidates"]:
            return make_result(
                "ambiguous", "Select one support by id or a decisive ordering.",
                candidates=matches["candidates"], remaining=[dict(data)], held_after=held,
            )
        return make_result("unknown", "No support matches the selector.", remaining=[dict(data)], held_after=held)

    if held and container_sel is not None:
        held_row = next((row for row in summary.get("objects") or () if row.get("id") == held), None)
        if held == "unknown" or held_row is None or not resolve_selector(
            {"objects": [held_row], "self": summary.get("self") or {}}, container_sel
        )["selected"]:
            return make_result(
                "blocked", f"The hand holds {held}, which does not match the requested container.",
                remaining=[dict(data)], held_after=held,
            )

    if (held in (None, "unknown") or not held) and container_sel is not None:
        summary, c_matches, _csup, _cflags = await resolve_observed(ego, container_sel, summary=summary)
        target = c_matches["selected"]
        if target is None:
            if c_matches["candidates"]:
                return make_result(
                    "ambiguous", "Select one container by id or a decisive ordering.",
                    candidates=c_matches["candidates"], remaining=[dict(data)], held_after=transport_held(summary),
                )
            return make_result("unknown", "No container matches the selector.", remaining=[dict(data)],
                               held_after=transport_held(summary))
        long_yaw = _tilt_long_axis(target)
        me = summary.get("self") or {}
        pick_kw = {"object": {"id": target["id"]}, "keep_contents": True}
        if axis != "current" and long_yaw is not None and target.get("position") and _finite_number(me.get("x")) and _finite_number(me.get("y")):
            bearing = _tilt_approach_bearing(long_yaw, axis, (float(me["x"]), float(me["y"])), target["position"][:2])
            await transport_view_approach(ego, summary, target, 0.85, side=bearing, absolute=True)
            pick_kw["approach_yaw_rad"] = round(transport_wrap(bearing + math.pi), 4)
            pick_kw["approach_tol_deg"] = 25.0
        picked = await ego.call("pick_object", **pick_kw)
        if not picked.get("ok") and "approach_yaw_rad" in pick_kw:
            pick_kw["approach_yaw_rad"] = round(transport_wrap(pick_kw["approach_yaw_rad"] + math.pi), 4)
            picked = await ego.call("pick_object", **pick_kw)
        if not picked.get("ok") and "approach_yaw_rad" in pick_kw:
            picked = await ego.call("pick_object", object={"id": target["id"]}, keep_contents=True)
        summary = await ego.summary()
        held = transport_held(summary)
        if not picked.get("ok") or held in (None, "unknown") or not held:
            return make_result(
                picked.get("status") or "blocked",
                f"Could not grasp the requested container: {picked.get('message') or ''}",
                candidates=picked.get("candidates") or (), remaining=[dict(data)], held_after=held,
            )

    if held in (None, "unknown") or not held:
        return make_result(
            "blocked", "The hand is empty; hold a container or pass `container`.",
            remaining=[dict(data)], held_after=held,
        )

    held_row = next((row for row in summary.get("objects") or () if row.get("id") == held), None)
    me = summary.get("self") or {}
    wrist_yaw = await _tilt_wrist_yaw(ego)
    grip_yaw = transport_wrap(math.radians(float(me.get("yawDeg") or 0.0)) + wrist_yaw)
    long_yaw = _tilt_long_axis(held_row) if held_row is not None else None
    regrasp_done = False
    if axis != "current" and long_yaw is not None and not _tilt_aligned(grip_yaw, long_yaw, axis):
        if not allow_regrasp:
            return make_result(
                "blocked",
                f"Container {held} is not grasped along the orientation needed for {axis} tilting, and allow_regrasp is false.",
                remaining=[dict(data)], held_after=held,
            )
        ego.log(f"tilt {held}: current grasp not aligned for {axis}; setting down on {support['id']} to regrasp")
        orig_held_yaw = (
            math.radians(float(held_row["yawDeg"]))
            if held_row is not None and _finite_number(held_row.get("yawDeg")) else None
        )
        place_kw = {"support": {"id": support["id"]}, "settle": "reach"}
        if orig_held_yaw is not None:
            place_kw["yaw_rad"] = round(transport_wrap(orig_held_yaw), 4)
        placed = await ego.call("place_held", **place_kw)
        if not placed.get("ok") and "yaw_rad" in place_kw:
            placed = await ego.call("place_held", support={"id": support["id"]}, settle="reach")
        if not placed.get("ok"):
            summary = await ego.summary()
            return make_result(
                "blocked", f"Could not set down {held} to regrasp for {axis} tilting: {placed.get('message') or ''}",
                remaining=[dict(data)], held_after=transport_held(summary),
            )
        await transport_sleep(ego, 0.5)
        await transport_observe(ego)
        summary = await ego.summary()
        refreshed = resolve_selector(summary, {"id": held})["selected"]
        if refreshed is None and container_sel is not None:
            refreshed = resolve_selector(summary, container_sel)["selected"]
        if refreshed is None or not refreshed.get("position"):
            return make_result(
                "unknown", f"Container {held} was not located after setting down for regrasp.",
                remaining=[dict(data)], held_after=transport_held(summary),
            )
        me = summary.get("self") or {}
        new_long = _tilt_long_axis(refreshed)
        re_pick_kw = {"object": {"id": refreshed["id"]}, "keep_contents": True}
        if new_long is not None and _finite_number(me.get("x")) and _finite_number(me.get("y")):
            bearing = _tilt_approach_bearing(new_long, axis, (float(me["x"]), float(me["y"])), refreshed["position"][:2])
            await transport_view_approach(ego, summary, refreshed, 0.85, side=bearing, absolute=True)
            re_pick_kw["approach_yaw_rad"] = round(transport_wrap(bearing + math.pi), 4)
            re_pick_kw["approach_tol_deg"] = 25.0
        picked = await ego.call("pick_object", **re_pick_kw)
        if not picked.get("ok") and "approach_yaw_rad" in re_pick_kw:
            re_pick_kw["approach_yaw_rad"] = round(transport_wrap(re_pick_kw["approach_yaw_rad"] + math.pi), 4)
            picked = await ego.call("pick_object", **re_pick_kw)
        if not picked.get("ok") and "approach_yaw_rad" in re_pick_kw:
            picked = await ego.call("pick_object", object={"id": refreshed["id"]}, keep_contents=True)
        summary = await ego.summary()
        held = transport_held(summary)
        if not picked.get("ok") or held in (None, "unknown") or not held:
            return make_result(
                "blocked", f"Could not regrasp container after repositioning: {picked.get('message') or ''}",
                remaining=[dict(data)], held_after=held,
            )
        regrasp_done = True

    refreshed_sup = resolve_selector(summary, {"id": support["id"]})["selected"] or resolve_selector(summary, support_sel)["selected"]
    if refreshed_sup is not None:
        support = refreshed_sup
    sid = support["id"]

    summary = await ego.summary()
    me_pre_loop = summary.get("self") or {}
    wy_pre_loop = await _tilt_wrist_yaw(ego)
    tool_yaw_held = transport_wrap(math.radians(float(me_pre_loop.get("yawDeg") or 0.0)) + wy_pre_loop)

    last_issues = []
    for attempt in range(attempts):
        extra = {}
        if offset is not None:
            extra["offset"] = list(offset)
        # When down_dir is requested, omit roll on the first probe so the host searches both roll signs
        # and returns a feasible dock heading and body-specific default roll magnitude.
        if roll_rad is not None and down_dir is None:
            extra["roll"] = round(float(roll_rad), 4)

        summary = await ego.summary()
        held_cur = transport_held(summary) or held
        held_cur_row = next((row for row in summary.get("objects") or () if row.get("id") == held_cur), None)
        tilt_marked = False
        tilt_orig_affs = list((held_cur_row or {}).get("affordances") or ())
        sup_marked = False
        sup_orig_affs = list((support or {}).get("affordances") or ())
        eff_sid = sid

        try:
            receipt = await ego.predict("pour", on=eff_sid, **extra)
            pour_issues = " ".join(str(item) for item in (receipt.get("issues") or ()))
            if not receipt.get("feasible", True) and "pourable" in pour_issues and held_cur_row is not None:
                h_affs = set(tilt_orig_affs)
                h_sz = held_cur_row.get("sizeM") or held_cur_row.get("extentM") or ()
                if ("pourable" not in h_affs and "pullable" not in h_affs and "support-surface" not in h_affs
                        and len(h_sz) >= 3 and max(float(h_sz[0]), float(h_sz[1])) < 0.70 and float(h_sz[2]) < 0.45):
                    await ego.annotate(held_cur, affordances=sorted(h_affs | {"pourable"}))
                    tilt_marked = True
                    receipt = await ego.predict("pour", on=eff_sid, **extra)
                    pour_issues = " ".join(str(item) for item in (receipt.get("issues") or ()))
            if not receipt.get("feasible", True) and (
                "unknown support surface" in pour_issues or "too small to pour" in pour_issues
            ):
                parent_id = support.get("on")
                if parent_id and any(r.get("id") == parent_id for r in summary.get("objects") or ()):
                    eff_sid = parent_id
                    extra.pop("offset", None)
                    receipt = await ego.predict("pour", on=eff_sid, **extra)
                    pour_issues = " ".join(str(item) for item in (receipt.get("issues") or ()))
                elif "unknown support surface" in pour_issues:
                    ssz = support.get("sizeM") or support.get("extentM") or ()
                    saff = set(sup_orig_affs)
                    if (len(ssz) >= 3 and float(ssz[2]) <= 0.075 and min(float(ssz[0]), float(ssz[1])) >= 0.20
                            and "pullable" not in saff and "pourable" not in saff):
                        await ego.annotate(eff_sid, affordances=sorted((saff - {"receptacle", "container"}) | {"support-surface"}))
                        sup_marked = True
                        receipt = await ego.predict("pour", on=eff_sid, **extra)
                        pour_issues = " ".join(str(item) for item in (receipt.get("issues") or ()))
            if down_dir is not None and receipt.get("feasible", True):
                plan = receipt.get("plan") or {}
                # Held object rotates rigidly with the base, so down_dir sign uses pre-dock held gripper heading.
                sign = _tilt_pick_sign(tool_yaw_held, down_dir)
                plan_roll = float(plan["roll"]) if _finite_number(plan.get("roll")) else None
                mag = abs(float(roll_rad)) if roll_rad is not None else (abs(plan_roll) if plan_roll is not None else 1.9)
                want_roll = round(sign * mag, 4)
                need_repredict = (plan_roll is None) or ((plan_roll >= 0) != (want_roll >= 0)) or (
                    roll_rad is not None and abs(abs(plan_roll) - abs(want_roll)) > 1e-3
                )
                if need_repredict:
                    extra["roll"] = want_roll
                    receipt = await ego.predict("pour", on=eff_sid, **extra)
                    pour_issues = " ".join(str(item) for item in (receipt.get("issues") or ()))
            if (not receipt.get("feasible", True) and "tilts the container at least" in pour_issues
                    and extra.get("roll") is not None and abs(float(extra["roll"])) < 1.85):
                base_roll = float(extra["roll"])
                r_sign = -1.0 if base_roll < 0 else 1.0
                extra["roll"] = round(r_sign * 1.85, 4)
                receipt = await ego.predict("pour", on=eff_sid, **extra)
        except Exception:
            if tilt_marked:
                try:
                    await ego.annotate(held_cur, affordances=tilt_orig_affs)
                except Exception:  # noqa: BLE001
                    pass
            if sup_marked:
                try:
                    await ego.annotate(eff_sid, affordances=sup_orig_affs)
                except Exception:  # noqa: BLE001
                    pass
            raise
        if not receipt.get("withinRiskLimit"):
            if tilt_marked:
                try:
                    await ego.annotate(held_cur, affordances=tilt_orig_affs)
                except Exception:  # noqa: BLE001
                    pass
                tilt_marked = False
            if sup_marked:
                try:
                    await ego.annotate(eff_sid, affordances=sup_orig_affs)
                except Exception:  # noqa: BLE001
                    pass
                sup_marked = False
            last_issues = list(receipt.get("issues") or [])[:3]
            ego.log(f"tilt {held} on {eff_sid} attempt {attempt + 1}: refused {last_issues}")
            if attempt + 1 < attempts:
                summary = await ego.summary()
                await transport_view_approach(ego, summary, support, 1.0)
            continue
        try:
            job = await transport_finish(ego, receipt, 600.0, 6, 300.0)
        except SkillError as exc:
            if tilt_marked:
                try:
                    await ego.annotate(held_cur, affordances=tilt_orig_affs)
                except Exception:  # noqa: BLE001
                    pass
            if sup_marked:
                try:
                    await ego.annotate(eff_sid, affordances=sup_orig_affs)
                except Exception:  # noqa: BLE001
                    pass
            last_issues = [str(exc)[:140]]
            ego.log(f"tilt {held} on {eff_sid} execute refused: {last_issues[0]}")
            continue
        if job.get("state") == "succeeded":
            await transport_sleep(ego, 0.6)
            await transport_observe(ego)
            summary = await ego.summary()
            held_now = transport_held(summary)
            held_after_row = next((r for r in summary.get("objects") or () if r.get("id") == held_now), None)
            held_yaw_deg = (
                round(float(held_after_row["yawDeg"]), 1)
                if held_after_row is not None and _finite_number(held_after_row.get("yawDeg")) else None
            )
            plan = receipt.get("plan") or {}
            facts = [make_fact(
                f"Tilted container {held} over {eff_sid} (roll={plan.get('roll', extra.get('roll'))}, regrasp={regrasp_done}, held_yaw_deg={held_yaw_deg}).",
                "commanded", {"method": "ego.run", "id": held, "support_id": eff_sid, "t": summary.get("t")},
            )]
            res_out = make_result(
                "complete", f"Completed container tilt over {eff_sid}.",
                facts=facts, held_after=held_now,
            )
            if held_yaw_deg is not None:
                res_out["held_yaw_deg"] = held_yaw_deg
            return res_out
        if tilt_marked:
            try:
                await ego.annotate(held_cur, affordances=tilt_orig_affs)
            except Exception:  # noqa: BLE001
                pass
        if sup_marked:
            try:
                await ego.annotate(eff_sid, affordances=sup_orig_affs)
            except Exception:  # noqa: BLE001
                pass
        last_issues = [str(job.get("message") or job.get("state"))[:140]]
        ego.log(f"tilt {held} on {eff_sid} attempt {attempt + 1}: {job.get('state')}: {last_issues[0]}")

    summary = await ego.summary()
    detail = f"Could not tilt {held} over {sid}."
    if last_issues:
        detail += f" Last issues: {last_issues}"
    return make_result("blocked", detail, remaining=[dict(data)], held_after=transport_held(summary))
