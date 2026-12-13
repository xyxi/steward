"""Single-container open/close skill with approach-and-observe recovery."""


def _opening_approach_pose(obj, margin=0.65):
    """Stand in front of a pullable container facing its front axis."""
    pos = obj.get("position")
    if not pos or len(pos) < 2:
        return None
    front_deg = obj.get("frontDeg")
    if not _finite_number(front_deg):
        front_deg = obj.get("yawDeg")
    if not _finite_number(front_deg):
        return None
    half = float(obj.get("frontHalfM")) if _finite_number(obj.get("frontHalfM")) else 0.25
    opening = float(obj.get("openingM")) if _finite_number(obj.get("openingM")) else 0.0
    ang = math.radians(float(front_deg))
    dist = max(0.75, half + max(0.0, opening) + float(margin))
    x = float(pos[0]) + dist * math.cos(ang)
    y = float(pos[1]) + dist * math.sin(ang)
    yaw = math.atan2(float(pos[1]) - y, float(pos[0]) - x)
    return x, y, yaw


def _opening_reidentify(summary, tid, anchor_xy, category):
    """Re-find the same container by id, or by nearest matching track within 0.25 m of its anchor."""
    direct = resolve_selector(summary, {"id": tid})["selected"]
    if direct is not None:
        return direct
    if anchor_xy is None:
        return None
    best = None
    best_dist = 0.25
    for row in summary.get("objects") or ():
        pos = row.get("position")
        if not pos or len(pos) < 2:
            continue
        if category and row.get("category") != category:
            continue
        if not _finite_number(row.get("openingM")):
            continue
        dist = math.hypot(float(pos[0]) - anchor_xy[0], float(pos[1]) - anchor_xy[1])
        if dist < best_dist:
            best = row
            best_dist = dist
    return best


async def transport_set_opening_run(ego, params):
    """Open or close one pullable container, approaching to reduce handle uncertainty if needed."""
    data = parameter_fields(
        params if isinstance(params, dict) else {},
        "params",
        required=("target", "operation"),
        optional=("distance_m", "attempts"),
    )
    selector = transport_selector(data["target"], "params.target")
    operation = _parameter_choice(data["operation"], "params.operation", ("open", "close"))
    distance_m = (None if data.get("distance_m") is None
                  else _parameter_number(data["distance_m"], "params.distance_m", minimum=0.05))
    attempts = 3 if data.get("attempts") is None else transport_attempts(data["attempts"], "params.attempts", 1)

    summary, matches, _sup, _flags = await resolve_observed(ego, selector)
    held = transport_held(summary)
    if held:
        return make_result(
            "blocked",
            f"The hand is holding {held}; release it before operating the opening.",
            remaining=[dict(data)],
            held_after=held,
        )
    obj = matches["selected"]
    if obj is None:
        if matches["candidates"]:
            return make_result(
                "ambiguous",
                "Select one container by id or a decisive ordering.",
                candidates=matches["candidates"],
                remaining=[dict(data)],
                held_after=held,
            )
        return make_result("unknown", "No container matches the selector.", remaining=[dict(data)], held_after=held)

    tid = obj["id"]
    anchor_pos = obj.get("position")
    anchor_xy = (float(anchor_pos[0]), float(anchor_pos[1])) if anchor_pos and len(anchor_pos) >= 2 else None
    category = obj.get("category")
    if operation == "close" and distance_m is not None:
        raise SkillError("params.distance_m: only supported when operation is 'open'")
    if distance_m is None:
        desired_open = 0.14
    elif distance_m < 0.10:
        desired_open = max(0.03, float(distance_m) * 0.85)
    else:
        desired_open = max(0.08, float(distance_m) - 0.04)

    def is_done(row):
        val = row.get("openingM") if row else None
        if not _finite_number(val):
            return False, None
        val = float(val)
        if operation == "open":
            return val >= desired_open, val
        return val <= 0.038, val

    def already_closed_issues(receipt):
        text = " ".join(str(item).lower() for item in (receipt.get("issues") or ()))
        return "already closed" in text or ("closed" in text and "not open" in text)

    done_now, initial_opening = is_done(obj)
    opening_val = initial_opening
    if done_now and (operation == "open" or (opening_val is not None and opening_val <= 0.015)):
        if operation == "open":
            await transport_observe(ego)
            summary = await ego.summary()
        facts = [make_fact(
            f"Container {tid} already satisfies {operation} (openingM={opening_val:.3f}).",
            "observed", {"method": "ego.summary", "id": tid, "t": summary.get("t")},
        )]
        return make_result("complete", f"Container {tid} is already in the requested state.", facts=facts, held_after=held)

    last_issues = []
    for attempt in range(attempts):
        kw = {"target": tid}
        if operation == "open" and distance_m is not None:
            kw["distance"] = float(distance_m)
        receipt = await ego.predict(operation, **kw)
        if operation == "close" and not receipt.get("withinRiskLimit") and already_closed_issues(receipt):
            await transport_observe(ego)
            summary = await ego.summary()
            refreshed_c = _opening_reidentify(summary, tid, anchor_xy, category)
            if refreshed_c is not None:
                obj = refreshed_c
                tid = obj["id"]
            ok_c, opening_val = is_done(obj)
            if ok_c:
                facts = [make_fact(
                    f"Container {tid} verified closed (openingM={opening_val:.3f}) after host predictor check.",
                    "observed", {"method": "ego.summary", "id": tid, "t": summary.get("t")},
                )]
                return make_result("complete", f"Container {tid} is closed.", facts=facts, held_after=transport_held(summary))
        if not receipt.get("withinRiskLimit"):
            last_issues = list(receipt.get("issues") or [])[:3]
            ego.log(f"set_opening {operation} {tid} attempt {attempt + 1}: high risk {last_issues}; approaching")
            pose = _opening_approach_pose(obj)
            if pose is not None:
                px, py, pyaw = pose
                for scale in (1.0, 1.2):
                    vx = float(obj["position"][0]) + scale * (px - float(obj["position"][0]))
                    vy = float(obj["position"][1]) + scale * (py - float(obj["position"][1]))
                    nav = await ego.predict("navigate", x=vx, y=vy, yaw=pyaw)
                    if nav.get("withinRiskLimit"):
                        try:
                            nav_job = await transport_finish(ego, nav, 600.0, 6, 300.0)
                        except SkillError as exc:
                            ego.log(f"set_opening approach refused: {str(exc)[:120]}")
                            continue
                        if nav_job.get("state") == "succeeded":
                            break
            await transport_sleep(ego, 0.8)
            await transport_observe(ego)
            summary = await ego.summary()
            refreshed = _opening_reidentify(summary, tid, anchor_xy, category)
            if refreshed is None:
                return make_result(
                    "unknown",
                    f"Container {tid} could not be re-identified after approaching.",
                    remaining=[dict(data)],
                    held_after=transport_held(summary),
                )
            obj = refreshed
            tid = obj["id"]
            _, opening_val = is_done(obj)
            kw["target"] = tid
            receipt = await ego.predict(operation, **kw)
            if operation == "close" and not receipt.get("withinRiskLimit") and already_closed_issues(receipt):
                await transport_observe(ego)
                summary = await ego.summary()
                refreshed_c = _opening_reidentify(summary, tid, anchor_xy, category)
                if refreshed_c is not None:
                    obj = refreshed_c
                    tid = obj["id"]
                ok_c, opening_val = is_done(obj)
                if ok_c:
                    facts = [make_fact(
                        f"Container {tid} verified closed (openingM={opening_val:.3f}) after approach.",
                        "observed", {"method": "ego.summary", "id": tid, "t": summary.get("t")},
                    )]
                    return make_result("complete", f"Container {tid} is closed.", facts=facts, held_after=transport_held(summary))
            if not receipt.get("withinRiskLimit"):
                last_issues = list(receipt.get("issues") or [])[:3]
                ego.log(f"set_opening {operation} {tid} still refused after approach: {last_issues}")
                continue
        try:
            job = await transport_finish(ego, receipt, 600.0, 6, 300.0)
        except SkillError as exc:
            last_issues = [str(exc)[:140]]
            ego.log(f"set_opening execute refused: {last_issues[0]}")
            continue
        if job.get("state") != "succeeded":
            last_issues = [str(job.get("message") or job.get("state"))[:140]]
            ego.log(f"set_opening {operation} {tid} attempt {attempt + 1}: {job.get('state')}: {last_issues[0]}")
        else:
            last_issues = []
        await transport_sleep(ego, 0.6)
        await transport_observe(ego)
        summary = await ego.summary()
        held = transport_held(summary)
        refreshed = _opening_reidentify(summary, tid, anchor_xy, category)
        if refreshed is not None:
            obj = refreshed
            tid = obj["id"]
        done_now, opening_val = is_done(obj)
        if done_now:
            if operation == "close" and attempt + 1 < attempts and opening_val is not None and opening_val > 0.020:
                probe = await ego.predict("close", target=tid)
                if probe.get("withinRiskLimit"):
                    ego.log(f"set_opening close {tid}: openingM={opening_val:.3f} still closeable; finishing push")
                    continue
            facts = [make_fact(
                f"Container {tid} completed {operation} (openingM={opening_val:.3f}).",
                "observed", {"method": "ego.summary", "id": tid, "t": summary.get("t")},
            )]
            return make_result("complete", f"Container {tid} reached {operation} state.", facts=facts, held_after=held)

    done_final, opening_val = is_done(obj)
    if done_final:
        facts = [make_fact(
            f"Container {tid} satisfied {operation} (openingM={opening_val:.3f}).",
            "observed", {"method": "ego.summary", "id": tid, "t": summary.get("t")},
        )]
        return make_result("complete", f"Container {tid} reached {operation} state.", facts=facts, held_after=held)

    if opening_val is None:
        return make_result(
            "unknown",
            f"Container {tid} reports no openingM measurement to verify {operation}.",
            remaining=[dict(data)],
            held_after=held,
        )
    facts = [make_fact(
        f"Container {tid} measured openingM={opening_val:.3f} after {attempts} attempts.",
        "observed", {"method": "ego.summary", "id": tid, "t": summary.get("t")},
    )]
    progressed = False
    if initial_opening is not None:
        if operation == "open" and opening_val > initial_opening + 0.02:
            progressed = True
        elif operation == "close" and opening_val < initial_opening - 0.02:
            progressed = True
    detail = f"Container {tid} did not reach {operation} state (openingM={opening_val:.3f})."
    if last_issues:
        detail += f" Last issues: {last_issues}"
    status = "partial" if progressed else "blocked"
    return make_result(status, detail, facts=facts, remaining=[dict(data)], held_after=held)
