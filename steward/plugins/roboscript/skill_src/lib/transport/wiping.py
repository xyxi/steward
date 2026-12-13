"""General axis-aligned surface wiping skill over Steward's native wipe primitive."""


def _wipe_clamp_segment(a, b, limit, min_len):
    """Shift a short 1D segment [a, b] inside [-limit, +limit] while preserving min_len when feasible."""
    if limit is None:
        return a, b
    if 2.0 * limit < min_len:
        return None
    lo, hi = (a, b) if a <= b else (b, a)
    if lo < -limit:
        shift = -limit - lo
        lo, hi = lo + shift, hi + shift
    if hi > limit:
        shift = hi - limit
        lo, hi = lo - shift, hi - shift
    lo = max(-limit, lo)
    hi = min(limit, hi)
    if hi - lo < 0.06:
        return None
    return (lo, hi) if a <= b else (hi, lo)


def _wipe_obstacles_on_support(summary, support, held_id, impl_radius):
    """Collect local-frame exclusion boxes [lx0, lx1, ly0, ly1] for tracks resting on support."""
    sid = support.get("id")
    spos = support.get("position") or ()
    ssize = support.get("sizeM") or support.get("extentM") or ()
    if len(spos) < 3 or len(ssize) < 3:
        return []
    syaw = math.radians(float(support.get("yawDeg") or 0.0))
    c, s = math.cos(syaw), math.sin(syaw)
    shx, shy = float(ssize[0]) / 2.0, float(ssize[1]) / 2.0
    stop = float(spos[2]) + float(ssize[2]) / 2.0
    boxes = []
    for row in summary.get("objects") or ():
        rid = row.get("id")
        if not rid or rid == sid or rid == held_id or row.get("existence", 1.0) < 0.5:
            continue
        pos = row.get("position") or ()
        if len(pos) < 3 or not all(_finite_number(v) for v in pos[:3]):
            continue
        dx, dy = float(pos[0]) - float(spos[0]), float(pos[1]) - float(spos[1])
        lx = c * dx + s * dy
        ly = -s * dx + c * dy
        rsize = row.get("sizeM") or row.get("extentM") or [0.06, 0.06, 0.04]
        rx_raw = float(rsize[0]) / 2.0 if len(rsize) >= 1 and _finite_number(rsize[0]) else 0.03
        ry_raw = float(rsize[1]) / 2.0 if len(rsize) >= 2 and _finite_number(rsize[1]) else 0.03
        rz_raw = float(rsize[2]) / 2.0 if len(rsize) >= 3 and _finite_number(rsize[2]) else 0.02
        obs_r = math.hypot(rx_raw, ry_raw)
        on_flag = row.get("on") == sid
        overlaps = abs(lx) <= shx + obs_r + 0.02 and abs(ly) <= shy + obs_r + 0.02
        bottom = float(pos[2]) - rz_raw
        resting_on_top = overlaps and (bottom >= stop - 0.05) and (float(pos[2]) <= stop + 0.45)
        if not (on_flag or resting_on_top):
            continue
        pad = obs_r + impl_radius + 0.025
        boxes.append((lx - pad, lx + pad, ly - pad, ly + pad))
    return boxes


def _wipe_clip_axis_segment(a, b, fixed, along_x, obstacles, min_len=0.065, max_len=0.25):
    """Split a 1D axis-aligned stroke around obstacle boxes into valid [min_len, max_len] pieces."""
    reverse = b < a
    lo, hi = (a, b) if a <= b else (b, a)
    intervals = [(lo, hi)]
    for x0, x1, y0, y1 in obstacles:
        if along_x:
            if not (y0 <= fixed <= y1):
                continue
            cut_lo, cut_hi = x0, x1
        else:
            if not (x0 <= fixed <= x1):
                continue
            cut_lo, cut_hi = y0, y1
        next_intervals = []
        for s0, s1 in intervals:
            if cut_hi <= s0 or cut_lo >= s1:
                next_intervals.append((s0, s1))
            else:
                if s0 < cut_lo:
                    next_intervals.append((s0, cut_lo))
                if cut_hi < s1:
                    next_intervals.append((cut_hi, s1))
        intervals = next_intervals
        if not intervals:
            break
    if reverse:
        intervals = [(s1, s0) for s0, s1 in reversed(intervals)]
    out = []
    for s0, s1 in intervals:
        length = abs(s1 - s0)
        if length < min_len:
            continue
        pieces = 1 if length <= max_len else max(2, int(math.ceil(length / max_len)))
        for i in range(pieces):
            p0 = s0 + (s1 - s0) * (i / pieces)
            p1 = s0 + (s1 - s0) * ((i + 1) / pieces)
            if along_x:
                out.append(([round(p0, 4), round(fixed, 4)], [round(p1, 4), round(fixed, 4)]))
            else:
                out.append(([round(fixed, 4), round(p0, 4)], [round(fixed, 4), round(p1, 4)]))
    return out


def _wipe_expand_stroke(start, end, min_len=0.065, max_len=0.25, bounds_xy=None, obstacles=()):
    """Decompose a requested [x0, y0] -> [x1, y1] segment into valid obstacle-free axis-aligned strokes."""
    x0, y0 = float(start[0]), float(start[1])
    x1, y1 = float(end[0]), float(end[1])
    lim_x = bounds_xy[0] if bounds_xy else None
    lim_y = bounds_xy[1] if bounds_xy else None
    if lim_x is not None:
        x0, x1 = max(-lim_x, min(lim_x, x0)), max(-lim_x, min(lim_x, x1))
    if lim_y is not None:
        y0, y1 = max(-lim_y, min(lim_y, y0)), max(-lim_y, min(lim_y, y1))
    dx, dy = x1 - x0, y1 - y0
    if abs(dx) >= abs(dy):
        legs = []
        if abs(dx) > 1e-4:
            legs.append(((x0, y0), (x1, y0)))
        if abs(dy) > 1e-4:
            legs.append(((x1, y0), (x1, y1)))
        if not legs:
            legs.append(((x0 - min_len / 2, y0), (x0 + min_len / 2, y0)))
    else:
        legs = []
        if abs(dy) > 1e-4:
            legs.append(((x0, y0), (x0, y1)))
        if abs(dx) > 1e-4:
            legs.append(((x0, y1), (x1, y1)))
    out = []
    for (ax, ay), (bx, by) in legs:
        length = math.hypot(bx - ax, by - ay)
        along_x = abs(bx - ax) >= abs(by - ay)
        if along_x:
            if length < min_len:
                mid = (ax + bx) / 2.0
                clamped = _wipe_clamp_segment(mid - min_len / 2, mid + min_len / 2, lim_x, min_len)
            else:
                clamped = _wipe_clamp_segment(ax, bx, lim_x, min_len)
            if clamped is not None:
                out.extend(_wipe_clip_axis_segment(clamped[0], clamped[1], ay, True, obstacles, min_len, max_len))
        else:
            if length < min_len:
                mid = (ay + by) / 2.0
                clamped = _wipe_clamp_segment(mid - min_len / 2, mid + min_len / 2, lim_y, min_len)
            else:
                clamped = _wipe_clamp_segment(ay, by, lim_y, min_len)
            if clamped is not None:
                out.extend(_wipe_clip_axis_segment(clamped[0], clamped[1], ax, False, obstacles, min_len, max_len))
    return out


def _wipe_tile_region(region, bounds_xy=None, obstacles=()):
    """Generate axis-aligned strokes covering a caller-supplied rectangle or the full interior ('all')."""
    if isinstance(region, str):
        if region.strip().lower() != "all":
            raise SkillError("params.region: expected 'all' or {min_xy, max_xy, ...}")
        if not bounds_xy:
            raise SkillError("params.region: 'all' requires a support with known size")
        lo_x, hi_x = -bounds_xy[0], bounds_xy[0]
        lo_y, hi_y = -bounds_xy[1], bounds_xy[1]
        axis = "x" if (hi_x - lo_x) >= (hi_y - lo_y) else "y"
        spacing = 0.075
    else:
        spec = parameter_fields(
            region, "params.region", required=("min_xy", "max_xy"), optional=("axis", "spacing_m"),
        )
        x0, y0 = _parameter_xy(spec["min_xy"], "params.region.min_xy")
        x1, y1 = _parameter_xy(spec["max_xy"], "params.region.max_xy")
        lo_x, hi_x = min(x0, x1), max(x0, x1)
        lo_y, hi_y = min(y0, y1), max(y0, y1)
        axis = "x" if spec.get("axis") is None else _parameter_choice(spec["axis"], "params.region.axis", ("x", "y"))
        spacing = 0.08 if spec.get("spacing_m") is None else _parameter_number(
            spec["spacing_m"], "params.region.spacing_m", minimum=0.03,
        )
    strokes = []
    if axis == "x":
        span = max(0.0, hi_y - lo_y)
        lines = max(1, int(math.ceil(span / spacing)) + 1)
        for i in range(lines):
            y = lo_y if lines == 1 else lo_y + span * i / (lines - 1)
            a, b = ([lo_x, y], [hi_x, y]) if i % 2 == 0 else ([hi_x, y], [lo_x, y])
            strokes.extend(_wipe_expand_stroke(a, b, bounds_xy=bounds_xy, obstacles=obstacles))
    else:
        span = max(0.0, hi_x - lo_x)
        lines = max(1, int(math.ceil(span / spacing)) + 1)
        for i in range(lines):
            x = lo_x if lines == 1 else lo_x + span * i / (lines - 1)
            a, b = ([x, lo_y], [x, hi_y]) if i % 2 == 0 else ([x, hi_y], [x, lo_y])
            strokes.extend(_wipe_expand_stroke(a, b, bounds_xy=bounds_xy, obstacles=obstacles))
    return strokes


async def transport_wipe_surface_run(ego, params):
    """Execute caller-supplied surface wiping strokes using a held or selected implement."""
    raw_params = dict(params) if isinstance(params, dict) else {}
    if "remaining" in raw_params and raw_params["remaining"] is not None:
        rem = raw_params["remaining"]
        if isinstance(rem, list) and rem and isinstance(rem[0], dict):
            base = dict(rem[0])
        elif isinstance(rem, dict):
            base = dict(rem)
        else:
            raise SkillError("params.remaining: expected a list containing the remaining wipe_surface dict")
        # Preserve saved support and unfinished strokes; only merge non-None tuning overrides.
        for key in ("attempts", "avoid_obstacles", "implement"):
            if raw_params.get(key) is not None:
                base[key] = raw_params[key]
        raw_params = base
    data = parameter_fields(
        raw_params,
        "params",
        required=("support",),
        optional=("strokes", "region", "implement", "attempts", "avoid_obstacles", "remaining"),
    )
    if ("strokes" in data and data["strokes"] is not None) == ("region" in data and data["region"] is not None):
        raise SkillError("params: pass either strokes or region")
    support_sel = transport_selector(data["support"], "params.support")
    implement_sel = transport_selector(data["implement"], "params.implement") if data.get("implement") is not None else None
    attempts = 2 if data.get("attempts") is None else transport_attempts(data["attempts"], "params.attempts", 1)
    avoid_obstacles = True if data.get("avoid_obstacles") is None else data["avoid_obstacles"]
    if type(avoid_obstacles) is not bool:
        raise SkillError("params.avoid_obstacles: expected a boolean")

    if data.get("strokes") is not None:
        raw_strokes = data["strokes"]
        if not isinstance(raw_strokes, list) or not raw_strokes:
            raise SkillError("params.strokes: expected a non-empty list")
        validated_strokes = []
        for i, item in enumerate(raw_strokes):
            st = parameter_fields(item, f"params.strokes[{i}]", required=("start", "end"))
            validated_strokes.append((
                _parameter_xy(st["start"], f"params.strokes[{i}].start"),
                _parameter_xy(st["end"], f"params.strokes[{i}].end"),
            ))
    else:
        validated_strokes = None
        if isinstance(data["region"], str):
            if data["region"].strip().lower() != "all":
                raise SkillError("params.region: expected 'all' or {min_xy, max_xy, ...}")
        else:
            # Validate rectangle schema before grasping an implement.
            _wipe_tile_region(data["region"], bounds_xy=None, obstacles=())

    # Resolve support before grasping an implement so ambiguous/missing supports do not cause motion.
    summary, matches, _sup, _flags = await resolve_observed(ego, support_sel)
    held = transport_held(summary)
    support = matches["selected"]
    if support is None:
        if matches["candidates"]:
            return make_result(
                "ambiguous",
                "Select one support by id or a decisive ordering.",
                candidates=matches["candidates"],
                remaining=[dict(data)],
                held_after=held,
            )
        return make_result("unknown", "No support matches the selector.", remaining=[dict(data)], held_after=held)

    if isinstance(data.get("region"), str) and data["region"].strip().lower() == "all":
        pre_size = support.get("sizeM") or support.get("extentM")
        if not pre_size or len(pre_size) < 2 or not (_finite_number(pre_size[0]) and _finite_number(pre_size[1])):
            return make_result(
                "unknown", "Support has no known sizeM/extentM for region='all'.",
                remaining=[dict(data)], held_after=held,
            )
        if float(pre_size[0]) < 0.20 or float(pre_size[1]) < 0.20:
            return make_result(
                "blocked", "Support surface is too small for region='all' wiping strokes.",
                remaining=[dict(data)], held_after=held,
            )

    if held and implement_sel is not None:
        held_row = next((row for row in summary.get("objects") or () if row.get("id") == held), None)
        if held == "unknown" or held_row is None or not resolve_selector(
            {"objects": [held_row], "self": summary.get("self") or {}}, implement_sel
        )["selected"]:
            return make_result(
                "blocked",
                f"The hand is already holding {held}, which does not match the requested implement.",
                remaining=[dict(data)],
                held_after=held,
            )
    if (held in (None, "unknown") or not held) and implement_sel is not None:
        picked = await ego.call("pick_object", object=implement_sel)
        summary = await ego.summary()
        held = transport_held(summary)
        if not picked.get("ok") or held in (None, "unknown") or not held:
            return make_result(
                picked.get("status") or "blocked",
                f"Could not grasp the requested implement before wiping: {picked.get('message') or ''}",
                candidates=picked.get("candidates") or (),
                remaining=[dict(data)],
                held_after=held,
            )
        refreshed = resolve_selector(summary, {"id": support["id"]})["selected"] or resolve_selector(summary, support_sel)["selected"]
        if refreshed is not None:
            support = refreshed
    if held in (None, "unknown") or not held:
        return make_result(
            "blocked",
            "The hand is empty; hold a wiping implement or pass `implement`.",
            remaining=[dict(data)],
            held_after=held,
        )

    held_row = next((row for row in summary.get("objects") or () if row.get("id") == held), None)
    impl_size = (held_row or {}).get("sizeM") or (held_row or {}).get("extentM") or ()
    if len(impl_size) >= 2 and _finite_number(impl_size[0]) and _finite_number(impl_size[1]):
        impl_radius = math.hypot(float(impl_size[0]) / 2.0, float(impl_size[1]) / 2.0)
        edge_margin = max(0.06, impl_radius + 0.015)
    else:
        impl_radius = 0.08
        edge_margin = 0.095

    size = support.get("sizeM") or support.get("extentM")
    bounds_xy = None
    if size and len(size) >= 2 and _finite_number(size[0]) and _finite_number(size[1]):
        bx = max(0.0, float(size[0]) / 2.0 - edge_margin)
        by = max(0.0, float(size[1]) / 2.0 - edge_margin)
        if bx > 0.0 and by > 0.0:
            bounds_xy = (bx, by)

    obstacles = _wipe_obstacles_on_support(summary, support, held, impl_radius) if avoid_obstacles else []
    if validated_strokes is not None:
        planned = []
        for start, end in validated_strokes:
            planned.extend(_wipe_expand_stroke(start, end, bounds_xy=bounds_xy, obstacles=obstacles))
    else:
        if isinstance(data["region"], str) and bounds_xy is None:
            return make_result(
                "blocked", "Support surface is too small for the held implement's edge margin.",
                remaining=[dict(data)], held_after=held,
            )
        planned = _wipe_tile_region(data["region"], bounds_xy=bounds_xy, obstacles=obstacles)
    if not planned:
        return make_result(
            "blocked",
            "No valid obstacle-free axis-aligned stroke fits within the support bounds.",
            remaining=[dict(data)],
            held_after=held,
        )

    sid = support["id"]
    completed = []
    remaining_strokes = []
    last_issues = []
    for start, end in planned:
        done = False
        for attempt in range(attempts):
            receipt = await ego.predict("wipe", on=sid, offset=start, endOffset=end)
            if not receipt.get("withinRiskLimit"):
                last_issues = list(receipt.get("issues") or [])[:3]
                ego.log(f"wipe {start}->{end} attempt {attempt + 1}: refused {last_issues}")
                break
            try:
                job = await transport_finish(ego, receipt, 600.0, 6, 300.0)
            except SkillError as exc:
                last_issues = [str(exc)[:140]]
                ego.log(f"wipe {start}->{end} execute refused: {last_issues[0]}")
                continue
            if job.get("state") == "succeeded":
                done = True
                completed.append({"start": start, "end": end})
                break
            last_issues = [str(job.get("message") or job.get("state"))[:140]]
            ego.log(f"wipe {start}->{end} attempt {attempt + 1}: {job.get('state')}: {last_issues[0]}")
        if not done:
            remaining_strokes.append({"start": start, "end": end})

    await transport_sleep(ego, 0.4)
    summary = await ego.summary()
    held = transport_held(summary)
    facts = [make_fact(
        f"Executed {len(completed)} of {len(planned)} strokes on support {sid} (avoided {len(obstacles)} obstacle(s)).",
        "commanded", {"method": "ego.run", "id": sid, "t": summary.get("t")},
    )]
    if not remaining_strokes:
        return make_result("complete", f"Completed all {len(completed)} surface strokes on {sid}.",
                           facts=facts, held_after=held)
    next_params = {
        "support": data["support"], "strokes": remaining_strokes,
        "attempts": attempts, "avoid_obstacles": avoid_obstacles,
    }
    if implement_sel is not None:
        next_params["implement"] = data["implement"]
    status = "partial" if completed else "blocked"
    detail = f"Completed {len(completed)} of {len(planned)} strokes on {sid}."
    if last_issues:
        detail += f" Last issues: {last_issues}"
    return make_result(status, detail, facts=facts, remaining=[next_params], held_after=held)
