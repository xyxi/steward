"""Viewing recipe skill. Shared helpers are inlined from skill_src."""
import json
import math

from steward_roboscript.skills.api import SkillError

NAME = "patrol_stations"
LAYER = "recipe"
DESCRIPTION = (
    "Visit and visually inspect an ordered sequence of stations while maintaining wide clearance from supports "
    "and barriers, automatically routing around dividers, pausing to observe each station, and reporting freshly "
    "visible items resting on each station. "
    "One call: {\"stations\": [{\"station\": {\"id\": \"e:2\"}}, {\"station\": {\"id\": \"e:5\"}}], \"standoff_m\": 1.35}."
)
PARAMS = {
    "stations": "Required non-empty list of station selectors, map points, or {station: selector_or_point, target?: selector, standoff_m?: float} entries in inspection order.",
    "standoff_m": "Optional radial standoff distance in metres (0.65..2.6). Omit for 1.35.",
    "clearance_m": "Optional minimum clearance in metres from supports and barriers (0.45..1.5). Omit for 0.72.",
    "clear_of": "Optional list of extra obstacle selectors to keep clear of during transit and inspection.",
    "dwell_s": "Optional dwell seconds at each station before observing (0..5). Omit for 1.0.",
    "attempts": "Optional navigation attempts per station. Omit for 3.",
    "remaining": "Optional list returned by a prior partial patrol_stations call; pass unchanged to resume.",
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

def _patrol_parse_station(raw, path):
    """Parse one station entry: selector, bare [x, y], map point, or {station, target?, standoff_m?}."""
    if isinstance(raw, str):
        raw = transport_load_object(raw, path)
    if isinstance(raw, str):
        return {"station": transport_selector(raw, path), "target": None, "standoff_m": None}
    if isinstance(raw, (list, tuple)):
        xy = _parameter_xy(list(raw), path)
        return {"station": {"frame": "map", "xy": xy}, "target": None, "standoff_m": None}
    if not isinstance(raw, dict):
        raise SkillError(f"{path}: expected a selector, [x, y], or station object")
    if "station" in raw:
        spec = parameter_fields(raw, path, required=("station",), optional=("target", "standoff_m"))
        st = spec["station"]
        if isinstance(st, (list, tuple)):
            station = {"frame": "map", "xy": _parameter_xy(list(st), f"{path}.station")}
        elif isinstance(st, dict) and ("xy" in st or "frame" in st):
            station = _validate_point(st, f"{path}.station")
        else:
            station = transport_selector(st, f"{path}.station")
        target = transport_selector(spec["target"], f"{path}.target") if spec.get("target") is not None else None
        standoff = (
            None if spec.get("standoff_m") is None
            else _parameter_number(spec["standoff_m"], f"{path}.standoff_m", minimum=0.65, maximum=2.6)
        )
        return {"station": station, "target": target, "standoff_m": standoff}
    if "xy" in raw or "frame" in raw:
        return {"station": _validate_point(raw, path), "target": None, "standoff_m": None}
    return {"station": transport_selector(raw, path), "target": None, "standoff_m": None}

def _patrol_inflated_obstacles(summary, clear_of_sels, exclude_ids=()):
    """Collect remembered obstacle regions with uncertainty inflation for safe non-contact transit."""
    skip = set(exclude_ids or ())
    raw_regions = transport_remember_boxes(summary.get("objects") or (), exclude_ids=skip)
    by_id = {row.get("id"): row for row in (summary.get("objects") or ()) if row.get("id")}
    seen_ids = {r[0] for r in raw_regions}
    for sel in clear_of_sels:
        for row in resolve_selector(summary, sel).get("candidates") or ():
            rid = row.get("id")
            if not rid or rid in skip or rid in seen_ids:
                continue
            pos = row.get("position") or ()
            sz = row.get("sizeM") or row.get("extentM") or ()
            if len(pos) >= 2 and len(sz) >= 2:
                raw_regions.append((
                    rid, float(pos[0]), float(pos[1]),
                    math.radians(float(row.get("yawDeg") or 0.0)),
                    max(float(sz[0]) / 2.0, 0.08), max(float(sz[1]) / 2.0, 0.08),
                ))
                seen_ids.add(rid)
    inflated = []
    for rid, cx, cy, yaw, hx, hy in raw_regions:
        row = by_id.get(rid) or {}
        unc = float(row.get("uncertaintyM") or 0.0)
        # Inflate uncertain partial-view footprints so standoffs never clip true edges.
        pad = min(0.24, max(0.0, unc * 2.5 + (0.14 if unc >= 0.03 else 0.0)))
        inflated.append((rid, cx, cy, yaw, hx + pad, hy + pad))
    return inflated

def _patrol_detour_waypoints(me_xy, goal_xy, worst_region, regions, clearance_m):
    """Generate 1-2 open-aisle intermediate waypoints around a blocking obstacle region."""
    if worst_region is None:
        return []
    _, cx, cy, yaw, hx, hy = worst_region
    c, s = math.cos(yaw), math.sin(yaw)
    pad = max(float(clearance_m), 0.58) + 0.24
    mid_x = (me_xy[0] + goal_xy[0]) / 2.0
    mid_y = (me_xy[1] + goal_xy[1]) / 2.0
    # Candidate waypoints: open-aisle corridor points off the obstacle plus its 4 sides/corners.
    world_pts = [
        (mid_x, cy - (hy + pad)), (mid_x, cy + (hy + pad)),
        (cx - (hx + pad), mid_y), (cx + (hx + pad), mid_y),
    ]
    local_pts = (
        (hx + pad, 0.0), (-(hx + pad), 0.0),
        (0.0, hy + pad), (0.0, -(hy + pad)),
        (hx + pad, hy + pad), (hx + pad, -(hy + pad)),
        (-(hx + pad), hy + pad), (-(hx + pad), -(hy + pad)),
    )
    for lx, ly in local_pts:
        world_pts.append((cx + c * lx - s * ly, cy + s * lx + c * ly))
    cands = []
    seen = set()
    for wx, wy in world_pts:
        key = (round(wx, 2), round(wy, 2))
        if key in seen:
            continue
        seen.add(key)
        if math.hypot(wx - me_xy[0], wy - me_xy[1]) < 0.35:
            continue
        if not transport_clear_of(regions, wx, wy, max(0.44, float(clearance_m) - 0.12)):
            continue
        seg_gap, _, _ = transport_path_clearance([me_xy, (wx, wy), goal_xy], regions)
        if seg_gap < max(0.40, float(clearance_m) - 0.18):
            continue
        cost = math.hypot(wx - me_xy[0], wy - me_xy[1]) + math.hypot(goal_xy[0] - wx, goal_xy[1] - wy)
        cands.append((cost, round(wx, 3), round(wy, 3)))
    cands.sort(key=lambda item: item[0])
    return [(wx, wy) for _, wx, wy in cands[:4]]

def _patrol_station_spots(summary, center_xy, station_row, standoff_m, clearance_m, regions):
    """Generate ordered obstacle-clear inspection viewpoints facing center_xy, prioritizing cardinal broadsides."""
    cx, cy = float(center_xy[0]), float(center_xy[1])
    me = summary.get("self") or {}
    mx = float(me.get("x", cx))
    my = float(me.get("y", cy - 1.5))
    base_ang = math.atan2(my - cy, mx - cx)
    sz = (station_row or {}).get("sizeM") or (station_row or {}).get("extentM") or ()
    hx = float(sz[0]) / 2.0 if len(sz) >= 1 and _finite_number(sz[0]) else 0.0
    hy = float(sz[1]) / 2.0 if len(sz) >= 2 and _finite_number(sz[1]) else 0.0
    syaw = math.radians(float((station_row or {}).get("yawDeg") or 0.0))
    diag_r = math.hypot(hx, hy)
    raw_unc = (station_row or {}).get("uncertaintyM")
    unc = max(0.0, float(raw_unc)) if _finite_number(raw_unc) else 0.0
    unc_pad = min(float(clearance_m) * 0.25, unc * 3.0) if unc > 0.0 else 0.0
    eff_edge_clear = float(clearance_m)

    # Order cardinal face normals first (broadsides yield shortest center-to-robot standoff at full clearance).
    if hx > 0.0 and hy > 0.0:
        broadsides = (syaw + math.pi / 2.0, syaw - math.pi / 2.0) if hx >= hy else (syaw, syaw + math.pi)
        ends = (syaw, syaw + math.pi) if hx >= hy else (syaw + math.pi / 2.0, syaw - math.pi / 2.0)
        cardinals = sorted((transport_wrap(a) for a in broadsides), key=lambda a: abs(transport_wrap(a - base_ang)))
        cardinals += sorted((transport_wrap(a) for a in ends), key=lambda a: abs(transport_wrap(a - base_ang)))
    else:
        cardinals = []
    obliques = [transport_wrap(base_ang + off) for off in (0.0, 0.35, -0.35, 0.75, -0.75, 1.25, -1.25, 1.85, -1.85, 2.45, -2.45, math.pi)]
    angles = cardinals + obliques

    obs_cap = max(float(standoff_m) + 0.15, 1.55)
    strict_spots = []
    relaxed_spots = []
    seen = set()
    for scale in (1.0, 1.15, 1.32):
        for ang in angles:
            rel = ang - syaw
            if hx > 0.0 and hy > 0.0:
                # Exact ray-to-oriented-rectangle boundary distance (avoids L1 diagonal over-inflation).
                edge_r = min(hx / max(abs(math.cos(rel)), 1e-6), hy / max(abs(math.sin(rel)), 1e-6), diag_r)
            else:
                edge_r = 0.0
            rad = max(float(standoff_m), edge_r + unc_pad + eff_edge_clear) * scale
            vx = round(cx + rad * math.cos(ang), 3)
            vy = round(cy + rad * math.sin(ang), 3)
            key = (round(vx, 2), round(vy, 2))
            if key in seen:
                continue
            seen.add(key)
            vyaw = round(math.atan2(cy - vy, cx - vx), 4)
            rank = (rad > obs_cap, round(rad, 2), abs(transport_wrap(ang - base_ang)))
            if transport_clear_of(regions, vx, vy, float(clearance_m)):
                strict_spots.append((rank, (vx, vy, vyaw)))
            elif transport_clear_of(regions, vx, vy, max(0.46, float(clearance_m) - 0.16)):
                relaxed_spots.append((rank, (vx, vy, vyaw)))
    strict_spots.sort(key=lambda item: item[0])
    relaxed_spots.sort(key=lambda item: item[0])
    return [spot for _, spot in strict_spots] + [spot for _, spot in relaxed_spots]

async def _patrol_navigate_safe(ego, summary, goal_x, goal_y, goal_yaw, regions, clearance_m):
    """Navigate to (goal_x, goal_y, goal_yaw) with path-clearance gating and automatic open-aisle detour."""
    # Hard clearance floor: robot base radius (~0.26 m) + 0.20 m arm-swing safety margin around corners.
    min_safe_gap = 0.46
    path_min = max(min_safe_gap, float(clearance_m) - 0.18)
    leg_min = max(min_safe_gap, path_min - 0.02)
    receipt = await ego.predict("navigate", x=goal_x, y=goal_y, yaw=goal_yaw)
    issues_txt = " ".join(str(item) for item in (receipt.get("issues") or ())).lower()
    risk_val = float(receipt.get("risk") or 0.0)
    path = (receipt.get("plan") or {}).get("path") or []
    p_gap, _, worst_region = transport_path_clearance(path, regions)
    if receipt.get("withinRiskLimit") and risk_val <= 0.05 and "passes within" not in issues_txt and p_gap >= path_min:
        try:
            job = await transport_finish(ego, receipt, 600.0, 6, 300.0)
        except SkillError as exc:
            ego.log(f"patrol: navigate refused: {str(exc)[:120]}")
            return False, receipt, False
        return job.get("state") == "succeeded", receipt, job.get("state") == "succeeded"

    # Direct path is risky or grazes an obstacle: try a 2-leg open-aisle detour around worst_region.
    me = summary.get("self") or {}
    me_xy = (float(me.get("x", 0.0)), float(me.get("y", 0.0)))
    if worst_region is None and regions:
        _, _, worst_region = transport_path_clearance([me_xy, (goal_x, goal_y)], regions)
    detours = _patrol_detour_waypoints(me_xy, (goal_x, goal_y), worst_region, regions, clearance_m)
    moved = False
    for wx, wy in detours:
        wyaw = round(math.atan2(goal_y - wy, goal_x - wx), 4)
        leg1 = await ego.predict("navigate", x=wx, y=wy, yaw=wyaw)
        if not leg1.get("withinRiskLimit") or float(leg1.get("risk") or 0.0) > 0.05:
            continue
        leg1_issues = " ".join(str(item) for item in (leg1.get("issues") or ())).lower()
        g1, _, _ = transport_path_clearance((leg1.get("plan") or {}).get("path") or [], regions)
        if "passes within" in leg1_issues or g1 < leg_min:
            continue
        try:
            j1 = await transport_finish(ego, leg1, 600.0, 6, 300.0)
        except SkillError:
            continue
        if j1.get("state") != "succeeded":
            continue
        moved = True
        leg2 = await ego.predict("navigate", x=goal_x, y=goal_y, yaw=goal_yaw)
        if not leg2.get("withinRiskLimit") or float(leg2.get("risk") or 0.0) > 0.05:
            return False, leg2, moved
        leg2_issues = " ".join(str(item) for item in (leg2.get("issues") or ())).lower()
        g2, _, _ = transport_path_clearance((leg2.get("plan") or {}).get("path") or [], regions)
        if "passes within" in leg2_issues or g2 < leg_min:
            return False, leg2, moved
        try:
            j2 = await transport_finish(ego, leg2, 600.0, 6, 300.0)
        except SkillError:
            return False, leg2, moved
        if j2.get("state") == "succeeded":
            return True, leg2, moved
        return False, leg2, moved
    return False, receipt, moved

def _patrol_station_items(summary, station_row, fresh_within_s=12.0):
    """Summarize freshly visible items resting on or near a station support."""
    if station_row is None:
        return []
    sid = station_row.get("id")
    items = []
    for row in summary.get("objects") or ():
        rid = row.get("id")
        if not rid or rid == sid or row.get("existence", 1.0) < 0.5:
            continue
        seen_ago = row.get("lastSeenAgoS")
        if seen_ago is not None and float(seen_ago) > float(fresh_within_s):
            continue
        if row.get("on") == sid or support_matches(row, [station_row], allow_inferred=True):
            items.append({
                "id": rid,
                "category": row.get("category"),
                "color": row.get("color"),
                "position": row.get("position"),
                "on": row.get("on"),
            })
    return items

async def transport_patrol_stations_run(ego, params):
    """Visit and visually inspect a list of stations in order while keeping wide obstacle clearance."""
    raw_params = dict(params) if isinstance(params, dict) else {}
    if "remaining" in raw_params and raw_params["remaining"] is not None:
        rem = raw_params["remaining"]
        if isinstance(rem, list) and rem and isinstance(rem[0], dict):
            base = dict(rem[0])
        elif isinstance(rem, dict):
            base = dict(rem)
        else:
            raise SkillError("params.remaining: expected a list containing the remaining patrol_stations dict")
        # Honor explicit top-level tuning overrides without clobbering the saved unfinished stations list.
        for key in ("standoff_m", "clearance_m", "dwell_s", "attempts", "clear_of"):
            if raw_params.get(key) is not None:
                base[key] = raw_params[key]
        raw_params = base
    data = parameter_fields(
        raw_params,
        "params",
        required=("stations",),
        optional=("standoff_m", "clearance_m", "clear_of", "dwell_s", "attempts", "remaining"),
    )
    raw_stations = data["stations"]
    if not isinstance(raw_stations, list) or not raw_stations:
        raise SkillError("params.stations: expected a non-empty list")
    parsed_stations = [_patrol_parse_station(s, f"params.stations[{i}]") for i, s in enumerate(raw_stations)]
    standoff_m = 1.35 if data.get("standoff_m") is None else _parameter_number(
        data["standoff_m"], "params.standoff_m", minimum=0.65, maximum=2.6,
    )
    clearance_m = 0.72 if data.get("clearance_m") is None else _parameter_number(
        data["clearance_m"], "params.clearance_m", minimum=0.45, maximum=1.5,
    )
    clear_of_sels = []
    if data.get("clear_of") is not None:
        clear_of_sels = transport_selector_list(data["clear_of"], "params.clear_of")
    dwell_s = 1.0 if data.get("dwell_s") is None else _parameter_number(
        data["dwell_s"], "params.dwell_s", minimum=0.0, maximum=5.0,
    )
    attempts = 3 if data.get("attempts") is None else transport_attempts(data["attempts"], "params.attempts", 3)

    visited = []
    facts = []
    for idx, spec in enumerate(parsed_stations):
        summary = await ego.summary()
        st_spec = spec["station"]
        station_row = None
        center_xy = None
        if isinstance(st_spec, dict) and ("xy" in st_spec or "frame" in st_spec):
            center_xy = list(st_spec["xy"])
            # Bind nearby floor-standing support track so map-point standoffs still clear true support extents.
            best_d = 0.65
            for row in summary.get("objects") or ():
                if row.get("existence", 1.0) < 0.5 or row.get("on") is not None:
                    continue
                if row.get("category") in ("wall", "floor", "ceiling", "room"):
                    continue
                affs = set(row.get("affordances") or ())
                if "graspable" in affs and "support-surface" not in affs:
                    continue
                rpos = row.get("position") or ()
                rsz = row.get("sizeM") or row.get("extentM") or ()
                if (len(rpos) < 2 or len(rsz) < 2
                        or not (_finite_number(rpos[0]) and _finite_number(rpos[1])
                                and _finite_number(rsz[0]) and _finite_number(rsz[1]))):
                    continue
                sx, sy = float(rsz[0]), float(rsz[1])
                sz = float(rsz[2]) if len(rsz) >= 3 and _finite_number(rsz[2]) else 0.50
                if max(sx, sy) < 0.35 or min(sx, sy) < 0.18 or (max(sx, sy) >= 4.0 and sz <= 0.15):
                    continue
                dist = math.hypot(float(rpos[0]) - center_xy[0], float(rpos[1]) - center_xy[1])
                if dist < best_d:
                    best_d = dist
                    station_row = row
        else:
            resolved = resolve_selector(summary, st_spec)
            station_row = resolved.get("selected")
            if station_row is None and not resolved.get("candidates"):
                # Safe in-place scan only; never trigger un-gated room touring during non-contact patrol.
                try:
                    await _explore(ego)
                except SkillError:
                    await transport_observe(ego)
                summary = await ego.summary()
                resolved = resolve_selector(summary, st_spec)
                station_row = resolved.get("selected")
            if station_row is None:
                rem_payload = dict(data)
                rem_payload["stations"] = raw_stations[idx:]
                status = "partial" if visited else ("ambiguous" if resolved.get("candidates") else "unknown")
                msg = (f"Station {idx + 1} was ambiguous; select one candidate."
                       if resolved.get("candidates") else f"Station {idx + 1} was not found.")
                return {
                    **make_result(
                        status, msg, facts=facts, candidates=resolved.get("candidates") or (),
                        remaining=[rem_payload], held_after=transport_held(summary),
                    ),
                    "visited": visited,
                }
            center_xy = _object_xy(station_row)
            if center_xy is None:
                rem_payload = dict(data)
                rem_payload["stations"] = raw_stations[idx:]
                return {
                    **make_result(
                        "partial" if visited else "unknown",
                        f"Station {station_row['id']} has no map position.",
                        facts=facts, remaining=[rem_payload], held_after=transport_held(summary),
                    ),
                    "visited": visited,
                }

        st_standoff = spec["standoff_m"] if spec["standoff_m"] is not None else standoff_m
        arrived = False
        chosen_pose = None
        for try_idx in range(attempts):
            summary = await ego.summary()
            if station_row is not None:
                refreshed = resolve_selector(summary, {"id": station_row["id"]}).get("selected")
                if refreshed is not None:
                    station_row = refreshed
                    center_xy = _object_xy(station_row) or center_xy
            held_cur = transport_held(summary)
            skip_ids = {held_cur} if held_cur not in (None, "unknown") else ()
            regions = _patrol_inflated_obstacles(summary, clear_of_sels, exclude_ids=skip_ids)
            eff_clear = clearance_m
            spots = _patrol_station_spots(summary, center_xy, station_row, st_standoff, eff_clear, regions)
            for vx, vy, vyaw in spots[:12]:
                ok, _, moved = await _patrol_navigate_safe(ego, summary, vx, vy, vyaw, regions, eff_clear)
                if ok:
                    arrived = True
                    chosen_pose = [vx, vy, vyaw]
                    break
                if moved:
                    break
            if arrived:
                break
        if not arrived:
            snap = await ego.summary()
            rem_payload = dict(data)
            rem_payload["stations"] = raw_stations[idx:]
            return {
                **make_result(
                    "partial" if visited else "blocked",
                    f"Could not reach a safe standoff for station {idx + 1}.",
                    facts=facts, remaining=[rem_payload], held_after=transport_held(snap),
                ),
                "visited": visited,
            }

        if dwell_s > 0.0:
            await transport_sleep(ego, dwell_s)
        await transport_observe(ego)
        snap = await ego.summary()
        if station_row is not None:
            station_row = resolve_selector(snap, {"id": station_row["id"]}).get("selected") or station_row
            center_xy = _object_xy(station_row) or center_xy
        # If initial uncertainty forced a distant standoff, step in once to a closer safe broadside vantage.
        actual_d = math.hypot(chosen_pose[0] - center_xy[0], chosen_pose[1] - center_xy[1]) if chosen_pose else 0.0
        if chosen_pose is not None and actual_d > max(st_standoff + 0.15, 1.55):
            held_cur = transport_held(snap)
            skip_ids = {held_cur} if held_cur not in (None, "unknown") else ()
            fresh_regions = _patrol_inflated_obstacles(snap, clear_of_sels, exclude_ids=skip_ids)
            closer_spots = [
                sp for sp in _patrol_station_spots(snap, center_xy, station_row, st_standoff, clearance_m, fresh_regions)
                if math.hypot(sp[0] - center_xy[0], sp[1] - center_xy[1]) < actual_d - 0.15
            ]
            for vx, vy, vyaw in closer_spots[:4]:
                ok_in, _, moved_in = await _patrol_navigate_safe(ego, snap, vx, vy, vyaw, fresh_regions, clearance_m)
                if ok_in:
                    chosen_pose = [vx, vy, vyaw]
                    if dwell_s > 0.0:
                        await transport_sleep(ego, min(dwell_s, 0.8))
                    await transport_observe(ego)
                    snap = await ego.summary()
                    if station_row is not None:
                        station_row = resolve_selector(snap, {"id": station_row["id"]}).get("selected") or station_row
                    break
                if moved_in:
                    snap = await ego.summary()
                    break
        target_matches = []
        if spec["target"] is not None:
            t_res = resolve_selector(snap, spec["target"])
            fresh_t = [
                r for r in t_res["candidates"]
                if r.get("lastSeenAgoS") is None or float(r.get("lastSeenAgoS")) <= 12.0
            ]
            if not fresh_t and t_res["candidates"]:
                try:
                    await ego.inspect(t_res["candidates"][0]["id"])
                    await transport_observe(ego)
                    snap = await ego.summary()
                    t_res = resolve_selector(snap, spec["target"])
                    fresh_t = [
                        r for r in t_res["candidates"]
                        if r.get("lastSeenAgoS") is None or float(r.get("lastSeenAgoS")) <= 12.0
                    ]
                except Exception:  # noqa: BLE001
                    pass
            target_matches = [
                {"id": r["id"], "category": r.get("category"), "color": r.get("color"), "position": r.get("position")}
                for r in fresh_t
            ]
        seen_items = _patrol_station_items(snap, station_row)
        if not seen_items and station_row is not None and spec["target"] is None:
            try:
                await ego.inspect(station_row["id"])
                await transport_observe(ego)
                snap = await ego.summary()
                station_row = resolve_selector(snap, {"id": station_row["id"]}).get("selected") or station_row
                seen_items = _patrol_station_items(snap, station_row)
            except Exception:  # noqa: BLE001
                pass
        entry = {
            "index": idx,
            "station_id": station_row["id"] if station_row is not None else None,
            "at": chosen_pose[:2] if chosen_pose else None,
            "seen_items": seen_items,
        }
        if spec["target"] is not None:
            entry["target_matches"] = target_matches
        visited.append(entry)
        st_label = station_row["id"] if station_row is not None else f"point {center_xy}"
        facts.append(make_fact(
            f"Inspected station {st_label} from standoff {chosen_pose[:2]}; saw {len(seen_items)} fresh item(s).",
            "observed", {"method": "ego.summary", "id": entry["station_id"], "t": snap.get("t")},
        ))

    final_snap = await ego.summary()
    return {
        **make_result(
            "complete",
            f"Safely inspected all {len(visited)} station(s).",
            facts=facts, held_after=transport_held(final_snap),
        ),
        "visited": visited,
    }

async def run(ego, params):
    return await transport_patrol_stations_run(ego, params)
