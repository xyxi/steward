"""Transport skill. Shared helpers are inlined from skill_src."""
import json
import math

from steward_roboscript.skills.api import SkillError

NAME = "tilt_held_container"
LAYER = "skill"
DESCRIPTION = (
    "Tilt or pour a held or selected container over a support surface while keeping it held in the gripper. "
    "Supports axis-aligned broadside or end-on regrasp when tilting along the container's long or short axis, "
    "and directional sign selection via down_direction_rad or down_direction_deg. "
    "One call: {\"support\": {\"id\": \"e:2\"}, \"axis\": \"long_axis\"}."
)
PARAMS = {
    "support": "Selector for the support surface over which to tilt the container.",
    "container": "Optional selector for the container to grasp if the hand is empty.",
    "axis": "Optional 'current' (default), 'long_axis' (broadside grasp so roll tips end-to-end), or 'short_axis' (end-on grasp).",
    "roll_rad": "Optional signed roll angle in radians. Omit for the host default.",
    "down_direction_rad": "Optional world bearing (radians) toward which the lowered side/end should point. Mutually exclusive with down_direction_deg.",
    "down_direction_deg": "Optional world bearing (degrees) toward which the lowered side/end should point. Mutually exclusive with down_direction_rad.",
    "offset": "Optional support-local [dx, dy] offset over which to tilt.",
    "allow_regrasp": "Optional boolean (default true): place and regrasp on support if current grasp does not match requested axis.",
    "attempts": "Optional maximum attempts. Omit for 2.",
}



def _document_payload(value, path, depth=0):
    if depth > 32:
        raise SkillError(f"{path}: document payload nesting exceeds 32 levels")
    if value is None or isinstance(value, (str, bool)) or _finite_number(value):
        return value
    if isinstance(value, list):
        return [_document_payload(item, f"{path}[{i}]", depth + 1) for i, item in enumerate(value)]
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        return {key: _document_payload(item, f"{path}.{key}", depth + 1) for key, item in value.items()}
    raise SkillError(f"{path}: expected a JSON value with finite numbers and string object keys")

def _document_identity(value, path):
    _parameter_choice(value["kind"], f"{path}.kind", ("fixture", "manual", "robot", "job"))
    for key in ("id", "revision"):
        _parameter_text(value[key], f"{path}.{key}")
    return value["kind"], value["id"], value["revision"]

def validate_document(value, path="document"):
    """Check the declared-document envelope and copy its JSON payload."""
    value = parameter_fields(value, path, required=("kind", "id", "revision", "issuer", "units", "frame", "payload"))
    _document_identity(value, path)
    _parameter_choice(value["units"], f"{path}.units", ("SI",))
    for key in ("issuer", "frame"):
        _parameter_text(value[key], f"{path}.{key}")
    if not isinstance(value["payload"], dict):
        raise SkillError(f"{path}.payload: expected an object")
    value["payload"] = _document_payload(value["payload"], f"{path}.payload")
    return value

def resolve_document(value, documents=(), *, kind=None, path="document"):
    """Resolve an inline envelope or an exact reference in the supplied documents."""
    value = parameter_fields(
        value, path, optional=("kind", "id", "revision", "issuer", "units", "frame", "payload", "ref"),
    )
    if "ref" in value:
        value = parameter_fields(value, path, required=("ref",))
        ref_path = f"{path}.ref"
        ref = parameter_fields(value["ref"], ref_path, required=("kind", "id", "revision"))
        identity = _document_identity(ref, ref_path)
        if not isinstance(documents, (list, tuple)):
            raise SkillError("documents: expected a list of declared document envelopes")
        matches = []
        for i, candidate in enumerate(documents):
            candidate_path = f"documents[{i}]"
            envelope = validate_document(candidate, candidate_path)
            if _document_identity(envelope, candidate_path) == identity:
                matches.append(envelope)
        if len(matches) != 1:
            raise SkillError(f"{ref_path}: expected one supplied document for {identity!r}, found {len(matches)}")
        envelope = matches[0]
    else:
        envelope = validate_document(value, path)
    if kind is not None and envelope["kind"] != kind:
        raise SkillError(f"{path}.kind: expected {kind!r}, got {envelope['kind']!r}")
    return envelope

def validate_pose(value, path="pose"):
    """Validate a placement mode, including its named coordinate frame."""
    value = parameter_fields(
        value, path, required=("mode", "frame"), optional=("support", "of", "xy", "offset", "yaw_rad"),
    )
    mode = _parameter_choice(value["mode"], f"{path}.mode", ("free", "centre", "offset", "xy", "relative"))
    frame, required = {
        "free": ("map", ()),
        "centre": ("support", ("support",)),
        "offset": ("support", ("support", "offset")),
        "xy": ("map", ("xy",)),
        "relative": ("object", ("of", "offset")),
    }[mode]
    value = parameter_fields(value, path, required=("mode", "frame", *required), optional=("yaw_rad",))
    _parameter_choice(value["frame"], f"{path}.frame", (frame,))
    for key in ("support", "of"):
        if key in value:
            value[key] = validate_selector(value[key], f"{path}.{key}")
    for key in ("xy", "offset"):
        if key in value:
            value[key] = _parameter_xy(value[key], f"{path}.{key}")
    if "yaw_rad" in value:
        value["yaw_rad"] = _parameter_number(value["yaw_rad"], f"{path}.yaw_rad")
    return value

def resolve_placement(summary, value):
    """Resolve a planar placement in the estimated map, leaving physical checks to the caller."""
    pose = validate_pose(value)
    held = (summary.get("self") or {}).get("holding", "unknown")
    key = "support" if "support" in pose else "of"
    out = {"frame": "map", "xy": pose.get("xy"), "yaw_rad": pose.get("yaw_rad"), "reference_id": None}
    candidates = []
    facts = []
    if key in pose:
        resolved = resolve_selector(summary, pose[key])
        candidates = resolved["candidates"]
        obj = resolved["selected"]
        if obj is None:
            if candidates:
                return make_result("ambiguous", "Select one placement reference by id or a decisive ordering.",
                                   candidates=candidates, remaining=["resolve placement reference"], held_after=held)
            return make_result("unknown", "No placement reference matches the available Ego tracks.",
                               remaining=["resolve placement reference"], held_after=held)
        xy = _object_xy(obj)
        dx, dy = pose.get("offset", (0.0, 0.0))
        yaw = obj.get("yawDeg")
        needs_yaw = dx != 0 or dy != 0 or "yaw_rad" in pose
        if xy is None or (needs_yaw and not _finite_number(yaw)):
            return make_result("unknown", "The placement reference lacks the required map position or yaw.",
                               candidates=candidates, remaining=["resolve placement pose"], held_after=held)
        angle = math.radians(yaw) if needs_yaw else 0.0
        c, s = math.cos(angle), math.sin(angle)
        out["xy"] = [xy[0] + dx * c - dy * s, xy[1] + dx * s + dy * c]
        out["reference_id"] = obj["id"]
        if "yaw_rad" in pose:
            out["yaw_rad"] = angle + pose["yaw_rad"]
        facts.append(make_fact("Placement coordinates are derived from the reference track.", "inferred",
                               {"method": "ego.summary", "id": obj["id"], "t": summary.get("t")}))
    return {**make_result("complete", "Placement parameters resolved.", facts=facts,
                          candidates=candidates, held_after=held), "pose": out}

def validate_fallbacks(value, path="fallback"):
    """Validate ordered caller-authorized alternatives without resolving live targets."""
    if not isinstance(value, list):
        raise SkillError(f"{path}: expected an ordered list of alternatives")
    alternatives = []
    for i, item in enumerate(value):
        field = f"{path}[{i}]"
        item = parameter_fields(item, field, required=("kind",), optional=("selector", "pose"))
        kind = _parameter_choice(item["kind"], f"{field}.kind", ("support", "staging", "viewpoint"))
        required = ("pose",) if kind == "viewpoint" else ("selector",)
        item = parameter_fields(item, field, required=("kind", *required), optional=("selector", "pose"))
        if "selector" in item:
            item["selector"] = validate_selector(item["selector"], f"{field}.selector")
        if "pose" in item:
            item["pose"] = validate_pose(item["pose"], f"{field}.pose")
        if kind == "viewpoint" and item["pose"]["mode"] == "free":
            raise SkillError(f"{field}.pose.mode: a viewpoint needs explicit or reference-based coordinates")
        alternatives.append(item)
    return alternatives

def make_fact(claim, kind, source):
    """Record an assertion with its evidentiary kind and source."""
    _parameter_text(claim, "fact.claim")
    _parameter_choice(kind, "fact.kind", ("observed", "inferred", "commanded", "previously_verified"))
    if not isinstance(source, dict):
        raise SkillError("fact.source: expected an object with a method")
    _parameter_text(source.get("method"), "fact.source.method")
    return {"claim": claim, "kind": kind, "source": dict(source)}

def make_result(status, message, *, facts=(), candidates=(), remaining=(), held_after="unknown"):
    """Build a result whose completion flags refer to the requested outcome.

    The first field, next, and the first sentence of message are the same instruction.
    Skill-specific detail follows that sentence.
    """
    def leads():
        return {
            "complete": (
                "This request is finished and must not be repeated; when it completes the work you were given, "
                "report that now to whoever gave the job (for example with your stage-report tool), "
                "before any other request or move, because a later request may undo it and the work is "
                "checked when it is reported."
            ),
            "partial": (
                "This request is not finished, so call the same skill again with `remaining` passed unchanged."
            ),
            "blocked": (
                "What was achieved stays as it is: the listed step could not be done within this skill's own "
                "retries, repeating the same request repeats the same attempts, so report what was achieved."
            ),
            "ambiguous": "Choose among `candidates` and call the same skill again.",
            "unknown": "Nothing was changed.",
        }

    def detail_of(text, sentences):
        """Return the skill detail without a lead a wrapped result already carries."""
        body = " ".join(str(text).split())
        changed = True
        while changed and body:
            changed = False
            for sentence in sentences.values():
                if body == sentence:
                    body = ""
                    changed = True
                    break
                if body.startswith(sentence + " "):
                    body = body[len(sentence) + 1:].strip()
                    changed = True
                    break
        return body

    _parameter_choice(status, "result.status", ("complete", "partial", "ambiguous", "blocked", "unknown"))
    _parameter_text(message, "result.message")
    if held_after is not None:
        _parameter_text(held_after, "result.held_after")
    sentences = leads()
    lead = sentences[status]
    detail = detail_of(message, sentences)
    text = lead if not detail else f"{lead} {detail}"
    complete = status == "complete"
    return {
        "next": lead,
        "status": status,
        "message": text,
        "ok": complete,
        "done": complete,
        "held_after": held_after,
        "facts": list(facts),
        "candidates": list(candidates),
        "remaining": list(remaining),
    }

def _validate_anchor(value, path, depth):
    anchor = parameter_fields(
        value, path,
        optional=("frame", "xy", "id", "category", "on", "near", "exclude",
                  "affordance", "role", "color", "min_confidence", "on_evidence",
                  "graspable_only", "max_extent_m", "min_extent_m", "z_range_m",
                  "order_by", "of"),
    )
    if "frame" in anchor or "xy" in anchor:
        return _validate_point(anchor, path)
    return validate_selector(anchor, path, depth=depth)

def validate_selector(value, path="selector", *, depth=0):
    """Normalize one selector, including at most four levels of nested references."""
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise SkillError(f"{path}: expected a non-empty string")
        if text[0] not in "[{":
            value = {"id": text} if ":" in text else {"category": [text]}
    if depth >= 4:
        raise SkillError(f"{path}: selectors can nest to four levels")
    attrs = (
        "category", "on", "near", "exclude", "affordance", "role", "color",
        "min_confidence", "on_evidence", "graspable_only", "max_extent_m", "min_extent_m", "z_range_m",
    )
    out = parameter_fields(value, path, optional=("id", *attrs, "order_by", "of"))
    if "id" in out:
        if any(key in out for key in attrs):
            raise SkillError(f"{path}: use either id or attribute filters")
        out["id"] = _parameter_text(out["id"], f"{path}.id")
    for key in ("category", "role", "affordance", "color"):
        if key in out:
            out[key] = _parameter_strings(out[key], f"{path}.{key}", single=True)
    if "exclude" in out:
        out["exclude"] = _parameter_strings(out["exclude"], f"{path}.exclude")
    if "min_confidence" in out:
        out["min_confidence"] = _parameter_number(out["min_confidence"], f"{path}.min_confidence",
                                                  minimum=0, maximum=1)
    if "graspable_only" in out:
        if type(out["graspable_only"]) is not bool:
            raise SkillError(f"{path}.graspable_only: expected a boolean")
    if "max_extent_m" in out:
        out["max_extent_m"] = _parameter_number(out["max_extent_m"], f"{path}.max_extent_m", minimum=0)
    if "min_extent_m" in out:
        out["min_extent_m"] = _parameter_number(out["min_extent_m"], f"{path}.min_extent_m", minimum=0)
    if "max_extent_m" in out and "min_extent_m" in out and out["min_extent_m"] > out["max_extent_m"]:
        raise SkillError(f"{path}: min_extent_m must not exceed max_extent_m")
    if "z_range_m" in out:
        zr = out["z_range_m"]
        if not isinstance(zr, list) or len(zr) != 2:
            raise SkillError(f"{path}.z_range_m: expected [z_min, z_max]")
        zmin = _parameter_number(zr[0], f"{path}.z_range_m[0]")
        zmax = _parameter_number(zr[1], f"{path}.z_range_m[1]")
        if zmin > zmax:
            raise SkillError(f"{path}.z_range_m: z_min must not exceed z_max")
        out["z_range_m"] = [zmin, zmax]
    if "on" in out:
        out["on"] = validate_selector(out["on"], f"{path}.on", depth=depth + 1)
    if "on_evidence" in out:
        if "on" not in out:
            raise SkillError(f"{path}.on_evidence: requires an on selector")
        _parameter_choice(out["on_evidence"], f"{path}.on_evidence", ("reported", "allow_inferred"))
    if "near" in out:
        near = parameter_fields(out["near"], f"{path}.near", required=("of", "radius_m"))
        out["near"] = {
            "of": _validate_anchor(near["of"], f"{path}.near.of", depth + 1),
            "radius_m": _parameter_number(near["radius_m"], f"{path}.near.radius_m", minimum=0),
        }
    if "order_by" in out:
        _parameter_choice(out["order_by"], f"{path}.order_by",
                          ("nearest", "farthest", "largest", "smallest", "leftmost", "rightmost",
                           "highest", "lowest", "highest_confidence", "least_uncertain"))
    if "of" in out:
        if out.get("order_by") not in ("nearest", "farthest"):
            raise SkillError(f"{path}.of: accepted with nearest or farthest ordering")
        out["of"] = _validate_anchor(out["of"], f"{path}.of", depth + 1)
    return out

def _object_xy(obj):
    position = obj.get("position") or ()
    return position[:2] if len(position) >= 2 and all(map(_finite_number, position[:2])) else None

def _object_extent(obj):
    for key in ("extentM", "sizeM"):
        size = obj.get(key) or ()
        if len(size) >= 2 and all(_finite_number(n) and n > 0 for n in size[:2]):
            return size
    return None

def _selector_confidence(obj, selector):
    """Return the confidence in the requested labels, when the snapshot provides it."""
    scores = []
    if "category" in selector:
        distribution = obj.get("categories") or {}
        for label in selector["category"]:
            score = distribution.get(label)
            if score is None and label == obj.get("category"):
                score = obj.get("categoryConfidence")
            if _finite_number(score):
                scores.append(score)
        if not scores:
            return None
    if "role" in selector:
        score = obj.get("roleConfidence")
        if not _finite_number(score):
            return None
        return min(max(scores), score) if scores else score
    return max(scores) if scores else obj.get("categoryConfidence")

def _matches_attributes(obj, selector):
    if "id" in selector:
        return obj["id"] == selector["id"]
    if obj["id"] in selector.get("exclude", ()):
        return False
    if "role" in selector and obj.get("role") not in selector["role"]:
        return False
    if "affordance" in selector and not any(
        item in (obj.get("affordances") or ()) for item in selector["affordance"]
    ):
        return False
    if selector.get("graspable_only"):
        affs = set(obj.get("affordances") or ())
        if "graspable" not in affs:
            return False
        ext = _object_extent(obj)
        if ext is not None and len(ext) >= 3 and _finite_number(ext[2]):
            if max(float(ext[0]), float(ext[1])) >= 0.45 and float(ext[2]) >= 0.35:
                return False
    if "max_extent_m" in selector or "min_extent_m" in selector:
        ext = _object_extent(obj)
        if ext is None:
            return False
        span = max(float(ext[0]), float(ext[1]))
        if "max_extent_m" in selector and span > selector["max_extent_m"]:
            return False
        if "min_extent_m" in selector and span < selector["min_extent_m"]:
            return False
    if "z_range_m" in selector:
        pos = obj.get("position") or ()
        if len(pos) < 3 or not _finite_number(pos[2]):
            return False
        zval = float(pos[2])
        zmin, zmax = selector["z_range_m"]
        if zval < zmin or zval > zmax:
            return False
    if "color" in selector:
        reported = ()
        if "color" in obj:
            value = obj.get("color")
            if isinstance(value, str):
                text = value.strip()
                reported = (text,) if text else ()
            elif isinstance(value, (list, tuple)):
                reported = tuple(item.strip() for item in value if isinstance(item, str) and item.strip())
        if not any(word in selector["color"] for word in reported):
            return False
    minimum = selector.get("min_confidence")
    if minimum is not None:
        confidence = _selector_confidence(obj, selector)
        if not _finite_number(confidence) or confidence < minimum:
            return False
    if "category" not in selector or obj.get("category") in selector["category"]:
        return True
    distribution = obj.get("categories") or {}
    return minimum is not None and any(
        _finite_number(distribution.get(label)) and distribution[label] > 0 and distribution[label] >= minimum
        for label in selector["category"]
    )

def support_matches(obj, supports, *, allow_inferred=False):
    """Return (support, evidence kind) pairs. A reported support takes precedence."""

    def stands_on_top(support):
        """The track's base rests on this support's top, not inside its volume."""
        size = support.get("sizeM") or support.get("extentM")
        position = support.get("position") or ()
        obj_pos = obj.get("position") or ()
        obj_size = obj.get("sizeM") or obj.get("extentM") or ()
        yaw = support.get("yawDeg")
        if (not size or len(size) < 3 or len(position) < 3 or len(obj_pos) < 3 or len(obj_size) < 3
                or not _finite_number(yaw)):
            return False
        if not all(_finite_number(number) for number in (*size[:3], *position[:3], *obj_pos[:3], obj_size[2])):
            return False
        angle = math.radians(yaw)
        dx, dy = obj_pos[0] - position[0], obj_pos[1] - position[1]
        lx = math.cos(angle) * dx + math.sin(angle) * dy
        ly = -math.sin(angle) * dx + math.cos(angle) * dy
        if abs(lx) > size[0] / 2 + 0.05 or abs(ly) > size[1] / 2 + 0.05:
            return False
        top = position[2] + size[2] / 2
        bottom = obj_pos[2] - obj_size[2] / 2
        return bottom >= top - 0.06 and obj_pos[2] <= top + 0.4

    eligible = [support for support in supports if support["id"] != obj["id"]]
    if obj.get("on") is not None:
        reported = [(support, "observed") for support in eligible if support["id"] == obj["on"]]
        if reported:
            return reported
        return [(support, "inferred") for support in eligible if stands_on_top(support)]
    if not allow_inferred or len(obj.get("position") or ()) < 3:
        return []
    x, y, z = obj["position"][:3]
    matches = []
    for support in eligible:
        size = support.get("sizeM") or _object_extent(support)
        position = support.get("position") or ()
        yaw = support.get("yawDeg")
        if not size or len(size) < 2 or len(position) < 3 or not _finite_number(yaw):
            continue
        sx, sy, sz = position[:3]
        angle = math.radians(yaw)
        dx, dy = x - sx, y - sy
        lx = math.cos(angle) * dx + math.sin(angle) * dy
        ly = -math.sin(angle) * dx + math.cos(angle) * dy
        if abs(lx) <= size[0] / 2 + 0.05 and abs(ly) <= size[1] / 2 + 0.05 and z >= sz - 0.02:
            matches.append((support, "inferred"))
    return matches

def _reference_points(summary, anchor, *, unique):
    if "xy" in anchor:
        return [(None, anchor["xy"])]
    resolved = _resolve_selector(summary, anchor, ())
    if unique or "order_by" in anchor:
        objects = [resolved["selected"]] if resolved["selected"] is not None else []
    else:
        objects = resolved["candidates"]
    return [(obj["id"], xy) for obj in objects if (xy := _object_xy(obj)) is not None]

def _order_value(obj, selector, points):
    order = selector["order_by"]
    if order in ("largest", "smallest"):
        size = _object_extent(obj)
        value = size[0] * size[1] if size else None
    elif order == "highest_confidence":
        value = _selector_confidence(obj, selector)
    elif order == "least_uncertain":
        value = obj.get("uncertaintyM")
    elif order in ("highest", "lowest"):
        position = obj.get("position") or ()
        value = position[2] if len(position) >= 3 else None
    else:
        xy = _object_xy(obj)
        if xy is None:
            return None
        if order in ("nearest", "farthest"):
            value = math.dist(xy, points[0][1]) if points else None
        else:
            value = xy[0]
    if not _finite_number(value):
        return None
    return -value if order in ("farthest", "largest", "rightmost", "highest", "highest_confidence") else value

def _resolve_selector(summary, selector, exclude):
    supports = None
    if "on" in selector:
        resolved = _resolve_selector(summary, selector["on"], ())
        supports = resolved["candidates"]
        if "order_by" in selector["on"]:
            supports = [resolved["selected"]] if resolved["selected"] is not None else []
    near = selector.get("near")
    points = _reference_points(summary, near["of"], unique=False) if near else []
    rows, matched_supports = [], {}
    for obj in summary["objects"]:
        if obj["id"] in exclude or obj.get("existence", 1.0) < 0.5 or not _matches_attributes(obj, selector):
            continue
        if near:
            xy = _object_xy(obj)
            if xy is None or not any(obj["id"] != anchor_id and math.dist(xy, p) <= near["radius_m"]
                                     for anchor_id, p in points):
                continue
        if supports is not None:
            relations = support_matches(obj, supports, allow_inferred=selector.get("on_evidence") == "allow_inferred")
            if not relations:
                continue
            matched_supports[obj["id"]] = relations
        rows.append(obj)
    selected = rows[0] if len(rows) == 1 else None
    if "order_by" in selector and len(rows) > 1:
        points = []
        if selector["order_by"] in ("nearest", "farthest"):
            if "of" in selector:
                points = _reference_points(summary, selector["of"], unique=True)
            else:
                me = summary.get("self") or {}
                if _finite_number(me.get("x")) and _finite_number(me.get("y")):
                    points = [(None, [me["x"], me["y"]])]
        rank = {obj["id"]: _order_value(obj, selector, points) for obj in rows}
        rows.sort(key=lambda obj: (rank[obj["id"]] is None, rank[obj["id"]]))
        if rank[rows[-1]["id"]] is not None and rank[rows[0]["id"]] != rank[rows[1]["id"]]:
            selected = rows[0]
    return {"candidates": rows, "selected": selected, "supports": matched_supports}

def resolve_selector(summary, selector, *, exclude=()):
    """Return all matches, a uniquely selected row when available, and matching support evidence."""
    return _resolve_selector(summary, validate_selector(selector), set(exclude))

def parameter_fields(value, path, *, required=(), optional=()):
    """Read an object or a JSON string encoding it and check its field names."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise SkillError(f"{path}: expected a JSON object ({exc.msg})") from None
    if not isinstance(value, dict):
        raise SkillError(f"{path}: expected an object")
    accepted = set(required) | set(optional)
    unexpected = value.keys() - accepted
    if unexpected:
        names = ", ".join(sorted(accepted))
        fields = ", ".join(sorted(map(repr, unexpected)))
        raise SkillError(f"{path}: unexpected field(s) {fields}; accepts {names}")
    missing = set(required) - value.keys()
    if missing:
        raise SkillError(f"{path}: missing required field(s) {', '.join(sorted(missing))}")
    return dict(value)

def _parameter_choice(value, path, choices):
    if value not in choices:
        raise SkillError(f"{path}: expected one of {', '.join(choices)}")
    return value

def _parameter_text(value, path):
    if not isinstance(value, str) or not value.strip():
        raise SkillError(f"{path}: expected a non-empty string")
    return value

def _parameter_strings(value, path, *, single=False):
    if single and isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or (single and not value):
        expected = "a string or a non-empty list of strings" if single else "a list of strings"
        raise SkillError(f"{path}: expected {expected}")
    return [_parameter_text(item, f"{path}[{i}]") for i, item in enumerate(value)]

def _finite_number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False

def _parameter_number(value, path, *, minimum=None, maximum=None):
    if not _finite_number(value):
        raise SkillError(f"{path}: expected a finite number")
    if minimum is not None and value < minimum:
        raise SkillError(f"{path}: expected a number at least {minimum}")
    if maximum is not None and value > maximum:
        raise SkillError(f"{path}: expected a number at most {maximum}")
    return float(value)

def _parameter_xy(value, path):
    if not isinstance(value, list) or len(value) != 2:
        raise SkillError(f"{path}: expected [x, y] in metres")
    return [_parameter_number(item, f"{path}[{i}]") for i, item in enumerate(value)]

def _validate_point(value, path):
    point = parameter_fields(value, path, required=("frame", "xy"))
    _parameter_choice(point["frame"], f"{path}.frame", ("map",))
    point["xy"] = _parameter_xy(point["xy"], f"{path}.xy")
    return point

def validate_constraints(value, path="constraints"):
    """Validate motion limits and supply scene-neutral defaults."""
    out = {
        "clearance_m": 0.0, "edge_clearance_m": 0.0, "approach_side": "auto",
        "keep_upright": False, "max_retries": 0, "time_budget_s": None,
    }
    out.update(parameter_fields(value, path, optional=out))
    for key in ("clearance_m", "edge_clearance_m"):
        out[key] = _parameter_number(out[key], f"{path}.{key}", minimum=0)
    _parameter_choice(out["approach_side"], f"{path}.approach_side",
                      ("auto", "front", "back", "left", "right"))
    if type(out["keep_upright"]) is not bool:
        raise SkillError(f"{path}.keep_upright: expected a boolean")
    if type(out["max_retries"]) is not int or out["max_retries"] < 0:
        raise SkillError(f"{path}.max_retries: expected a non-negative integer")
    if out["time_budget_s"] is not None:
        out["time_budget_s"] = _parameter_number(out["time_budget_s"], f"{path}.time_budget_s")
        if out["time_budget_s"] <= 0:
            raise SkillError(f"{path}.time_budget_s: expected a positive duration in seconds or null")
    return out

async def _await_running(ego):
    """Wait for a motion the robot is still running (a look the agent started whose tool call
    returned before it ended): a new motion is refused until it ends."""
    current = (await ego.summary()).get("currentSkill") or {}
    if current.get("state") == "running" and current.get("id"):
        ego.log(f"waiting for the running {current.get('skill')} ({current['id']}) to end")
        job = current
        for _ in range(12):
            job = await ego.job(job["id"], 300.0)
            if job.get("state") != "running":
                break
        return job
    return None

async def _explore(ego):
    """Look around in place and wait for the look to end: with robot-side segmentation a look
    takes many minutes of wall time, longer than one explore wait. A look already running (the
    agent's own) is waited for instead of starting another."""
    job = await _await_running(ego)
    if job is not None and job.get("skill") == "look_around":
        return job
    job = await ego.explore(wait_s=1800.0)
    for _ in range(12):
        if job.get("state") != "running":
            break
        job = await ego.job(job["id"], 300.0)
    return job

async def _sleep(ego, seconds):
    """Let world time pass; a clock wait that times out while a slow keyframe holds the world is
    not a failure of the skill (the world simply has not moved on yet)."""
    try:
        await ego.sleep(seconds)
    except Exception as exc:  # noqa: BLE001 - advisory wait
        ego.log(f"sleep {seconds} s cut short: {str(exc)[:100]}")

async def _observe(ego):
    """Take a fresh look; a look that times out on a slow segmenter is skipped, since the
    keyframe taken on coming to rest already shows the same view."""
    try:
        await ego.observe()
    except Exception as exc:  # noqa: BLE001 - advisory: the Ego state is refreshed by keyframes anyway
        ego.log(f"observe skipped: {str(exc)[:100]}")

async def _finish(ego, receipt):
    job = await ego.run(receipt, wait_s=600.0)
    for _ in range(6):
        if job.get("state") != "running":
            break
        job = await ego.job(job["id"], 300.0)
    return job

def scene_unobserved(summary, selector):
    """A miss needs one survey unless an id is already absent from a sighted snapshot."""
    if isinstance(selector, dict) and "id" in selector:
        for obj in summary.get("objects") or ():
            if not isinstance(obj, dict) or obj.get("existence", 1.0) < 0.5:
                continue
            if _finite_number(obj.get("lastSeenAgoS")):
                return False
    return True

def noted(status, detail, candidates=()):
    """Add, for a choice, the measurement that separates the rows.

    The next-step sentence is added once by make_result, as the first sentence.
    """
    text = "" if detail is None else str(detail).strip()
    rows = [row for row in candidates if isinstance(row, dict) and row.get("id")]
    if status == "ambiguous" and rows:
        places = []
        for row in rows:
            pos = row.get("position") or ()
            if len(pos) >= 2 and _finite_number(pos[0]) and _finite_number(pos[1]):
                places.append((pos[0], pos[1]))
            else:
                places.append(None)
        same = len(places) > 1 and len(set(places)) == 1
        bits = []
        for row, place in zip(rows, places):
            label = f"{row['id']} {row.get('category') or 'track'}"
            if place is not None:
                label += f" at {place[0]:.3f}, {place[1]:.3f}"
            if same:
                size = row.get("extentM") or row.get("sizeM") or ()
                if size and _finite_number(size[0]):
                    label += f" size {size[0]:.3f}"
            bits.append(label)
        listing = "; ".join(bits)
        if listing and listing not in text:
            text = f"{text} Candidates: {listing}.".strip()
    return text or "No further detail."

async def resolve_observed(ego, selector, *, exclude=(), summary=None, survey=True,
                           prelude=False, omit_held=False, also=(), color_fast_fail=False):
    """Resolve a selector. One survey covers this selector and any companions in also.

    A miss on an unobserved scene looks around once, visits room stops while a named support is
    still absent, then looks closer at each support a nested selector names whose object is not
    tracked yet. A track already tracked on a different support does not start another search.
    """
    selector = validate_selector(selector)
    group = [selector, *[validate_selector(item) for item in also]]
    flags = {"explored": False, "surveyed": False, "looked": False}

    def blocked(snapshot):
        held = (snapshot.get("self") or {}).get("holding")
        skip = set(exclude)
        if omit_held and held is not None:
            skip.add(held)
        return skip

    def snap_one(snapshot, sel):
        skip = blocked(snapshot)
        matches = resolve_selector(snapshot, sel, exclude=skip)
        support = resolve_selector(snapshot, sel["on"], exclude=skip) if "on" in sel else None
        return matches, support

    def snap(snapshot):
        return snap_one(snapshot, selector)

    def search_needed(snapshot):
        """Selectors that still need a look: the track is untracked, or its support is absent."""
        needed = []
        for sel in group:
            matched, sup = snap_one(snapshot, sel)
            if matched["candidates"] or not scene_unobserved(snapshot, sel):
                continue
            bare = {key: value for key, value in sel.items() if key not in ("on", "on_evidence")}
            known = bool(bare) and bool(resolve_selector(snapshot, bare, exclude=blocked(snapshot))["candidates"])
            support_known = sup is not None and bool(sup["candidates"])
            if known and ("on" not in sel or support_known):
                continue
            needed.append(sel)
        return needed

    def room_needed(snapshot):
        skip = blocked(snapshot)
        for sel in search_needed(snapshot):
            _matched, sup = snap_one(snapshot, sel)
            if sup is not None and sup["candidates"]:
                continue
            # If selector has a resolved track `near` anchor, look near that anchor rather than touring room corners.
            near = sel.get("near")
            if isinstance(near, dict) and near.get("of"):
                if any(aid for aid, _ in _reference_points(snapshot, near["of"], unique=False)):
                    continue
            # Suppress room tour on color miss when uncolored candidates exist, or on auto locate_object fast-fail.
            if "color" in sel:
                no_color = {k: v for k, v in sel.items() if k != "color"}
                if no_color:
                    alt_rows = resolve_selector(snapshot, no_color, exclude=skip)["candidates"]
                    if (color_fast_fail and not prelude and alt_rows) or any(not row.get("color") for row in alt_rows):
                        continue
            return True
        return False

    async def look_around():
        current = (await ego.summary()).get("currentSkill") or {}
        job = None
        if current.get("state") == "running" and current.get("id"):
            ego.log(f"waiting for the running {current.get('skill')} ({current['id']}) to end")
            job = current
            for _ in range(12):
                job = await ego.job(job["id"], 300.0)
                if job.get("state") != "running":
                    break
            if job.get("skill") == "look_around":
                return
        job = await ego.explore(wait_s=1800.0)
        for _ in range(12):
            if not isinstance(job, dict) or job.get("state") != "running":
                break
            job = await ego.job(job["id"], 300.0)

    def room(objects, me):
        walls = [obj for obj in objects if obj.get("category") == "wall" and obj.get("position")]
        pts = [obj["position"][:2] for obj in (walls if len(walls) >= 2 else objects) if obj.get("position")]
        pts.append([me["x"], me["y"]])
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        return min(xs), max(xs), min(ys), max(ys)

    def stops(snapshot, visited):
        me = snapshot["self"]
        x0, x1, y0, y1 = room(snapshot["objects"], me)
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        hx, hy = (x1 - x0) / 2, (y1 - y0) / 2
        pts = [(cx, cy)] + [(cx + sx * 0.5 * hx, cy + sy * 0.5 * hy) for sx in (-1, 1) for sy in (-1, 1)]
        pts = [p for p in pts if all(math.dist(p, v) > 1.2 for v in visited)]
        out, here = [], (me["x"], me["y"])
        while pts:
            nxt = min(pts, key=lambda p: math.dist(p, here))
            out.append(nxt)
            pts.remove(nxt)
            here = nxt
        return out

    def nav_clean(receipt):
        if not receipt.get("withinRiskLimit"):
            return False
        if float(receipt.get("risk") or 0.0) > 0.05:
            return False
        issues = receipt.get("issues") or ()
        return not any("passes within" in str(item).lower() for item in issues)

    def stop_clear(snapshot, gx, gy, margin=0.52):
        held = (snapshot.get("self") or {}).get("holding")
        for obj in snapshot.get("objects") or ():
            if not isinstance(obj, dict) or obj.get("existence", 1.0) < 0.5:
                continue
            if obj.get("id") == held or obj.get("on") is not None:
                continue
            pos = obj.get("position") or ()
            if len(pos) < 2 or not (_finite_number(pos[0]) and _finite_number(pos[1])):
                continue
            oz = float(pos[2]) if len(pos) >= 3 and _finite_number(pos[2]) else 0.0
            if oz > 1.80:
                continue
            size = _object_extent(obj) or ()
            sx = float(size[0]) if len(size) >= 1 and _finite_number(size[0]) else 0.24
            sy = float(size[1]) if len(size) >= 2 and _finite_number(size[1]) else 0.24
            sz = float(size[2]) if len(size) >= 3 and _finite_number(size[2]) else 0.50
            cat = obj.get("category")
            is_shell = (cat in ("floor", "ceiling", "room")
                        or (cat == "wall" and max(sx, sy) >= 3.0)
                        or (max(sx, sy) >= 4.0 and sz <= 0.15))
            if is_shell:
                continue
            hx, hy = sx / 2.0, sy / 2.0
            if max(hx, hy) < 0.18 and not (0.85 <= oz <= 1.65):
                continue
            yaw_o = math.radians(float(obj.get("yawDeg") or 0.0)) if _finite_number(obj.get("yawDeg")) else 0.0
            dx_o, dy_o = gx - float(pos[0]), gy - float(pos[1])
            c_o, s_o = math.cos(yaw_o), math.sin(yaw_o)
            lx = abs(dx_o * c_o + dy_o * s_o)
            ly = abs(-dx_o * s_o + dy_o * c_o)
            if math.hypot(max(0.0, lx - hx), max(0.0, ly - hy)) < margin:
                return False
        return True

    def path_clear(snapshot, receipt, margin=0.40):
        pts = (receipt.get("plan") or {}).get("path") or ()
        for pt in pts:
            if isinstance(pt, (list, tuple)) and len(pt) >= 2 and _finite_number(pt[0]) and _finite_number(pt[1]):
                if not stop_clear(snapshot, float(pt[0]), float(pt[1]), margin=margin):
                    return False
        return True

    async def go(x, y, yaw):
        snap_now = await ego.summary()
        me_now = snap_now.get("self") or {}
        mx_now = float(me_now["x"]) if _finite_number(me_now.get("x")) else None
        my_now = float(me_now["y"]) if _finite_number(me_now.get("y")) else None
        offsets = ((0.0, 0.0), (0.4, 0.0), (-0.4, 0.0), (0.0, 0.4), (0.0, -0.4),
                   (0.8, 0.0), (-0.8, 0.0), (0.0, 0.8), (0.0, -0.8),
                   (0.9, 0.9), (-0.9, 0.9), (0.9, -0.9), (-0.9, -0.9),
                   (1.4, 0.0), (-1.4, 0.0), (0.0, 1.4), (0.0, -1.4))
        use_move_base = True
        for dx, dy in offsets:
            gx, gy = x + dx, y + dy
            if not stop_clear(snap_now, gx, gy):
                continue
            if (mx_now is not None and my_now is not None
                    and math.hypot(gx - mx_now, gy - my_now) <= 0.22
                    and not stop_clear(snap_now, mx_now, my_now, margin=0.40)):
                continue
            if use_move_base:
                try:
                    res = await ego.call(
                        "move_base", xy=[round(gx, 3), round(gy, 3)],
                        yaw_rad=round(yaw, 4), pos_tol_m=0.22, yaw_tol_deg=45.0,
                        attempts=1, strict_clearance=True,
                    )
                    if isinstance(res, dict) and res.get("status") == "complete":
                        after = await ego.summary()
                        me_a = after.get("self") or {}
                        if (_finite_number(me_a.get("x")) and _finite_number(me_a.get("y"))
                                and stop_clear(after, float(me_a["x"]), float(me_a["y"]), margin=0.38)):
                            return True
                    continue
                except SkillError as exc:
                    if "unknown skill" not in str(exc):
                        ego.log(f"survey move_base refused: {str(exc)[:120]}")
                        continue
                    use_move_base = False
            receipt = await ego.predict("navigate", x=gx, y=gy, yaw=yaw)
            if not nav_clean(receipt) or not path_clear(snap_now, receipt):
                continue
            try:
                job = await ego.run(receipt, wait_s=600.0)
                for _ in range(6):
                    if job.get("state") != "running":
                        break
                    job = await ego.job(job["id"], 300.0)
            except SkillError as exc:
                ego.log(f"survey navigate refused: {str(exc)[:120]}")
                continue
            if job.get("state") == "succeeded":
                return True
        return False

    async def pause(seconds):
        try:
            await ego.sleep(seconds)
        except Exception as exc:  # noqa: BLE001 - advisory wait
            ego.log(f"sleep {seconds} s cut short: {str(exc)[:100]}")

    async def fresh():
        try:
            await ego.observe()
        except Exception as exc:  # noqa: BLE001 - the latest keyframe still refreshed Ego
            ego.log(f"observe skipped: {str(exc)[:100]}")

    async def standalone(target, distance):
        snapshot = await ego.summary()
        obj = resolve_selector(snapshot, {"id": target})["selected"]
        if obj is None or _object_xy(obj) is None:
            raise SkillError(f"view_object: {target} has no current Ego map position")
        size = _object_extent(obj)
        if size and min(size[:2]) >= 0.4:
            distance = max(distance, 0.55 + min(size[:2]) / 2)
        me = snapshot["self"]
        tx, ty = obj["position"][:2]
        base = math.atan2(me["y"] - ty, me["x"] - tx)
        last = None
        for scale in (1.0, 1.25):
            for off in (0.0, 0.5, -0.5, 1.0, -1.0, 1.6, -1.6, 2.4, -2.4):
                ang = base + off
                x, y = tx + scale * distance * math.cos(ang), ty + scale * distance * math.sin(ang)
                receipt = await ego.predict("navigate", x=x, y=y, yaw=math.atan2(ty - y, tx - x))
                last = receipt
                if not nav_clean(receipt):
                    continue
                try:
                    job = await ego.run(receipt, wait_s=600.0)
                    for _ in range(6):
                        if job.get("state") != "running":
                            break
                        job = await ego.job(job["id"], 300.0)
                except SkillError as exc:
                    ego.log(f"view_object: navigate refused: {str(exc)[:120]}")
                    continue
                if job.get("state") != "succeeded":
                    ego.log(f"view_object: navigate {job.get('state')}: {str(job.get('message'))[:120]}")
                    continue
                await pause(1.5)
                await fresh()
                return
        issues = (last or {}).get("issues", [])[:2]
        ego.log(f"view_object: no reachable viewpoint of {target}: {issues}")
        await fresh()

    async def closer(support_id):
        try:
            await ego.call("view_object", target={"id": support_id}, distance_m=1.1, scan="approach")
        except SkillError as exc:
            if "unknown skill" not in str(exc):
                raise
            await standalone(support_id, 1.1)

    if prelude:
        await look_around()
        flags["explored"] = True
        summary = None
    if summary is None:
        summary = await ego.summary()
    matches, support = snap(summary)
    if not survey or not search_needed(summary):
        return summary, matches, support, flags
    if not flags["explored"]:
        ego.log("no current match, looking around")
        await look_around()
        flags["explored"] = True
        summary = await ego.summary()
        matches, support = snap(summary)
    if room_needed(summary):
        me = summary["self"]
        for x, y in stops(summary, [(me["x"], me["y"])])[:2]:
            if not room_needed(summary):
                break
            ego.log(f"no match here, surveying from ({x:.2f}, {y:.2f})")
            if not await go(x, y, math.atan2(y - me["y"], x - me["x"])):
                continue
            await look_around()
            flags["surveyed"] = True
            summary = await ego.summary()
            matches, support = snap(summary)
    viewed = set()
    for _ in range(8):
        pending = search_needed(summary)
        if not pending:
            break
        target = None
        for sel in pending:
            if "on" in sel:
                _matched, sup = snap_one(summary, sel)
                if sup is not None:
                    for cand in sup["candidates"]:
                        if cand.get("id") not in viewed and cand.get("position"):
                            target = cand["id"]
                            break
            if target is None and isinstance(sel.get("near"), dict) and sel["near"].get("of"):
                for anchor_id, _pt in _reference_points(summary, sel["near"]["of"], unique=False):
                    if anchor_id and anchor_id not in viewed:
                        target = anchor_id
                        break
            if target is None and "color" in sel:
                no_color = {k: v for k, v in sel.items() if k != "color"}
                if no_color:
                    for cand in resolve_selector(summary, no_color, exclude=blocked(summary))["candidates"]:
                        if cand.get("id") in viewed or not cand.get("position") or cand.get("color"):
                            continue
                        # Skip thin vertical ungrounded barrier slices (high aspect ratio) while keeping real small items.
                        cpos = cand.get("position") or ()
                        csz = _object_extent(cand) or ()
                        cz = float(cpos[2]) if len(cpos) >= 3 and _finite_number(cpos[2]) else 0.0
                        if (cand.get("on") is None and 0.85 <= cz <= 1.65
                                and len(csz) >= 3 and all(_finite_number(v) for v in csz[:3])):
                            cmin = min(float(csz[0]), float(csz[1]))
                            cmax = max(float(csz[0]), float(csz[1]))
                            cz_ext = float(csz[2])
                            if cmin <= 0.08 and cmax >= 2.0 * max(cmin, 1e-4) and cz_ext >= 0.10:
                                continue
                        target = cand["id"]
                        break
            if target is not None:
                break
        if target is None:
            break
        viewed.add(target)
        ego.log(f"looking closer at {target}")
        await closer(target)
        flags["looked"] = True
        summary = await ego.summary()
        matches, support = snap(summary)
    return summary, matches, support, flags

def transport_held(summary):
    """The held track id, None when the hand is empty, or unknown when the pose is missing."""
    self = summary.get("self")
    if not isinstance(self, dict) or "holding" not in self:
        return "unknown"
    return self.get("holding")

def transport_wrap(angle):
    return math.atan2(math.sin(angle), math.cos(angle))

async def transport_sleep(ego, seconds, advisory=True):
    """Let world time pass. An advisory wait that times out is not a skill failure."""
    if not advisory:
        await ego.sleep(seconds)
        return
    try:
        await ego.sleep(seconds)
    except Exception as exc:  # noqa: BLE001 - advisory wait
        ego.log(f"sleep {seconds} s cut short: {str(exc)[:100]}")

async def transport_observe(ego, advisory=True):
    """Take a fresh look. An advisory look that times out is skipped."""
    if not advisory:
        await ego.observe()
        return
    try:
        await ego.observe()
    except Exception as exc:  # noqa: BLE001 - the state is refreshed by keyframes anyway
        ego.log(f"observe skipped: {str(exc)[:100]}")

async def transport_finish(ego, receipt, wait, polls, job_wait):
    """Run a receipt and poll while it is still running."""
    job = await ego.run(receipt, wait_s=wait)
    for _ in range(polls):
        if job.get("state") != "running":
            break
        job = await ego.job(job["id"], job_wait)
    return job

def transport_box_store():
    """Largest support box seen by the clearance scan, keyed by track id."""
    try:
        store = transport_box_store.values
    except AttributeError:
        transport_box_store.values = store = {}
    return store

def transport_support_boxes(objects, exclude_ids=()):
    """Floor-standing non-wall obstacles (tables, barriers, dividers) and partial-height tabletops."""
    skip = set(exclude_ids or ())
    boxes = []
    for obj in objects:
        oid = obj.get("id")
        if oid in skip:
            continue
        size = obj.get("sizeM") or obj.get("extentM")
        pos = obj.get("position")
        if not size or not pos or len(size) < 3 or len(pos) < 3:
            continue
        sx, sy, sz = float(size[0]), float(size[1]), float(size[2])
        pz = float(pos[2])
        cat = obj.get("category")
        affs = set(obj.get("affordances") or ())
        # Skip room shell tracks (floor/ceiling/room and outer walls >= 3.0 m) while keeping interior barriers/dividers.
        is_shell = (cat in ("floor", "ceiling", "room")
                    or (cat == "wall" and max(sx, sy) >= 3.0)
                    or (max(sx, sy) >= 3.0 and min(sx, sy) <= 0.25 and sz >= 1.2)
                    or (max(sx, sy) >= 4.0 and sz <= 0.15))
        if is_shell:
            continue
        min_w = 0.20 if "graspable" not in affs else 0.35
        floor_obstacle = (pz - sz / 2.0 <= 0.15) and (sz >= 0.35) and (max(sx, sy) >= min_w)
        partial_top = max(sx, sy) >= 0.50 and min(sx, sy) >= 0.35 and 0.30 <= pz <= 1.15 and sz >= 0.03
        if floor_obstacle or partial_top:
            boxes.append((oid, float(pos[0]), float(pos[1]), math.radians(float(obj.get("yawDeg") or 0.0)),
                          sx / 2.0, sy / 2.0))
    # Unsupported elevated fragments inside robot height band indicate ungrounded upper slices of tall barriers.
    base_boxes = list(boxes)
    for obj in objects:
        if obj.get("on") is not None or obj.get("existence", 1.0) < 0.5:
            continue
        oid = obj.get("id")
        if oid in skip or any(b[0] == oid for b in base_boxes):
            continue
        size = obj.get("sizeM") or obj.get("extentM")
        pos = obj.get("position")
        if not size or not pos or len(size) < 3 or len(pos) < 3:
            continue
        sx, sy, sz = float(size[0]), float(size[1]), float(size[2])
        pz = float(pos[2])
        bot_z = pz - sz / 2.0
        cat = obj.get("category")
        if cat in ("floor", "ceiling", "room") or max(sx, sy) >= 3.0:
            continue
        if 0.85 <= pz <= 1.85 and 0.45 <= bot_z <= 1.65 and max(sx, sy) >= 0.08:
            if all(transport_gap(b, float(pos[0]), float(pos[1])) > 0.05 for b in base_boxes):
                boxes.append((oid, float(pos[0]), float(pos[1]), math.radians(float(obj.get("yawDeg") or 0.0)),
                              max(sx / 2.0, 0.05), max(sy / 2.0, 0.05)))
    return boxes

def transport_remember_boxes(objects, exclude_ids=()):
    """Keep, per track id, the largest box seen (a split track shrinks the box it is left with)."""
    skip = set(exclude_ids or ())
    store = transport_box_store()
    for box in transport_support_boxes(objects, exclude_ids=skip):
        old = store.get(box[0])
        if old is None or box[4] * box[5] >= old[4] * old[5]:
            store[box[0]] = box
    return [box for box in store.values() if box[0] not in skip]

def transport_gap(box, x, y):
    """Distance from (x, y) to a yaw-oriented box (0 inside)."""
    _, cx, cy, yaw, hx, hy = box
    c, s = math.cos(-yaw), math.sin(-yaw)
    lx, ly = c * (x - cx) - s * (y - cy), s * (x - cx) + c * (y - cy)
    return math.hypot(max(abs(lx) - hx, 0.0), max(abs(ly) - hy, 0.0))

def transport_clear_of(boxes, x, y, margin):
    return all(transport_gap(box, x, y) >= margin for box in boxes)

def transport_path_clearance(path, boxes, step=0.05):
    """Minimum clearance along a 2D polyline to oriented obstacle boxes: (min_gap, worst_pt, worst_box)."""
    if not path or not boxes:
        return math.inf, None, None
    pts = [(float(p[0]), float(p[1])) for p in path if isinstance(p, (list, tuple)) and len(p) >= 2]
    if not pts:
        return math.inf, None, None
    p0 = pts[0]
    start_gaps = {box[0]: transport_gap(box, p0[0], p0[1]) for box in boxes}
    samples = [p0]
    for i in range(len(pts) - 1):
        ax, ay = pts[i]
        bx, by = pts[i + 1]
        seg = math.hypot(bx - ax, by - ay)
        n = max(1, int(math.ceil(seg / max(0.02, float(step)))))
        for k in range(1, n + 1):
            t = k / n
            samples.append((ax + (bx - ax) * t, ay + (by - ay) * t))
    min_gap = math.inf
    worst_pt = None
    worst_box = None
    for x, y in samples:
        near_start = len(pts) > 1 and math.hypot(x - p0[0], y - p0[1]) <= 0.15
        for box in boxes:
            g = transport_gap(box, x, y)
            if near_start and start_gaps[box[0]] <= g + 0.01:
                continue
            if g < min_gap:
                min_gap = g
                worst_pt = (x, y)
                worst_box = box
    return min_gap, worst_pt, worst_box

async def transport_view_approach(ego, summary, obj, distance, side=None, absolute=False):
    """Face a track while keeping safe clearance from furniture and barriers (two-pass low-risk gating)."""
    distance = 1.0 if distance is None else float(distance)
    size = obj.get("extentM") or obj.get("sizeM") or [0.0, 0.0]
    if size and min(size[:2]) >= 0.4:
        distance = max(distance, 0.55 + min(size[:2]) / 2.0)
    me = summary["self"]
    tx, ty = obj["position"][:2]
    base = math.atan2(me["y"] - ty, me["x"] - tx)
    headings = (0.0, 0.5, -0.5, 1.0, -1.0, 1.6, -1.6, 2.4, -2.4, math.pi)
    if absolute and side is not None:
        base = float(side)
        offsets = (0.0, 0.12, -0.12, 0.25, -0.25, 0.5, -0.5, 1.0, -1.0, 1.6, -1.6, 2.4, -2.4, math.pi)
    else:
        offsets = headings if side is None else (float(side),) + headings
    held_cur = transport_held(summary)
    skip_ids = {obj["id"]}
    if held_cur not in (None, "unknown"):
        skip_ids.add(held_cur)
    boxes = transport_remember_boxes(summary.get("objects") or (), exclude_ids=skip_ids)
    sup_id = obj.get("on")
    sup_row = None
    if sup_id:
        sup_row = next((item for item in (summary.get("objects") or ()) if item.get("id") == sup_id), None)
        if all(box[0] != sup_id for box in boxes):
            sup_sz = (sup_row or {}).get("sizeM") or (sup_row or {}).get("extentM")
            sup_pos = (sup_row or {}).get("position")
            if sup_row and sup_sz and sup_pos and len(sup_sz) >= 2 and max(float(sup_sz[0]), float(sup_sz[1])) >= 0.35:
                boxes.append((sup_id, float(sup_pos[0]), float(sup_pos[1]),
                              math.radians(float(sup_row.get("yawDeg") or 0.0)),
                              float(sup_sz[0]) / 2.0, float(sup_sz[1]) / 2.0))
    strict_m, relax_m, path_m = 0.48, 0.45, 0.44
    sup_sz_chk = (sup_row or {}).get("sizeM") or (sup_row or {}).get("extentM") or ()
    obj_sz_chk = obj.get("sizeM") or obj.get("extentM") or ()
    unc_max = max(float(obj.get("uncertaintyM") or 0.0), float((sup_row or {}).get("uncertaintyM") or 0.0))
    big_uncertain_sup = (
        (sup_row and len(sup_sz_chk) >= 2 and max(float(sup_sz_chk[0]), float(sup_sz_chk[1])) >= 0.60)
        or (len(obj_sz_chk) >= 2 and max(float(obj_sz_chk[0]), float(obj_sz_chk[1])) >= 0.60)
    )
    if big_uncertain_sup and unc_max >= 0.03:
        strict_m, relax_m, path_m = 0.68, 0.58, 0.54
        distance = max(distance, 1.15)
    spots = []
    if absolute and side is not None:
        # Preserve the requested ray by backing out in distance before deviating off-axis.
        for off in offsets:
            ang = base + off
            for scale in (1.0, 1.2, 1.4, 1.7, 2.0):
                spots.append((tx + scale * distance * math.cos(ang), ty + scale * distance * math.sin(ang)))
    else:
        for scale in (1.0, 1.3, 1.65, 2.0):
            for off in offsets:
                ang = base + off
                spots.append((tx + scale * distance * math.cos(ang), ty + scale * distance * math.sin(ang)))
    clear_strict = [spot for spot in spots if transport_clear_of(boxes, *spot, strict_m)] if boxes else list(spots)
    clear_relaxed = [spot for spot in spots if transport_clear_of(boxes, *spot, relax_m)] if boxes else list(spots)
    deferred = []
    last = None
    # Pass 1: strict clearance + low-risk paths (rejects obstacle-grazing risk >= 0.2).
    for x, y in clear_strict:
        receipt = await ego.predict("navigate", x=x, y=y, yaw=math.atan2(ty - y, tx - x))
        last = receipt
        if not receipt.get("withinRiskLimit"):
            continue
        issues_text = " ".join(str(item) for item in (receipt.get("issues") or ()))
        risk_val = float(receipt.get("risk") or 0.0)
        p_gap, _, _ = transport_path_clearance((receipt.get("plan") or {}).get("path") or [], boxes)
        if risk_val > 0.05 or "passes within" in issues_text or p_gap < path_m:
            deferred.append((x, y, receipt))
            continue
        try:
            job = await transport_finish(ego, receipt, 600.0, 6, 300.0)
        except SkillError as exc:
            ego.log(f"view: navigate refused: {str(exc)[:120]}")
            continue
        if job.get("state") != "succeeded":
            ego.log(f"view: navigate {job.get('state')}: {str(job.get('message'))[:120]}")
            continue
        await transport_sleep(ego, 1.5)
        await transport_observe(ego)
        return {"navigated": True, "at": [round(x, 3), round(y, 3)], "target": obj["id"]}
    # Pass 2: allow moderate risk on verified clear paths (departure-forgiving p2_gap >= floor, never deadlocking docked departures).
    p2_floor = max(0.40, path_m - 0.04)
    tried_strict = set(clear_strict)
    pass2 = [(x, y, rcpt) for x, y, rcpt in deferred] + [
        (x, y, None) for x, y in clear_relaxed if (x, y) not in tried_strict
    ]
    moved_failed = False
    for x, y, receipt in pass2:
        if receipt is None or moved_failed:
            if moved_failed:
                snap_now = await ego.summary()
                boxes = transport_remember_boxes(snap_now.get("objects") or (), exclude_ids=skip_ids)
            receipt = await ego.predict("navigate", x=x, y=y, yaw=math.atan2(ty - y, tx - x))
            last = receipt
            if not receipt.get("withinRiskLimit"):
                continue
        p2_gap, _, _ = transport_path_clearance((receipt.get("plan") or {}).get("path") or [], boxes)
        if p2_gap < p2_floor:
            continue
        try:
            job = await transport_finish(ego, receipt, 600.0, 6, 300.0)
        except SkillError as exc:
            ego.log(f"view: navigate refused: {str(exc)[:120]}")
            moved_failed = True
            continue
        if job.get("state") != "succeeded":
            ego.log(f"view: navigate {job.get('state')}: {str(job.get('message'))[:120]}")
            moved_failed = True
            continue
        await transport_sleep(ego, 1.5)
        await transport_observe(ego)
        return {"navigated": True, "at": [round(x, 3), round(y, 3)], "target": obj["id"]}
    issues = (last or {}).get("issues", [])[:2]
    ego.log(f"view: no clear reachable viewpoint of {obj['id']}: {issues}")
    await transport_observe(ego)
    return {"navigated": False, "target": obj["id"], "issues": issues}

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

async def run(ego, params) -> dict:
    """Tilt or pour a held (or selected) container over a support surface."""
    return await transport_tilt_container_run(ego, params)
