"""General multi-step ordered pick-and-place fulfillment recipe skill."""


def _fulfill_step_fields():
    return (
        "object", "destination", "source", "relation", "placement", "fit", "attempts", "constraints",
        "fallback", "retain", "retain_support", "hint", "on_hint", "exclude", "alternates", "spot",
        "offset", "clearance", "square", "edge_keep", "look_first", "yaw_rad", "yaw_deg",
        "face_toward", "feature_axis", "feature_axis_deg",
        "approach_yaw_deg", "approach_yaw_rad", "approach_tol_deg",
        "keep_held_on_failure", "keep_contents",
    )


def _fulfill_parse_scan(raw, path):
    """Parse optional scan_structure spec into survey_vantages kwargs."""
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = transport_load_object(raw, path)
    if isinstance(raw, str):
        return {"around": transport_selector(raw, path), "mode": "frontage", "count": 3, "stop_when_found": False}
    if not isinstance(raw, dict):
        raise SkillError(f"{path}: expected a selector or scan object")
    if "around" in raw:
        spec = parameter_fields(raw, path, required=("around",), optional=("mode", "count", "distance_m", "dwell_s"))
        out = {
            "around": transport_selector(spec["around"], f"{path}.around"),
            "mode": _parameter_choice(spec.get("mode") or "frontage", f"{path}.mode", ("frontage", "ring")),
            "stop_when_found": False,
        }
        if spec.get("count") is not None:
            cnt = int(transport_attempts(spec["count"], f"{path}.count", 3))
            if cnt > 8:
                raise SkillError(f"{path}.count: expected at most 8 vantages")
            out["count"] = cnt
        if spec.get("distance_m") is not None:
            out["distance_m"] = _parameter_number(spec["distance_m"], f"{path}.distance_m", minimum=0.4, maximum=3.5)
        if spec.get("dwell_s") is not None:
            out["dwell_s"] = _parameter_number(spec["dwell_s"], f"{path}.dwell_s", minimum=0.0, maximum=10.0)
        return out
    return {"around": transport_selector(raw, path), "mode": "frontage", "count": 3, "stop_when_found": False}


def _fulfill_parse_return(raw, path):
    """Parse optional return_to pose into move_base kwargs."""
    if raw is None:
        return None
    if isinstance(raw, list):
        return {"xy": _parameter_xy(raw, path)}
    spec = parameter_fields(
        transport_load_object(raw, path), path,
        required=("xy",), optional=("frame", "yaw_deg", "yaw_rad", "pos_tol_m", "yaw_tol_deg", "attempts"),
    )
    if spec.get("frame") is not None:
        _parameter_choice(spec["frame"], f"{path}.frame", ("map",))
    out = {"xy": _parameter_xy(spec["xy"], f"{path}.xy")}
    if spec.get("yaw_deg") is not None and spec.get("yaw_rad") is not None:
        raise SkillError(f"{path}: pass yaw_deg or yaw_rad, not both")
    if spec.get("yaw_deg") is not None:
        out["yaw_deg"] = _parameter_number(spec["yaw_deg"], f"{path}.yaw_deg")
    if spec.get("yaw_rad") is not None:
        out["yaw_rad"] = _parameter_number(spec["yaw_rad"], f"{path}.yaw_rad")
    if spec.get("pos_tol_m") is not None:
        out["pos_tol_m"] = _parameter_number(spec["pos_tol_m"], f"{path}.pos_tol_m", minimum=0.02, maximum=1.0)
    if spec.get("yaw_tol_deg") is not None:
        out["yaw_tol_deg"] = _parameter_number(spec["yaw_tol_deg"], f"{path}.yaw_tol_deg", minimum=1.0, maximum=90.0)
    if spec.get("attempts") is not None:
        out["attempts"] = transport_attempts(spec["attempts"], f"{path}.attempts", 3)
    return out


async def transport_fulfill_order_run(ego, params):
    """Optional structure frontage scan, strict ordered transfer steps, and optional return move."""
    raw_params = params if isinstance(params, dict) else {}
    if "remaining" in raw_params and raw_params["remaining"] is not None:
        rem = raw_params["remaining"]
        if isinstance(rem, list) and rem and isinstance(rem[0], dict):
            raw_params = dict(rem[0])
        elif isinstance(rem, dict):
            raw_params = dict(rem)
        else:
            raise SkillError("params.remaining: expected a list containing the remaining fulfill_order dict")
    data = parameter_fields(
        raw_params,
        "params",
        required=("steps",),
        optional=("scan_structure", "return_to", "attempts", "remaining"),
    )
    raw_steps = data["steps"]
    if not isinstance(raw_steps, list) or (not raw_steps and data.get("return_to") is None):
        raise SkillError("params.steps: expected a non-empty list")
    default_attempts = 3 if data.get("attempts") is None else transport_attempts(data["attempts"], "params.attempts", 3)
    scan_kw = _fulfill_parse_scan(data.get("scan_structure"), "params.scan_structure")
    return_kw = _fulfill_parse_return(data.get("return_to"), "params.return_to")

    allowed = _fulfill_step_fields()
    validated_steps = []
    for i, raw_step in enumerate(raw_steps):
        step = parameter_fields(
            transport_load_object(raw_step, f"params.steps[{i}]"),
            f"params.steps[{i}]",
            required=("object", "destination"),
            optional=tuple(k for k in allowed if k not in ("object", "destination")),
        )
        # Validate transfer step parameters upfront before moving anything.
        transport_transfer_item(dict(step), f"params.steps[{i}]", {})
        call_step = dict(step)
        if "attempts" not in call_step or call_step["attempts"] is None:
            call_step["attempts"] = default_attempts
        validated_steps.append(call_step)

    facts = []
    completed = []
    progressed = False

    if scan_kw is not None:
        scan_res = await ego.call("survey_vantages", **scan_kw)
        if scan_res.get("ok") or scan_res.get("visited"):
            facts.append(make_fact(
                f"Scanned structure across {len(scan_res.get('visited') or ())} vantage(s).",
                "commanded", {"method": "ego.call"},
            ))
            progressed = True

    for idx, step_kw in enumerate(validated_steps):
        res = await ego.call("transfer_object", **step_kw)
        if not res.get("ok"):
            snap = await ego.summary()
            rem_payload = {"steps": raw_steps[idx:], "attempts": default_attempts}
            if data.get("return_to") is not None:
                rem_payload["return_to"] = data["return_to"]
            status = "partial" if (completed or progressed) else (res.get("status") or "blocked")
            return {
                **make_result(
                    status,
                    f"Order stopped at step {idx + 1} of {len(validated_steps)}: {res.get('message') or ''}",
                    facts=facts, candidates=res.get("candidates") or (),
                    remaining=[rem_payload], held_after=transport_held(snap),
                ),
                "completed": completed,
            }
        progressed = True
        obj_id = res.get("object") or res.get("placed")
        on_id = res.get("on")
        for f in reversed(res.get("facts") or ()):
            src = f.get("source") if isinstance(f, dict) else None
            if isinstance(src, dict):
                obj_id = obj_id or src.get("id")
                on_id = on_id or src.get("support_id")
                if obj_id and on_id:
                    break
        if obj_id is None:
            cands = res.get("candidates") or ()
            if len(cands) == 1 and isinstance(cands[0], dict):
                obj_id = cands[0].get("id")
                on_id = on_id or cands[0].get("on")
        done_entry = {
            "step": idx + 1,
            "object": obj_id,
            "on": on_id,
        }
        completed.append(done_entry)
        facts.append(make_fact(
            f"Completed order step {idx + 1}: placed {done_entry['object']} on {done_entry['on']}.",
            "observed", {"method": "ego.call", "id": done_entry["object"]},
        ))

    if return_kw is not None:
        ret_res = await ego.call("move_base", **return_kw)
        if not ret_res.get("ok"):
            snap = await ego.summary()
            ret_status = "partial" if (completed or progressed) else (ret_res.get("status") or "blocked")
            return {
                **make_result(
                    ret_status,
                    f"All {len(completed)} order step(s) completed, but return move stopped: {ret_res.get('message') or ''}",
                    facts=facts, remaining=[{"steps": [], "return_to": data["return_to"]}],
                    held_after=transport_held(snap),
                ),
                "completed": completed,
            }
        facts.append(make_fact(
            f"Returned to pose {return_kw['xy']}.",
            "commanded", {"method": "ego.call"},
        ))

    snap = await ego.summary()
    return {
        **make_result(
            "complete",
            f"Completed all {len(completed)} ordered transfer step(s).",
            facts=facts, held_after=transport_held(snap),
        ),
        "completed": completed,
    }
