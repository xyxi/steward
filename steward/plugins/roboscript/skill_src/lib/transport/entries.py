"""Parameter checks and skill entry points. Requires json and SkillError."""


def transport_view_fields():
    return ("target", "place", "bearing", "distance_m", "looks", "scan", "clear_of", "turn_clearance_m")


def transport_pick_fields():
    return (
        "object", "protected", "attempts", "support", "clear_of", "keep_contents",
        "approach_yaw_deg", "approach_yaw_rad", "approach_tol_deg",
    )


def transport_place_fields():
    return (
        "support", "supports", "settle", "placement", "at", "offset", "yaw_rad", "yaw_deg",
        "face_toward", "feature_axis", "feature_axis_deg", "heading",
        "constraints", "edge_keep", "keep_out", "avoid", "keep_away", "held_roll", "roll", "flip",
        "held_standing", "quarter", "allow_floor", "berth", "fallback", "plan_only", "prefer",
    )


def transport_transfer_fields():
    return (
        "transfers", "object", "destination", "source", "relation", "placement", "fit", "attempts", "constraints",
        "fallback", "retain", "retain_support", "hint", "on_hint", "exclude", "alternates", "spot", "offset",
        "clearance", "square", "edge_keep", "look_first", "yaw_rad", "yaw_deg",
        "face_toward", "feature_axis", "feature_axis_deg",
        "approach_yaw_deg", "approach_yaw_rad", "approach_tol_deg",
        "keep_held_on_failure", "keep_contents",
    )


def transport_item_fields():
    return tuple(name for name in transport_transfer_fields() if name != "transfers")


def transport_load_object(value, path):
    if isinstance(value, str):
        text = value.strip()
        if text and text[0] not in "[{":
            return value
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise SkillError(f"{path}: expected a JSON object ({exc.msg})") from None
    if not isinstance(value, dict):
        raise SkillError(f"{path}: expected an object")
    return value


def transport_selector(value, path):
    return validate_selector(transport_load_object(value, path), path)


def transport_selector_list(value, path):
    if isinstance(value, str):
        value = transport_load_object(value, path)
    if not isinstance(value, list) or not value:
        raise SkillError(f"{path}: expected a non-empty list")
    return [transport_selector(item, f"{path}[{index}]") for index, item in enumerate(value)]


def transport_attempts(value, path, default):
    if value is None:
        return default
    if type(value) is not int or value < 1:
        raise SkillError(f"{path}: expected a positive integer")
    return value


def transport_optional_number(data, key, path):
    if key not in data or data[key] is None:
        return None
    return _parameter_number(data[key], f"{path}.{key}")


def transport_point_list(value, path):
    if not isinstance(value, list):
        raise SkillError(f"{path}: expected a list of [x, y]")
    if len(value) == 2 and all(_finite_number(item) for item in value):
        return [_parameter_xy(value, path)]
    return [_parameter_xy(item, f"{path}[{index}]") for index, item in enumerate(value)]


def transport_normalize_pose(value, path, default_support=None):
    """Normalize shorthand placement values ('centre'/'centered'/'centred'/'free', inferred frame/support) before validate_pose."""
    if isinstance(value, str):
        key = value.strip().lower()
        if key in ("centre", "center", "centred", "centered"):
            raw = {"mode": "centre"}
        elif key == "free":
            raw = {"mode": "free"}
        else:
            raw = transport_load_object(value, path)
    else:
        raw = value
    if not isinstance(raw, dict):
        return validate_pose(raw, path)
    pose = dict(raw)
    if pose.get("mode") in ("center", "centred", "centered"):
        pose["mode"] = "centre"
    if "mode" not in pose:
        if "offset" in pose:
            pose["mode"] = "offset"
        elif "xy" in pose:
            pose["mode"] = "xy"
        elif "of" in pose:
            pose["mode"] = "relative"
    mode = pose.get("mode")
    if "frame" not in pose and mode in ("free", "centre", "offset", "xy", "relative"):
        pose["frame"] = {"free": "map", "centre": "support", "offset": "support",
                         "xy": "map", "relative": "object"}[mode]
    if mode in ("centre", "offset") and "support" not in pose and default_support is not None:
        pose["support"] = default_support
    return validate_pose(pose, path)


def transport_circles(value, path):
    if not isinstance(value, list):
        raise SkillError(f"{path}: expected a list of [x, y, radius]")
    circles = []
    for index, item in enumerate(value):
        if not isinstance(item, list) or len(item) != 3:
            raise SkillError(f"{path}[{index}]: expected [x, y, radius]")
        circles.append([_parameter_number(part, f"{path}[{index}][{pos}]") for pos, part in enumerate(item)])
    return circles


def transport_hint(value, path):
    if value is None:
        return None
    hint = parameter_fields(
        transport_load_object(value, path), path,
        optional=("category", "color", "footprint", "position", "aliases"),
    )
    if "category" in hint:
        hint["category"] = _parameter_text(hint["category"], f"{path}.category")
    if "color" in hint:
        hint["color"] = _parameter_text(hint["color"], f"{path}.color")
    if "footprint" in hint:
        hint["footprint"] = _parameter_number(hint["footprint"], f"{path}.footprint", minimum=0)
    if "position" in hint:
        if not isinstance(hint["position"], list) or len(hint["position"]) < 2:
            raise SkillError(f"{path}.position: expected a point")
        hint["position"] = [_parameter_number(part, f"{path}.position[{i}]") for i, part in enumerate(hint["position"])]
    if "aliases" in hint:
        hint["aliases"] = _parameter_strings(hint["aliases"], f"{path}.aliases")
    return hint


def transport_retain_spec(value, path):
    if value is None:
        return None
    spec = parameter_fields(transport_load_object(value, path), path, required=("label",), optional=("affordances",))
    spec["label"] = _parameter_text(spec["label"], f"{path}.label")
    if "affordances" in spec:
        spec["affordances"] = _parameter_strings(spec["affordances"], f"{path}.affordances")
    return spec


def transport_parse_face_toward(raw, path):
    """Parse face_toward + feature_axis/feature_axis_deg into (anchor, axis_rad)."""
    if raw.get("face_toward") is None:
        if raw.get("feature_axis") is not None or raw.get("feature_axis_deg") is not None:
            raise SkillError(f"{path}: feature_axis/feature_axis_deg requires face_toward")
        return None, math.pi / 2.0
    if raw.get("yaw_rad") is not None or raw.get("yaw_deg") is not None:
        raise SkillError(f"{path}: pass face_toward or yaw_deg/yaw_rad, not both")
    if raw.get("feature_axis") is not None and raw.get("feature_axis_deg") is not None:
        raise SkillError(f"{path}: pass feature_axis or feature_axis_deg, not both")
    ft = raw["face_toward"]
    if isinstance(ft, str):
        ft = transport_load_object(ft, f"{path}.face_toward")
    if isinstance(ft, dict) and ("xy" in ft or "frame" in ft):
        anchor = _validate_point(ft, f"{path}.face_toward")
    else:
        anchor = transport_selector(ft, f"{path}.face_toward")
    axis_map = {"+x": 0.0, "+y": math.pi / 2.0, "-x": math.pi, "-y": -math.pi / 2.0}
    if raw.get("feature_axis_deg") is not None:
        axis_rad = math.radians(_parameter_number(raw["feature_axis_deg"], f"{path}.feature_axis_deg"))
    elif raw.get("feature_axis") is not None:
        axis_key = _parameter_choice(raw["feature_axis"], f"{path}.feature_axis", ("+x", "+y", "-x", "-y"))
        axis_rad = axis_map[axis_key]
    else:
        axis_rad = math.pi / 2.0
    return anchor, axis_rad


def transport_parse_approach_yaw(raw, path):
    """Parse optional approach_yaw_deg/approach_yaw_rad and approach_tol_deg."""
    has_deg = raw.get("approach_yaw_deg") is not None
    has_rad = raw.get("approach_yaw_rad") is not None
    if has_deg and has_rad:
        raise SkillError(f"{path}: pass approach_yaw_deg or approach_yaw_rad, not both")
    yaw = None
    if has_deg:
        yaw = math.radians(_parameter_number(raw["approach_yaw_deg"], f"{path}.approach_yaw_deg"))
    elif has_rad:
        yaw = _parameter_number(raw["approach_yaw_rad"], f"{path}.approach_yaw_rad")
    if yaw is None and raw.get("approach_tol_deg") is not None:
        raise SkillError(f"{path}: approach_tol_deg requires approach_yaw_deg or approach_yaw_rad")
    tol_deg = 15.0 if raw.get("approach_tol_deg") is None else _parameter_number(
        raw["approach_tol_deg"], f"{path}.approach_tol_deg", minimum=1.0, maximum=90.0,
    )
    return yaw, math.radians(tol_deg)


def transport_transfer_item(value, path, inherited):
    if isinstance(value, str):
        value = transport_load_object(value, path)
    raw = parameter_fields(value, path, optional=transport_item_fields())
    item = dict(inherited)
    if "object" not in raw and "object" not in item:
        raise SkillError(f"{path}: missing object")
    if "destination" not in raw and "destination" not in item:
        raise SkillError(f"{path}: missing destination")
    if "object" in raw:
        item["object"] = transport_selector(raw["object"], f"{path}.object")
    if "destination" in raw:
        item["destination"] = transport_selector(raw["destination"], f"{path}.destination")
    if "source" in raw:
        item["source"] = transport_selector(raw["source"], f"{path}.source")
    if "relation" in raw:
        item["relation"] = _parameter_choice(raw["relation"], f"{path}.relation", ("on", "inside", "centred"))
    if "fit" in raw:
        item["fit"] = _parameter_choice(raw["fit"], f"{path}.fit", ("given", "free", "front", "centred"))
    if "attempts" in raw:
        item["attempts"] = transport_attempts(raw["attempts"], f"{path}.attempts", 1)
    if "placement" in raw:
        item["placement"] = transport_normalize_pose(raw["placement"], f"{path}.placement", item.get("destination"))
    if "constraints" in raw:
        item["constraints"] = validate_constraints(raw["constraints"], f"{path}.constraints")
        item["constraints_set"] = set(transport_load_object(raw["constraints"], f"{path}.constraints"))
    if "fallback" in raw:
        item["fallback"] = validate_fallbacks(raw["fallback"], f"{path}.fallback")
    for key in ("retain", "retain_support"):
        if key in raw:
            item[key] = transport_retain_spec(raw[key], f"{path}.{key}")
    for key in ("hint", "on_hint"):
        if key in raw:
            item[key] = transport_hint(raw[key], f"{path}.{key}")
    if "exclude" in raw:
        item["exclude"] = _parameter_strings(raw["exclude"], f"{path}.exclude")
    if "alternates" in raw:
        item["alternates"] = _parameter_strings(raw["alternates"], f"{path}.alternates")
    if "spot" in raw:
        item["spot"] = _parameter_xy(raw["spot"], f"{path}.spot")
    if "offset" in raw:
        item["offset"] = _parameter_xy(raw["offset"], f"{path}.offset")
    if "clearance" in raw:
        item["clearance"] = _parameter_number(raw["clearance"], f"{path}.clearance", minimum=0)
    if "square" in raw:
        if type(raw["square"]) is not bool:
            raise SkillError(f"{path}.square: expected a boolean")
        item["square"] = raw["square"]
    if "edge_keep" in raw:
        item["edge_keep"] = _parameter_number(raw["edge_keep"], f"{path}.edge_keep", minimum=0)
    if "look_first" in raw:
        item["look_first"] = _parameter_choice(raw["look_first"], f"{path}.look_first", ("auto", "always", "never"))
    if "yaw_rad" in raw and raw["yaw_rad"] is not None:
        item["yaw_rad"] = _parameter_number(raw["yaw_rad"], f"{path}.yaw_rad")
    if "yaw_deg" in raw and raw["yaw_deg"] is not None:
        if "yaw_rad" in raw and raw["yaw_rad"] is not None:
            raise SkillError(f"{path}: pass yaw_deg or yaw_rad, not both")
        item["yaw_rad"] = math.radians(_parameter_number(raw["yaw_deg"], f"{path}.yaw_deg"))
    if raw.get("face_toward") is not None or raw.get("feature_axis") is not None or raw.get("feature_axis_deg") is not None:
        ft_anchor, ft_axis = transport_parse_face_toward(raw, path)
        if ft_anchor is not None:
            item["face_toward"] = ft_anchor
            item["feature_axis_rad"] = ft_axis
    if raw.get("approach_yaw_deg") is not None or raw.get("approach_yaw_rad") is not None or raw.get("approach_tol_deg") is not None:
        ayaw, atol = transport_parse_approach_yaw(raw, path)
        if ayaw is not None:
            item["approach_yaw_rad"] = ayaw
        item["approach_tol_rad"] = atol
    if "keep_held_on_failure" in raw and raw["keep_held_on_failure"] is not None:
        if type(raw["keep_held_on_failure"]) is not bool:
            raise SkillError(f"{path}.keep_held_on_failure: expected a boolean")
        item["keep_held_on_failure"] = raw["keep_held_on_failure"]
    if "keep_contents" in raw and raw["keep_contents"] is not None:
        if type(raw["keep_contents"]) is not bool:
            raise SkillError(f"{path}.keep_contents: expected a boolean")
        item["keep_contents"] = raw["keep_contents"]
    item.setdefault("relation", "on")
    item.setdefault("fit", "given")
    if "attempts" not in item:
        item["attempts"] = 2 if item["fit"] in ("front", "centred") else 3
    if item["fit"] == "centred":
        item["relation"] = "centred"
        item["offset"] = [0.0, 0.0]
        item["clearance"] = 0.0
        item["edge_keep"] = 0.04
    return item


def transport_apply_pose(item):
    constraints = item.get("constraints_set") or set()
    if "clearance_m" in constraints and "clearance" not in item:
        item["clearance"] = item["constraints"]["clearance_m"]
    if "edge_clearance_m" in constraints and "edge_keep" not in item:
        item["edge_keep"] = item["constraints"]["edge_clearance_m"]
    if item.get("offset") is not None or item.get("spot") is not None or item.get("fit") == "centred":
        item["strict_offset"] = True
    pose = item.get("placement")
    if not pose:
        return item
    if pose["mode"] == "offset":
        item["offset"] = list(pose["offset"])
        item["strict_offset"] = True
    elif pose["mode"] == "xy":
        item["spot"] = list(pose["xy"])
        item["strict_offset"] = True
    elif pose["mode"] == "centre":
        item["offset"] = [0.0, 0.0]
        item["strict_offset"] = True
    if "yaw_rad" in pose and "yaw_rad" not in item:
        item["pose_yaw_rad"] = float(pose["yaw_rad"])
        item["pose_yaw_mode"] = pose["mode"]
    return item


def transport_pending(items, start):
    pending = []
    for item in items[start:]:
        raw = {key: item[key] for key in transport_item_fields() if key in item}
        if "face_toward" in item and "feature_axis_rad" in item and "feature_axis" not in raw and "feature_axis_deg" not in raw:
            raw["feature_axis_deg"] = round(math.degrees(float(item["feature_axis_rad"])), 4)
        if "approach_yaw_rad" in item and "approach_tol_rad" in item and "approach_tol_deg" not in raw:
            raw["approach_tol_deg"] = round(math.degrees(float(item["approach_tol_rad"])), 4)
        pending.append(raw)
    return pending


def transport_finish_list(result, items, index, done, *, raw=False):
    if raw:
        pending = [dict(item) for item in items[index:]]
    else:
        pending = transport_pending(items, index)
    held = result.get("held_after")
    if done:
        status, message = "partial", result.get("message") or "The list stopped early."
    else:
        status, message = result.get("status") or "blocked", result.get("message") or "The item was not completed."
    return make_result(
        status, noted(status, message, result.get("candidates") or ()),
        candidates=result.get("candidates") or [], remaining=pending, held_after=held,
    )


async def transport_view_run(ego, params):
    data = parameter_fields(params if isinstance(params, dict) else {}, "params", optional=transport_view_fields())
    if ("target" in data) == ("place" in data):
        raise SkillError("params: provide target or place")
    scan = _parameter_choice(data.get("scan") or "approach", "params.scan", ("approach", "clearance"))
    distance = transport_optional_number(data, "distance_m", "params")
    looks = None if "looks" not in data or data["looks"] is None else int(transport_attempts(data["looks"], "params.looks", 1))
    margin = 0.55 if "turn_clearance_m" not in data or data["turn_clearance_m"] is None else _parameter_number(
        data["turn_clearance_m"], "params.turn_clearance_m", minimum=0)
    side = None
    absolute = False
    if "bearing" in data and data["bearing"] is not None:
        bearing = parameter_fields(transport_load_object(data["bearing"], "params.bearing"), "params.bearing",
                                   required=("frame", "yaw_rad"))
        frame = _parameter_choice(bearing["frame"], "params.bearing.frame", ("approach", "map"))
        side = _parameter_number(bearing["yaw_rad"], "params.bearing.yaw_rad")
        absolute = frame == "map"
    summary = await ego.summary()
    if "place" in data:
        point = _validate_point(transport_load_object(data["place"], "params.place"), "params.place")
        viewed = await transport_view_point(
            ego, summary, point["xy"], distance, side, scan, looks, margin, absolute,
        )
    else:
        target = transport_selector(data["target"], "params.target")
        summary, obj, missing = await transport_bind_id(ego, summary, target)
        if missing is not None:
            return missing
        extra = []
        for index, selector in enumerate(data.get("clear_of") or []):
            summary, row, _ = await transport_bind_id(
                ego, summary, transport_selector(selector, f"params.clear_of[{index}]"),
            )
            if row is not None:
                extra.append(row["id"])
        if scan == "clearance":
            viewed = await transport_view_clearance(
                ego, summary, obj, distance, side if absolute else None, looks, margin, extra,
            )
        else:
            viewed = await transport_view_approach(ego, summary, obj, distance, side, absolute)
    summary = await ego.summary()
    status = "complete" if viewed.get("navigated") else "blocked"
    message = "The viewpoint was reached." if viewed.get("navigated") else "No reachable viewpoint was accepted."
    result = make_result(status, noted(status, message), held_after=transport_held(summary), candidates=[])
    result.update(viewed)
    if viewed.get("navigated"):
        fresh = next((row for row in summary["objects"] if row["id"] == viewed.get("target")), None)
        if fresh is not None:
            result["facts"] = [make_fact(
                "The track was viewed.", "observed",
                {"method": "ego.summary", "id": fresh["id"], "t": summary.get("t")},
            )]
            result["seen"] = transport_describe(fresh)
    return result


async def transport_pick_run(ego, params):
    data = parameter_fields(params if isinstance(params, dict) else {}, "params", optional=transport_pick_fields())
    if "object" not in data:
        raise SkillError("params: missing object")
    raw_items = data["object"]
    if isinstance(raw_items, str):
        loaded = transport_load_object(raw_items, "params.object")
        raw_items = loaded if isinstance(loaded, list) else [loaded]
    elif not isinstance(raw_items, list):
        raw_items = [raw_items]
    if not raw_items:
        raise SkillError("params.object: expected a selector or a non-empty list")
    selectors = [transport_selector(item, f"params.object[{index}]") for index, item in enumerate(raw_items)]
    protected = []
    if "protected" in data and data["protected"] is not None:
        protected = transport_selector_list(data["protected"] if not isinstance(data["protected"], str) else data["protected"],
                                            "params.protected")
    clear_of = []
    if "clear_of" in data and data["clear_of"] is not None:
        clear_of = transport_selector_list(data["clear_of"], "params.clear_of")
    attempts = transport_attempts(data.get("attempts"), "params.attempts", 3)
    keep_contents = bool(data.get("keep_contents"))
    if "keep_contents" in data and data["keep_contents"] is not None and type(data["keep_contents"]) is not bool:
        raise SkillError("params.keep_contents: expected a boolean")
    approach_yaw, approach_tol_rad = transport_parse_approach_yaw(data, "params")
    support_selector = transport_selector(data["support"], "params.support") if data.get("support") else None
    done = False
    for index, selector in enumerate(selectors):
        summary = await ego.summary()
        summary, obj, missing = await transport_bind_id(ego, summary, selector)
        if missing is not None:
            return transport_finish_list(missing, selectors, index, done, raw=True)
        protected_ids = []
        for guard in protected:
            for row in resolve_selector(summary, guard)["candidates"]:
                if row.get("id") and row["id"] not in protected_ids:
                    protected_ids.append(row["id"])
        if obj["id"] in protected_ids:
            blocked = make_result(
                "blocked", "The selected track is protected.",
                held_after=transport_held(summary), remaining=["choose an unprotected track"],
            )
            return transport_finish_list(blocked, selectors, index, done, raw=True)
        support = None
        if support_selector is not None:
            summary, support, _ = await transport_bind_id(ego, summary, support_selector)
        elif obj.get("on"):
            support = next((row for row in summary["objects"] if row["id"] == obj["on"]), None)
        home = [float(obj["position"][0]), float(obj["position"][1])] if obj.get("position") else None
        if clear_of and transport_held(summary) in (None, "unknown") and obj.get("position") and len(obj["position"]) >= 2:
            tx, ty = float(obj["position"][0]), float(obj["position"][1])
            hazards = []
            for guard in clear_of:
                for row in resolve_selector(summary, guard)["candidates"]:
                    if row["id"] != obj["id"] and row.get("position") and len(row["position"]) >= 2:
                        hazards.append((float(row["position"][0]), float(row["position"][1])))
            if hazards:
                hx, hy = min(hazards, key=lambda p: math.hypot(p[0] - tx, p[1] - ty))
                away = math.atan2(ty - hy, tx - hx)
                await transport_view_approach(ego, summary, obj, 0.85, side=away, absolute=True)
                summary = await ego.summary()
                refreshed = resolve_selector(summary, {"id": obj["id"]})["selected"]
                if refreshed is not None:
                    obj = refreshed
        result = await transport_pick_direct(
            ego, summary, obj, attempts, support, home, protected_ids=protected_ids, keep_contents=keep_contents,
            approach_yaw=approach_yaw, approach_tol_rad=approach_tol_rad,
        )
        if result.get("status") != "complete":
            return transport_finish_list(result, selectors, index, done, raw=True)
        done = True
    summary = await ego.summary()
    return make_result(
        "complete", noted("complete", "The selected tracks are held."), held_after=transport_held(summary),
    )


async def transport_place_run(ego, params):
    data = parameter_fields(params if isinstance(params, dict) else {}, "params", optional=transport_place_fields())
    settle = _parameter_choice(data.get("settle") or "reach", "params.settle", ("reach", "edge", "spread"))
    heading = _parameter_choice(data.get("heading") or "keep", "params.heading", ("keep", "support_edge", "along_edge"))
    plan_only = bool(data.get("plan_only"))
    if plan_only and settle == "spread":
        raise SkillError("params.plan_only: not supported when settle is 'spread'")
    if settle != "spread" and "support" not in data:
        raise SkillError("params: missing support")
    if settle == "spread" and "support" not in data and "supports" not in data:
        raise SkillError("params: missing support")
    summary = await ego.summary()
    supports = []
    if "supports" in data and data["supports"] is not None:
        for index, selector in enumerate(transport_selector_list(data["supports"], "params.supports")):
            summary, row, missing = await transport_bind_id(ego, summary, selector)
            if missing is not None:
                return missing
            supports.append(row)
    support = None
    support_sel = None
    if "support" in data:
        support_sel = transport_selector(data["support"], "params.support")
        summary, support, missing = await transport_bind_id(ego, summary, support_sel)
        if missing is not None:
            return missing
        if support["id"] not in {row["id"] for row in supports}:
            supports.insert(0, support)
    at = _parameter_xy(data["at"], "params.at") if data.get("at") is not None else None
    if data.get("offset") is not None and support is not None:
        dx, dy = _parameter_xy(data["offset"], "params.offset")
        support_yaw = math.radians(support.get("yawDeg") or 0.0)
        c, s = math.cos(support_yaw), math.sin(support_yaw)
        origin = support["position"]
        at = [origin[0] + c * dx - s * dy, origin[1] + s * dx + c * dy]
    release_yaw = None
    strict_yaw = False
    if data.get("yaw_rad") is not None and data.get("yaw_deg") is not None:
        raise SkillError("params: pass yaw_rad or yaw_deg, not both")
    if data.get("yaw_rad") is not None:
        release_yaw = _parameter_number(data["yaw_rad"], "params.yaw_rad")
    elif data.get("yaw_deg") is not None:
        release_yaw = math.radians(_parameter_number(data["yaw_deg"], "params.yaw_deg"))
    ft_anchor, ft_axis = transport_parse_face_toward(data, "params")
    if ft_anchor is not None and (settle != "reach" or heading != "keep"):
        raise SkillError("params.face_toward: only supported when settle is 'reach' and heading is 'keep'")
    if data.get("placement") is not None:
        pose = transport_normalize_pose(data["placement"], "params.placement", support_sel)
        if pose["mode"] == "xy":
            at = list(pose["xy"])
        elif pose["mode"] == "centre" and support is not None:
            origin = support["position"]
            at = [float(origin[0]), float(origin[1])]
        elif pose["mode"] == "offset" and support is not None:
            support_yaw = math.radians(support.get("yawDeg") or 0.0)
            c, s = math.cos(support_yaw), math.sin(support_yaw)
            dx, dy = pose["offset"]
            origin = support["position"]
            at = [origin[0] + c * dx - s * dy, origin[1] + s * dx + c * dy]
        elif pose["mode"] == "relative":
            resolved = resolve_placement(summary, pose)
            if not isinstance(resolved, dict) or resolved.get("status") != "complete":
                return resolved
            mapped = resolved.get("pose") or {}
            if mapped.get("xy") is not None:
                at = [float(mapped["xy"][0]), float(mapped["xy"][1])]
            if settle != "edge" and mapped.get("yaw_rad") is not None:
                release_yaw = float(mapped["yaw_rad"])
        if settle != "edge" and "yaw_rad" in pose and pose["mode"] != "relative":
            raw = float(pose["yaw_rad"])
            if pose["mode"] in ("free", "xy"):
                release_yaw = raw
            elif pose["mode"] in ("centre", "offset") and support is not None:
                release_yaw = math.radians(support.get("yawDeg") or 0.0) + raw
    if ft_anchor is not None:
        place_xy = at if at is not None else (_object_xy(support) if support is not None else None)
        release_yaw, face_err = transport_face_toward_yaw(summary, place_xy, ft_anchor, feature_axis_rad=ft_axis)
        if face_err is not None:
            return make_result(
                "unknown", f"Could not resolve face_toward heading: {face_err}.",
                held_after=transport_held(summary), remaining=["resolve face_toward target"],
            )
        strict_yaw = True
    edge_keep = transport_optional_number(data, "edge_keep", "params")
    roll = transport_optional_number(data, "roll", "params")
    flip = bool(data.get("flip"))
    if "flip" in data and data["flip"] is not None and type(data["flip"]) is not bool:
        raise SkillError("params.flip: expected a boolean")
    if flip and roll is not None:
        raise SkillError("params: flip and roll cannot both be set")
    if flip and settle != "reach":
        raise SkillError("params.flip: only supported when settle is 'reach'")
    held_roll = 0.0 if "held_roll" not in data or data["held_roll"] is None else _parameter_number(
        data["held_roll"], "params.held_roll")
    keep_away = 0.1 if "keep_away" not in data or data["keep_away"] is None else _parameter_number(
        data["keep_away"], "params.keep_away", minimum=0)
    avoid = transport_point_list(data.get("avoid") or [], "params.avoid")
    keep_out = transport_circles(data.get("keep_out") or [], "params.keep_out")
    berth = transport_point_list(data.get("berth") or [], "params.berth")
    prefer = _parameter_xy(data["prefer"], "params.prefer") if data.get("prefer") is not None else None
    allow_floor = bool(data.get("allow_floor"))
    if data.get("fallback") is not None:
        validate_fallbacks(data["fallback"], "params.fallback")
    constraints = {}
    constraint_keys = set()
    if data.get("constraints") is not None:
        raw_constraints = data["constraints"]
        if isinstance(raw_constraints, str):
            raw_constraints = transport_load_object(raw_constraints, "params.constraints")
        constraints = validate_constraints(raw_constraints, "params.constraints")
        if isinstance(raw_constraints, dict):
            constraint_keys = set(raw_constraints)
    if "edge_clearance_m" in constraint_keys and edge_keep is None:
        edge_keep = constraints["edge_clearance_m"]
    clearance = constraints["clearance_m"] if "clearance_m" in constraint_keys else None
    started_t = summary.get("t")
    held_now = transport_held(summary)
    if "approach_side" in constraint_keys and constraints.get("approach_side") not in (None, "auto"):
        return make_result(
            "unknown", "The requested approach side has no established front frame.",
            held_after=held_now,
        )
    keep_upright = "keep_upright" in constraint_keys and bool(constraints.get("keep_upright"))
    if keep_upright:
        issue = transport_upright_issue(
            summary, roll=roll, held_roll=held_roll, held_standing=bool(data.get("held_standing")),
        )
        if issue:
            return make_result("unknown", issue, held_after=held_now)
    budget = constraints.get("time_budget_s") if "time_budget_s" in constraint_keys else None
    if budget is not None:
        clock = await ego.summary()
        issue = transport_budget_issue(started_t, clock.get("t"), budget)
        if issue:
            return make_result("unknown", issue, held_after=transport_held(clock))
        summary = clock
    predict_limit = int(constraints["max_retries"]) + 1 if "max_retries" in constraint_keys else None
    if settle == "edge":
        result = await transport_place_edge(
            ego, summary, support, at=at, keep_out=keep_out, prefer=prefer, held_roll=held_roll,
            held_standing=bool(data.get("held_standing")), quarter=bool(data.get("quarter")),
            plan_only=plan_only, edge_keep=0.08 if edge_keep is None else edge_keep,
            keep_upright=keep_upright, clearance=clearance,
            time_budget_s=budget, started_t=started_t,
        )
    elif settle == "spread":
        result = await transport_place_spread(
            ego, supports, avoid=avoid, keep=keep_away, berth=berth, roll=roll,
            heading=None if heading == "keep" else heading, allow_floor=allow_floor,
        )
    else:
        result = await transport_place_reach(
            ego, summary, support, at=at, yaw=release_yaw, edge_keep=edge_keep, roll=roll, flip=flip, avoid=avoid,
            keep_away=keep_away, keep_out=keep_out, use_edge_yaw=heading in ("support_edge", "along_edge"),
            long_edge=(heading == "along_edge"), clearance=clearance, time_budget_s=budget, started_t=started_t,
            predict_limit=predict_limit, plan_only=plan_only, strict_yaw=strict_yaw,
        )
    if isinstance(result, dict) and result.get("status"):
        result = dict(result)
        result["message"] = noted(result["status"], result.get("message") or "", result.get("candidates") or ())
    return result


async def transport_transfer_run(ego, params):
    data = parameter_fields(params if isinstance(params, dict) else {}, "params", optional=transport_transfer_fields())
    if "transfers" in data and any(key in data for key in ("object", "destination")):
        raise SkillError("params: pass transfers or one object and destination, not both")
    inherited = {}
    if "transfers" in data:
        raw_items = data["transfers"]
        if isinstance(raw_items, str):
            raw_items = transport_load_object(raw_items, "params.transfers")
        if not isinstance(raw_items, list) or not raw_items:
            raise SkillError("params.transfers: expected a non-empty list")
        shared = {
            key: data[key] for key in transport_item_fields()
            if key in data and key not in ("object", "destination")
        }
        items = []
        for index, item in enumerate(raw_items):
            path = f"params.transfers[{index}]"
            if isinstance(item, str):
                item = transport_load_object(item, path)
            if isinstance(item, dict) and shared:
                merged = dict(shared)
                merged.update(item)
                item = merged
            items.append(transport_apply_pose(transport_transfer_item(item, path, {})))
    else:
        items = [transport_apply_pose(transport_transfer_item(data, "params", inherited))]
    selectors = []
    for item in items:
        for key in ("object", "destination", "source"):
            if item.get(key):
                selectors.append(item[key])
    if selectors:
        await resolve_observed(ego, selectors[0], survey=True, also=selectors[1:])
    done = False
    facts = []
    for index, item in enumerate(items):
        result = await transport_run_transfer(ego, item)
        item_facts = [fact for fact in (result.get("facts") or []) if isinstance(fact, dict)]
        if result.get("status") == "complete":
            placed_id = result.get("object") or result.get("placed")
            support_id = result.get("on")
            if placed_id and not any((fact.get("source") or {}).get("id") == placed_id for fact in item_facts):
                item_facts.append(make_fact(
                    f"Track {placed_id} rests on {support_id}.", "observed",
                    {"method": "ego.summary", "id": placed_id, "support_id": support_id},
                ))
        facts.extend(item_facts)
        if result.get("status") != "complete":
            pending = transport_pending(items, index)
            held = result.get("held_after", "unknown")
            status = "partial" if done else result.get("status") or "blocked"
            message = noted(status, result.get("message") or "The transfer stopped.", result.get("candidates") or ())
            return make_result(status, message, candidates=result.get("candidates") or [],
                               remaining=pending, held_after=held, facts=facts)
        done = True
    summary = await ego.summary()
    return make_result("complete", noted("complete", "Every requested track is on its destination."),
                       held_after=transport_held(summary), facts=facts)
