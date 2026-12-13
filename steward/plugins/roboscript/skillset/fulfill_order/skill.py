"""Transport recipe skill. Shared helpers are inlined from skill_src."""
import json
import math

from steward_roboscript.skills.api import SkillError

NAME = "fulfill_order"
LAYER = "recipe"
DESCRIPTION = (
    "Execute a multi-step ordered pick-and-place fulfillment sequence strictly one step at a time, with optional "
    "frontage scanning of a multi-bay structure beforehand, per-step approach and release heading control, "
    "completion verification between steps, and optional return navigation afterwards. "
    "One call: {\"steps\": [{\"object\": {\"id\": \"e:4\"}, \"destination\": {\"id\": \"e:1\"}}]}."
)
PARAMS = {
    "steps": "Required non-empty list of ordered transfer step dicts (each with object, destination, and optional fit, offset, placement, yaw_deg, face_toward, feature_axis, approach_yaw_deg, approach_tol_deg, keep_contents, attempts).",
    "scan_structure": "Optional structure selector or {around: selector, mode?: 'frontage'|'ring', count?: int, distance_m?: float} to scan before starting steps.",
    "return_to": "Optional [x, y] or {xy: [x, y], yaw_deg?: float, pos_tol_m?: float} to navigate to after all steps complete.",
    "attempts": "Optional default attempts per transfer step. Omit for 3.",
    "remaining": "Optional list returned by a prior partial fulfill_order call; pass unchanged to resume.",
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

def transport_attempts(value, path, default):
    if value is None:
        return default
    if type(value) is not int or value < 1:
        raise SkillError(f"{path}: expected a positive integer")
    return value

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

async def run(ego, params):
    return await transport_fulfill_order_run(ego, params)
