"""Transport recipe skill. Shared helpers are inlined from skill_src."""
import json
import math

from steward_roboscript.skills.api import SkillError

NAME = "pack_and_carry"
LAYER = "recipe"
DESCRIPTION = (
    "Pack selected items neatly along a container's centreline, grasp the loaded container from its safest rim, "
    "carry it directly or through transit waypoints while keeping contents inside, deliver it to a destination support, "
    "and optionally unload items and return the empty container. "
    "One call: {\"container\": {\"id\": \"e:2\"}, \"items\": [{\"object\": {\"id\": \"e:5\"}}], \"destination\": {\"id\": \"e:7\"}}."
)
PARAMS = {
    "container": "Selector for the enclosing carrier container to pack and carry (never an inner item inside it).",
    "items": "Non-empty list of {object: selector, offset?: [dx, dy], yaw_deg?: float} to pack inside the container.",
    "destination": "Selector for the destination support where the loaded container is delivered.",
    "waypoints": "Optional list of transit waypoints {xy: [x, y], yaw_deg?: float, pos_tol_m?: float} to pass through while holding the loaded container.",
    "destination_offset": "Optional support-local [dx, dy] offset on the destination. Omit for centre [0, 0].",
    "unload": "Optional list of {object: selector, destination: selector, fit?: str, offset?: [dx, dy]} to unload after delivery.",
    "return_to": "Optional {support: selector, at?: [x, y], offset?: [dx, dy]} to return the empty container after unloading.",
    "attempts": "Optional tries per step. Omit for 3.",
    "remaining": "Optional list returned by a prior partial pack_and_carry call; pass unchanged to resume.",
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

async def transport_observe(ego, advisory=True):
    """Take a fresh look. An advisory look that times out is skipped."""
    if not advisory:
        await ego.observe()
        return
    try:
        await ego.observe()
    except Exception as exc:  # noqa: BLE001 - the state is refreshed by keyframes anyway
        ego.log(f"observe skipped: {str(exc)[:100]}")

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

def _pack_default_slots(container, count):
    """Compute evenly spaced centreline offsets along the container's longer horizontal axis."""
    size = container.get("extentM") or container.get("sizeM") or [0.30, 0.24, 0.06]
    sx = float(size[0]) if len(size) >= 1 and _finite_number(size[0]) else 0.30
    sy = float(size[1]) if len(size) >= 2 and _finite_number(size[1]) else 0.24
    if count <= 1:
        return [[0.0, 0.0]]
    along_x = sx >= sy
    span = sx if along_x else sy
    # Keep inner items symmetric along centreline and safely inset from short ends.
    half_reach = max(0.04, min(span * 0.25, span / 2.0 - 0.08))
    slots = []
    for i in range(count):
        frac = -1.0 + 2.0 * i / (count - 1)
        coord = round(frac * half_reach, 3)
        slots.append([coord, 0.0] if along_x else [0.0, coord])
    return slots

def _pack_validate_container(summary, container, items):
    """Fail fast before motion if container matches an item, sits inside a larger carrier, or cannot enclose items."""
    cid = container.get("id")
    csz = container.get("extentM") or container.get("sizeM") or ()
    cpos = container.get("position") or ()
    csx = float(csz[0]) if len(csz) >= 1 and _finite_number(csz[0]) else 0.0
    csy = float(csz[1]) if len(csz) >= 2 and _finite_number(csz[1]) else 0.0
    c_area = csx * csy
    for idx, entry in enumerate(items):
        cand = resolve_selector(summary, entry["object"]).get("selected")
        if cand is not None and cand.get("id") == cid:
            return f"Container {cid} matches item {idx + 1}; pass the enclosing carrier container instead.", ()
    if len(cpos) >= 3 and c_area > 1e-4:
        cx, cy, cz = float(cpos[0]), float(cpos[1]), float(cpos[2])
        for row in summary.get("objects") or ():
            rid = row.get("id")
            if not rid or rid == cid or row.get("existence", 1.0) < 0.5:
                continue
            psz = row.get("extentM") or row.get("sizeM") or ()
            ppos = row.get("position") or ()
            if len(psz) < 3 or len(ppos) < 3:
                continue
            psx, psy, psz_h = float(psz[0]), float(psz[1]), float(psz[2])
            if max(psx, psy) >= 0.70 or psz_h >= 0.45 or (psx * psy) < c_area * 1.5:
                continue
            p_affs = set(row.get("affordances") or ())
            if "pullable" in p_affs or "support-surface" in p_affs:
                continue
            if not (p_affs & {"graspable", "container", "receptacle", "pourable"}):
                continue
            on_parent = container.get("on") == rid
            if not on_parent:
                pyaw = math.radians(float(row.get("yawDeg") or 0.0))
                pc, ps = math.cos(pyaw), math.sin(pyaw)
                dx, dy = cx - float(ppos[0]), cy - float(ppos[1])
                lx, ly = pc * dx + ps * dy, -ps * dx + pc * dy
                on_parent = (abs(lx) <= psx / 2.0 + 0.02 and abs(ly) <= psy / 2.0 + 0.02
                             and abs(cz - float(ppos[2])) <= 0.14)
            if on_parent:
                return (
                    f"Selected container {cid} rests inside larger carrier {rid}; pass {rid} as container.",
                    (row,),
                )
    for idx, entry in enumerate(items):
        cand = resolve_selector(summary, entry["object"]).get("selected")
        if cand is None:
            continue
        isz = cand.get("extentM") or cand.get("sizeM") or ()
        if len(isz) >= 2 and c_area > 1e-4:
            isx, isy = float(isz[0]), float(isz[1])
            if (max(isx, isy) >= max(csx, csy) * 0.88
                    or min(isx, isy) >= min(csx, csy) * 0.88
                    or (isx * isy) >= c_area * 0.65):
                return (
                    f"Container {cid} ({csx:.2f}x{csy:.2f} m) cannot enclose item {idx + 1} "
                    f"({cand['id']}, {isx:.2f}x{isy:.2f} m); select the enclosing carrier.",
                    (),
                )
    return None, ()


def _pack_item_already_in_slot(summary, container, item_sel, slot, is_default_slot):
    """Return (matched, flipped) when item already rests inside container near its assigned slot."""
    cand = resolve_selector(summary, item_sel).get("selected")
    if cand is None or cand.get("id") == transport_held(summary):
        return False, False
    cpos = container.get("position") or ()
    ipos = cand.get("position") or ()
    csz = container.get("extentM") or container.get("sizeM") or ()
    if len(cpos) < 3 or len(ipos) < 3 or len(csz) < 2:
        return False, False
    cid = container.get("id")
    cz, iz = float(cpos[2]), float(ipos[2])
    if cand.get("on") != cid and not (cz - 0.04 <= iz <= cz + 0.28):
        return False, False
    chx, chy = float(csz[0]) / 2.0, float(csz[1]) / 2.0
    cyaw = math.radians(float(container.get("yawDeg") or 0.0))
    c, s = math.cos(cyaw), math.sin(cyaw)
    dx, dy = float(ipos[0]) - float(cpos[0]), float(ipos[1]) - float(cpos[1])
    lx, ly = c * dx + s * dy, -s * dx + c * dy
    if abs(lx) > chx + 0.02 or abs(ly) > chy + 0.02:
        return False, False
    d1 = math.hypot(lx - float(slot[0]), ly - float(slot[1]))
    if d1 <= 0.045:
        return True, False
    if is_default_slot:
        d2 = math.hypot(lx + float(slot[0]), ly + float(slot[1]))
        if d2 <= 0.045:
            return True, True
    return False, False


def _pack_deep_dest_end_approach(summary, container, dest_sel, dest_offset):
    """For deep supports (>= 0.78 m physical extent) and centred delivery, return unobstructed short-end approach_yaw."""
    if math.hypot(float(dest_offset[0]), float(dest_offset[1])) > 0.025:
        return None
    dest = resolve_selector(summary, dest_sel).get("selected")
    if dest is None:
        return None
    dsz = dest.get("extentM")
    if not dsz or len(dsz) < 2:
        raw_dsz = dest.get("sizeM") or ()
        if len(raw_dsz) >= 2 and _finite_number(raw_dsz[0]) and _finite_number(raw_dsz[1]):
            d_unc = max(0.0, float(dest.get("uncertaintyM") or 0.0))
            dsz = [max(0.0, float(raw_dsz[0]) - 2.0 * d_unc), max(0.0, float(raw_dsz[1]) - 2.0 * d_unc)]
        else:
            dsz = ()
    if len(dsz) < 2 or min(float(dsz[0]), float(dsz[1])) < 0.78:
        return None
    csz = container.get("extentM") or container.get("sizeM") or ()
    cpos = container.get("position") or ()
    if len(csz) < 2 or len(cpos) < 3:
        return None
    csx, csy = float(csz[0]), float(csz[1])
    if max(csx, csy) <= min(csx, csy) * 1.12:
        return None
    c_area = csx * csy
    cz = float(cpos[2])
    cyaw = math.radians(float(container.get("yawDeg") or 0.0))
    chx, chy = csx / 2.0, csy / 2.0
    c, s = math.cos(cyaw), math.sin(cyaw)
    inner_pts = []
    cid = container.get("id")
    c_parent = container.get("on")
    objects = summary.get("objects") or ()
    parent_row = next((r for r in objects if r.get("id") == c_parent), None) if c_parent else None
    for row in objects:
        rid = row.get("id")
        if not rid or rid == cid or rid == c_parent or row.get("existence", 1.0) < 0.5:
            continue
        rpos = row.get("position") or ()
        if len(rpos) < 3 or not (cz - 0.04 <= float(rpos[2]) <= cz + 0.28):
            continue
        rsz = row.get("extentM") or row.get("sizeM") or ()
        if len(rsz) >= 2 and (float(rsz[0]) * float(rsz[1])) >= c_area * 0.92:
            continue
        dx, dy = float(rpos[0]) - float(cpos[0]), float(rpos[1]) - float(cpos[1])
        lx, ly = c * dx + s * dy, -s * dx + c * dy
        if abs(lx) <= chx + 0.02 and abs(ly) <= chy + 0.02:
            inner_pts.append((lx, ly))
    other_boxes = list(transport_support_boxes(objects, exclude_ids={cid, c_parent}))
    for row in objects:
        if row.get("category") != "wall" or row.get("existence", 1.0) < 0.5:
            continue
        wpos = row.get("position") or ()
        wsz = row.get("extentM") or row.get("sizeM") or ()
        if len(wpos) >= 2 and len(wsz) >= 2:
            wyaw = math.radians(float(row.get("yawDeg") or 0.0))
            other_boxes.append((row.get("id"), float(wpos[0]), float(wpos[1]), wyaw, float(wsz[0]) / 2.0, float(wsz[1]) / 2.0))
    ends = ((chx, 0.0, 0.0), (-chx, 0.0, math.pi)) if csx >= csy else ((0.0, chy, math.pi / 2.0), (0.0, -chy, -math.pi / 2.0))
    me = summary.get("self") or {}
    cur_ang = math.atan2(float(me.get("y", cpos[1])) - float(cpos[1]), float(me.get("x", cpos[0])) - float(cpos[0]))
    best = None
    for rx, ry, local_ang in ends:
        min_d = min((math.hypot(rx - lx, ry - ly) for lx, ly in inner_pts), default=0.12)
        if min_d < 0.072:
            continue
        ang_w = cyaw + local_ang
        world_bearing = math.atan2(math.sin(ang_w), math.cos(ang_w))
        ux, uy = math.cos(world_bearing), math.sin(world_bearing)
        wx_rim = float(cpos[0]) + c * rx - s * ry
        wy_rim = float(cpos[1]) + s * rx + c * ry
        d_stand = 0.55
        if parent_row is not None and parent_row.get("position"):
            psz = parent_row.get("extentM") or parent_row.get("sizeM") or ()
            if len(psz) >= 2 and _finite_number(psz[0]) and _finite_number(psz[1]):
                ppos = parent_row["position"]
                pyaw = math.radians(float(parent_row.get("yawDeg") or 0.0))
                pc, ps = math.cos(pyaw), math.sin(pyaw)
                pdx, pdy = wx_rim - float(ppos[0]), wy_rim - float(ppos[1])
                lx0, ly0 = pc * pdx + ps * pdy, -ps * pdx + pc * pdy
                dlx, dly = pc * ux + ps * uy, -ps * ux + pc * uy
                phx, phy = float(psz[0]) / 2.0, float(psz[1]) / 2.0
                tx = (phx - lx0) / dlx if dlx > 1e-6 else ((-phx - lx0) / dlx if dlx < -1e-6 else math.inf)
                ty = (phy - ly0) / dly if dly > 1e-6 else ((-phy - ly0) / dly if dly < -1e-6 else math.inf)
                edge_depth = max(0.0, min(tx, ty))
                if edge_depth > 0.42:
                    continue
                d_stand = edge_depth + 0.46
        end_clear = 1.0
        for d_probe in (d_stand, d_stand + 0.20):
            sx_w, sy_w = wx_rim + d_probe * ux, wy_rim + d_probe * uy
            gap_here = min((transport_gap(b, sx_w, sy_w) for b in other_boxes), default=1.0)
            end_clear = min(end_clear, gap_here)
        if end_clear < 0.42:
            continue
        diff_w = world_bearing - cur_ang
        turn_cost = abs(math.atan2(math.sin(diff_w), math.cos(diff_w)))
        score = (1 if end_clear >= 0.55 else 0, round(min_d, 3), round(min(end_clear, 1.0), 2), -round(turn_cost, 2))
        opp_w = world_bearing + math.pi
        if best is None or score > best[0]:
            best = (score, math.atan2(math.sin(opp_w), math.cos(opp_w)))
    return best[1] if best is not None else None


async def transport_pack_and_carry_run(ego, params):
    """Pack items along a container's centreline, carry the loaded container, and optionally unload/return."""
    raw_params = params if isinstance(params, dict) else {}
    if "remaining" in raw_params and raw_params["remaining"] is not None:
        rem = raw_params["remaining"]
        if isinstance(rem, list) and rem and isinstance(rem[0], dict):
            raw_params = dict(rem[0])
        elif isinstance(rem, dict):
            raw_params = dict(rem)
        else:
            raise SkillError("params.remaining: expected a list containing the remaining pack_and_carry dict")
    data = parameter_fields(
        raw_params,
        "params",
        required=("container", "items", "destination"),
        optional=("waypoints", "destination_offset", "unload", "return_to", "attempts", "remaining"),
    )
    container_sel = transport_selector(data["container"], "params.container")
    dest_sel = transport_selector(data["destination"], "params.destination")
    attempts = 3 if data.get("attempts") is None else transport_attempts(data["attempts"], "params.attempts", 1)
    dest_offset = (
        [0.0, 0.0] if data.get("destination_offset") is None
        else _parameter_xy(data["destination_offset"], "params.destination_offset")
    )

    raw_items = data["items"]
    if not isinstance(raw_items, list) or not raw_items:
        raise SkillError("params.items: expected a non-empty list")
    items = []
    for i, raw in enumerate(raw_items):
        spec = parameter_fields(raw, f"params.items[{i}]", required=("object",), optional=("offset", "yaw_deg"))
        entry = {"object": transport_selector(spec["object"], f"params.items[{i}].object")}
        if spec.get("offset") is not None:
            entry["offset"] = _parameter_xy(spec["offset"], f"params.items[{i}].offset")
        if spec.get("yaw_deg") is not None:
            entry["yaw_deg"] = _parameter_number(spec["yaw_deg"], f"params.items[{i}].yaw_deg")
        items.append(entry)

    waypoints = None
    if data.get("waypoints") is not None:
        raw_wps = data["waypoints"]
        if not isinstance(raw_wps, list) or not raw_wps:
            raise SkillError("params.waypoints: expected a non-empty list")
        waypoints = []
        for i, wp in enumerate(raw_wps):
            if isinstance(wp, list) and len(wp) == 2 and all(_finite_number(v) for v in wp):
                waypoints.append({"xy": [float(wp[0]), float(wp[1])]})
            elif isinstance(wp, dict):
                waypoints.append(dict(wp))
            else:
                raise SkillError(f"params.waypoints[{i}]: expected an object or [x, y]")

    unload_list = []
    if data.get("unload") is not None:
        raw_unload = data["unload"]
        if not isinstance(raw_unload, list):
            raise SkillError("params.unload: expected a list")
        for i, raw in enumerate(raw_unload):
            spec = parameter_fields(
                raw, f"params.unload[{i}]",
                required=("object", "destination"), optional=("fit", "offset"),
            )
            fit_mode = "centred" if spec.get("fit") is None else _parameter_choice(
                spec["fit"], f"params.unload[{i}].fit", ("given", "free", "front", "centred"),
            )
            u_entry = {
                "object": transport_selector(spec["object"], f"params.unload[{i}].object"),
                "destination": transport_selector(spec["destination"], f"params.unload[{i}].destination"),
                "fit": fit_mode,
            }
            if spec.get("offset") is not None:
                u_entry["offset"] = _parameter_xy(spec["offset"], f"params.unload[{i}].offset")
            unload_list.append(u_entry)

    return_spec = None
    if data.get("return_to") is not None:
        rs = parameter_fields(data["return_to"], "params.return_to", required=("support",), optional=("at", "offset"))
        return_spec = {"support": transport_selector(rs["support"], "params.return_to.support")}
        if rs.get("at") is not None:
            return_spec["at"] = _parameter_xy(rs["at"], "params.return_to.at")
        if rs.get("offset") is not None:
            return_spec["offset"] = _parameter_xy(rs["offset"], "params.return_to.offset")

    summary, c_matches, _csup, _cflags = await resolve_observed(ego, container_sel)
    container = c_matches["selected"]
    if container is None:
        if c_matches["candidates"]:
            return make_result(
                "ambiguous", "Select one container by id or a decisive ordering.",
                candidates=c_matches["candidates"], remaining=[dict(data)], held_after=transport_held(summary),
            )
        return make_result("unknown", "No container matches the selector.", remaining=[dict(data)],
                           held_after=transport_held(summary))

    val_err, val_cands = _pack_validate_container(summary, container, items)
    if val_err is not None:
        return make_result(
            "blocked", val_err, candidates=val_cands, remaining=[dict(data)],
            held_after=transport_held(summary),
        )

    cid = container["id"]
    orig_xy = list(container["position"][:2]) if container.get("position") else None
    orig_cat = container.get("category")
    orig_color = container.get("color")
    orig_sz = container.get("extentM") or container.get("sizeM") or ()
    orig_fp = max(float(orig_sz[0]), float(orig_sz[1])) if len(orig_sz) >= 2 else None
    default_slots = _pack_default_slots(container, len(items))
    facts = []
    progressed = False

    def refresh_cid_near(snap, xy_hint):
        if resolve_selector(snap, {"id": cid})["selected"] is not None:
            return cid
        if xy_hint is not None:
            near_sel = {"near": {"of": {"frame": "map", "xy": xy_hint}, "radius_m": 0.25}, "order_by": "nearest"}
            if orig_cat:
                near_sel["category"] = [orig_cat]
            found = resolve_selector(snap, near_sel)["selected"]
            if found is not None:
                return found["id"]
        return cid

    # Phase 1: Pack every item along the container's centreline (or clamped caller offsets).
    packed_slots = []
    for i, entry in enumerate(items):
        snap_p1 = await ego.summary()
        cid = refresh_cid_near(snap_p1, orig_xy)
        cur_cont = resolve_selector(snap_p1, {"id": cid}).get("selected") or container
        is_default_slot = entry.get("offset") is None
        raw_slot = default_slots[i] if is_default_slot else entry["offset"]
        item_obj = resolve_selector(snap_p1, entry["object"]).get("selected")
        slot = raw_slot if is_default_slot else _pack_clamp_slot(cur_cont, raw_slot, item_obj=item_obj)
        already, flipped = _pack_item_already_in_slot(snap_p1, cur_cont, entry["object"], slot, is_default_slot)
        if already:
            if flipped and is_default_slot:
                slot = [-float(slot[0]), -float(slot[1])]
                for j in range(i + 1, len(default_slots)):
                    default_slots[j] = [-float(default_slots[j][0]), -float(default_slots[j][1])]
            packed_slots.append(slot)
            facts.append(make_fact(
                f"Item {i + 1} already seated inside {cid} near slot {slot}.",
                "observed", {"method": "ego.summary", "id": cid, "t": snap_p1.get("t")},
            ))
            continue
        call_kw = {
            "object": entry["object"],
            "destination": {"id": cid},
            "relation": "inside",
            "fit": "given",
            "offset": slot,
            "attempts": attempts,
        }
        if "yaw_deg" in entry:
            call_kw["yaw_deg"] = entry["yaw_deg"]
        res = await ego.call("transfer_object", **call_kw)
        if not res.get("ok") and math.hypot(float(slot[0]), float(slot[1])) > 0.02:
            # If the container rejected the initial offset near a wall, retry once shrunk inward.
            norm_s = math.hypot(float(slot[0]), float(slot[1]))
            scale_s = max(0.0, norm_s - max(0.025, 0.30 * norm_s)) / norm_s
            inward_slot = [round(float(slot[0]) * scale_s, 3), round(float(slot[1]) * scale_s, 3)]
            call_kw_in = dict(call_kw)
            call_kw_in["offset"] = inward_slot
            res_in = await ego.call("transfer_object", **call_kw_in)
            if res_in.get("ok"):
                res = res_in
                slot = inward_slot
        if not res.get("ok"):
            snap = await ego.summary()
            return make_result(
                "partial" if progressed else (res.get("status") or "blocked"),
                f"Failed to pack item {i + 1} into {cid}: {res.get('message') or ''}",
                facts=facts, candidates=res.get("candidates") or (),
                remaining=[dict(data)], held_after=transport_held(snap),
            )
        actual_slot = slot
        rpos = res.get("position")
        cpos_now = cur_cont.get("position")
        csz_now = cur_cont.get("extentM") or cur_cont.get("sizeM") or ()
        if (isinstance(rpos, (list, tuple)) and len(rpos) >= 2 and isinstance(cpos_now, (list, tuple))
                and len(cpos_now) >= 2 and len(csz_now) >= 2):
            cy = math.radians(float(cur_cont.get("yawDeg") or 0.0))
            cc, cs = math.cos(cy), math.sin(cy)
            dx_s, dy_s = float(rpos[0]) - float(cpos_now[0]), float(rpos[1]) - float(cpos_now[1])
            lx_s, ly_s = cc * dx_s + cs * dy_s, -cs * dx_s + cc * dy_s
            if abs(lx_s) <= float(csz_now[0]) / 2.0 + 0.02 and abs(ly_s) <= float(csz_now[1]) / 2.0 + 0.02:
                actual_slot = [round(lx_s, 3), round(ly_s, 3)]
        packed_slots.append(actual_slot)
        progressed = True
        facts.append(make_fact(
            f"Packed item {i + 1} into {cid} at local offset {actual_slot}.",
            "commanded", {"method": "ego.call", "id": cid},
        ))

    # Phase 2: Carry loaded container (via waypoints if given, else direct with keep_contents=True).
    snap_p2 = await ego.summary()
    cid = refresh_cid_near(snap_p2, orig_xy)
    cur_cont_p2 = resolve_selector(snap_p2, {"id": cid}).get("selected") or container
    end_yaw = _pack_deep_dest_end_approach(snap_p2, cur_cont_p2, dest_sel, dest_offset)
    if waypoints is not None:
        used_end_yaw = end_yaw is not None
        pick_kw = {"object": {"id": cid}, "attempts": attempts, "keep_contents": True}
        if end_yaw is not None:
            pick_kw["approach_yaw_rad"] = round(end_yaw, 4)
            pick_kw["approach_tol_deg"] = 22.0
        picked = await ego.call("pick_object", **pick_kw)
        if not picked.get("ok") and end_yaw is not None:
            used_end_yaw = False
            picked = await ego.call("pick_object", object={"id": cid}, attempts=attempts, keep_contents=True)
        if not picked.get("ok"):
            snap = await ego.summary()
            return make_result(
                "partial" if progressed else "blocked",
                f"Failed to pick loaded container {cid}: {picked.get('message') or ''}",
                facts=facts, remaining=[dict(data)], held_after=transport_held(snap),
            )
        if picked.get("held_after") not in (None, "unknown"):
            cid = picked["held_after"]
        moved = await ego.call("move_base", waypoints=waypoints, require_held=True, attempts=attempts)
        if not moved.get("ok"):
            snap = await ego.summary()
            return make_result(
                "partial",
                f"Loaded transit through waypoints stopped: {moved.get('message') or ''}",
                facts=facts, remaining=[dict(data)], held_after=transport_held(snap),
            )
        if moved.get("held_after") not in (None, "unknown"):
            cid = moved["held_after"]
        await _pack_approach_broadside(ego, dest_sel)
        place_kw = {"support": dest_sel, "settle": "reach", "offset": dest_offset}
        if not used_end_yaw:
            place_kw["heading"] = "support_edge"
        placed = await ego.call("place_held", **place_kw)
        if not placed.get("ok"):
            snap = await ego.summary()
            return make_result(
                "partial",
                f"Failed to place loaded container {cid} at destination: {placed.get('message') or ''}",
                facts=facts, remaining=[dict(data)], held_after=transport_held(snap),
            )
        if placed.get("placed"):
            cid = placed["placed"]
        await transport_sleep(ego, 0.5)
        await transport_observe(ego)
    else:
        deliv_kw = {
            "object": {"id": cid},
            "destination": dest_sel,
            "relation": "on",
            "fit": "given",
            "offset": dest_offset,
            "square": True,
            "keep_contents": True,
            "attempts": attempts,
        }
        if end_yaw is not None:
            deliv_kw["approach_yaw_rad"] = round(end_yaw, 4)
            deliv_kw["approach_tol_deg"] = 22.0
        delivered = await ego.call("transfer_object", **deliv_kw)
        if not delivered.get("ok") and end_yaw is not None and transport_held(await ego.summary()) is None:
            deliv_kw.pop("approach_yaw_rad", None)
            deliv_kw.pop("approach_tol_deg", None)
            delivered = await ego.call("transfer_object", **deliv_kw)
        if not delivered.get("ok"):
            snap = await ego.summary()
            return make_result(
                "partial" if progressed else (delivered.get("status") or "blocked"),
                f"Failed to deliver loaded container {cid}: {delivered.get('message') or ''}",
                facts=facts, remaining=[dict(data)], held_after=transport_held(snap),
            )
        deliv_id = delivered.get("object")
        if not deliv_id:
            res_list = delivered.get("results") or ()
            if res_list and isinstance(res_list[0], dict) and res_list[0].get("object"):
                deliv_id = res_list[0]["object"]
        if not deliv_id:
            for fct in reversed(delivered.get("facts") or ()):
                src_id = (fct.get("source") or {}).get("id") if isinstance(fct, dict) else None
                if src_id:
                    deliv_id = src_id
                    break
        if deliv_id:
            cid = deliv_id
        await transport_sleep(ego, 0.5)
        await transport_observe(ego)
    facts.append(make_fact(
        f"Delivered loaded container {cid} to destination.",
        "commanded", {"method": "ego.call", "id": cid},
    ))

    # Post-delivery verification gate (unconditional so disturbed payloads are caught before unload or finish).
    snap_post = await ego.summary()
    deliv_ok, deliv_err = _pack_verify_delivery(
        snap_post, dest_sel, cid, dest_offset, len(items), orig_cat, orig_fp,
        packed_slots=packed_slots,
    )
    if not deliv_ok and any(k in (deliv_err or "") for k in ("observed inside", "shifted")):
        try:
            await ego.inspect(cid)
        except Exception:  # noqa: BLE001
            pass
        await transport_observe(ego)
        snap_post = await ego.summary()
        deliv_ok, deliv_err = _pack_verify_delivery(
            snap_post, dest_sel, cid, dest_offset, len(items), orig_cat, orig_fp,
            packed_slots=packed_slots,
        )
    if not deliv_ok:
        return make_result(
            "partial",
            f"Delivery verification failed: {deliv_err}.",
            facts=facts, remaining=[dict(data)], held_after=transport_held(snap_post),
        )

    # Phase 3: Optional unloading after delivery.
    for i, u_entry in enumerate(unload_list):
        u_kw = {
            "object": u_entry["object"],
            "destination": u_entry["destination"],
            "relation": "on",
            "fit": u_entry["fit"],
            "attempts": attempts,
        }
        if "offset" in u_entry:
            u_kw["offset"] = u_entry["offset"]
            u_kw["fit"] = "given"
        ures = await ego.call("transfer_object", **u_kw)
        if not ures.get("ok"):
            snap = await ego.summary()
            return make_result(
                "partial",
                f"Failed to unload item {i + 1}: {ures.get('message') or ''}",
                facts=facts, remaining=[dict(data)], held_after=transport_held(snap),
            )
        facts.append(make_fact(f"Unloaded item {i + 1} to destination.", "commanded", {"method": "ego.call"}))

    # Phase 4: Optional empty container return (verify container is actually on dest_sel to avoid ID-churn mistakes).
    if return_spec is not None:
        snap = await ego.summary()
        ret_sel = None
        cid_on_dest = {"id": cid, "on": dest_sel, "on_evidence": "allow_inferred"}
        if resolve_selector(snap, {"id": cid})["selected"] is not None:
            row = resolve_selector(snap, {"id": cid})["selected"]
            dest_cands = resolve_selector(snap, dest_sel)["candidates"]
            if dest_cands and support_matches(row, dest_cands, allow_inferred=True):
                ret_sel = {"id": cid}
        if ret_sel is None:
            base_sel = {"on": dest_sel, "on_evidence": "allow_inferred"}
            if orig_cat:
                base_sel["category"] = [orig_cat]
            cands = resolve_selector(snap, base_sel)["candidates"]
            if orig_fp is not None:
                fp_matches = [
                    r for r in cands
                    if (sz := (r.get("extentM") or r.get("sizeM") or ())) and len(sz) >= 2
                    and abs(max(float(sz[0]), float(sz[1])) - orig_fp) <= 0.06
                ]
                if fp_matches:
                    cands = fp_matches
            if orig_color:
                col_matches = [r for r in cands if r.get("color") == orig_color]
                if col_matches:
                    cands = col_matches
            if len(cands) == 1:
                ret_sel = {"id": cands[0]["id"]}
            elif len(cands) > 1:
                return make_result(
                    "ambiguous",
                    "Multiple matching containers found on destination for return_to; select one by id.",
                    facts=facts, candidates=cands, remaining=[dict(data)], held_after=transport_held(snap),
                )
            else:
                ret_sel = base_sel
        r_kw = {
            "object": ret_sel,
            "destination": return_spec["support"],
            "relation": "on",
            "fit": "given",
            "attempts": attempts,
        }
        if "offset" in return_spec:
            r_kw["offset"] = return_spec["offset"]
        elif "at" in return_spec:
            r_kw["spot"] = return_spec["at"]
        elif orig_xy is not None:
            r_kw["spot"] = orig_xy
        rres = await ego.call("transfer_object", **r_kw)
        if not rres.get("ok"):
            snap = await ego.summary()
            return make_result(
                "partial",
                f"Failed to return empty container: {rres.get('message') or ''}",
                facts=facts, remaining=[dict(data)], held_after=transport_held(snap),
            )
        facts.append(make_fact("Returned empty container to return support.", "commanded", {"method": "ego.call"}))

    snap = await ego.summary()
    return make_result(
        "complete", "Completed pack, loaded delivery, and requested post-delivery steps.",
        facts=facts, held_after=transport_held(snap),
    )

async def transport_sleep(ego, seconds, advisory=True):
    """Let world time pass. An advisory wait that times out is not a skill failure."""
    if not advisory:
        await ego.sleep(seconds)
        return
    try:
        await ego.sleep(seconds)
    except Exception as exc:  # noqa: BLE001 - advisory wait
        ego.log(f"sleep {seconds} s cut short: {str(exc)[:100]}")

async def transport_finish(ego, receipt, wait, polls, job_wait):
    """Run a receipt and poll while it is still running."""
    job = await ego.run(receipt, wait_s=wait)
    for _ in range(polls):
        if job.get("state") != "running":
            break
        job = await ego.job(job["id"], job_wait)
    return job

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

async def _pack_approach_broadside(ego, dest_sel):
    """Best-effort pre-positioning to destination's nearest broadside so loaded reach is minimal."""
    snap = await ego.summary()
    dest = resolve_selector(snap, dest_sel).get("selected")
    if dest is None:
        return
    pos = dest.get("position") or ()
    size = dest.get("extentM") or dest.get("sizeM") or ()
    me = snap.get("self") or {}
    if len(pos) < 2 or len(size) < 2 or not (_finite_number(me.get("x")) and _finite_number(me.get("y"))):
        return
    sx, sy = float(size[0]), float(size[1])
    if max(sx, sy) < 0.45:
        return
    cx, cy = float(pos[0]), float(pos[1])
    mx, my = float(me["x"]), float(me["y"])
    yaw = math.radians(float(dest.get("yawDeg") or 0.0))
    c, s = math.cos(yaw), math.sin(yaw)
    hx, hy = sx / 2.0, sy / 2.0
    # Broadside normal faces across the shorter horizontal dimension to minimize arm reach to centre.
    if sx >= sy:
        ly_me = -s * (mx - cx) + c * (my - cy)
        signs = (1.0, -1.0) if ly_me >= 0.0 else (-1.0, 1.0)
        stand = hy + 0.56
        normals = [(0.0, sg * stand) for sg in signs]
    else:
        lx_me = c * (mx - cx) + s * (my - cy)
        signs = (1.0, -1.0) if lx_me >= 0.0 else (-1.0, 1.0)
        stand = hx + 0.56
        normals = [(sg * stand, 0.0) for sg in signs]
    held_cur = transport_held(snap)
    skip_ids = {held_cur} if held_cur not in (None, "unknown") else ()
    boxes = transport_support_boxes(snap.get("objects") or (), exclude_ids=skip_ids)
    for lx, ly in normals:
        wx = cx + c * lx - s * ly
        wy = cy + s * lx + c * ly
        if math.hypot(wx - mx, wy - my) <= 0.30:
            return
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
            return

def _pack_verify_delivery(snap, dest_sel, cid, dest_offset, item_count, orig_cat, orig_fp, packed_slots=()):
    """Verify delivered container sits near requested destination offset and retains inner items before unload."""
    dest = resolve_selector(snap, dest_sel).get("selected")
    if dest is None or not dest.get("position"):
        return False, "Destination support could not be resolved; delivery cannot be verified"
    dpos = dest["position"]
    dyaw = math.radians(float(dest.get("yawDeg") or 0.0))
    c, s = math.cos(dyaw), math.sin(dyaw)
    ox, oy = float(dest_offset[0]), float(dest_offset[1])
    target_xy = (float(dpos[0]) + c * ox - s * oy, float(dpos[1]) + s * ox + c * oy)
    container = resolve_selector(snap, {"id": cid}).get("selected")
    if container is None:
        all_on_dest = [
            r for r in (snap.get("objects") or ())
            if r.get("id") != dest["id"] and r.get("existence", 1.0) >= 0.5 and r.get("position")
            and support_matches(r, [dest], allow_inferred=True)
        ]
        if orig_fp is not None:
            fp_all = [
                r for r in all_on_dest
                if (sz := (r.get("extentM") or r.get("sizeM") or ())) and len(sz) >= 2
                and abs(max(float(sz[0]), float(sz[1])) - orig_fp) <= 0.06
            ]
            cands = [r for r in fp_all if not orig_cat or r.get("category") == orig_cat] or fp_all
        else:
            cands = [r for r in all_on_dest if not orig_cat or r.get("category") == orig_cat]
        if len(cands) == 1:
            container = cands[0]
    if container is None or not container.get("position"):
        return False, f"Delivered container {cid} was not observed at destination; delivery cannot be verified"
    cpos = container["position"]
    err_m = math.hypot(float(cpos[0]) - target_xy[0], float(cpos[1]) - target_xy[1])
    if err_m > 0.095:
        return False, f"Delivered container {container['id']} landed {err_m:.3f} m from target offset (limit 0.095 m)"
    csize = container.get("extentM") or container.get("sizeM") or ()
    if len(csize) >= 2 and len(cpos) >= 3 and item_count > 0:
        csx, csy = float(csize[0]), float(csize[1])
        c_area = csx * csy
        hx, hy = csx / 2.0 + 0.03, csy / 2.0 + 0.03
        cyaw = math.radians(float(container.get("yawDeg") or 0.0))
        cc, cs = math.cos(cyaw), math.sin(cyaw)
        inside_pts = []
        for row in snap.get("objects") or ():
            if row.get("id") in (container["id"], dest["id"]) or row.get("existence", 1.0) < 0.5:
                continue
            rpos = row.get("position") or ()
            if len(rpos) < 3 or float(rpos[2]) < float(cpos[2]) - 0.04 or float(rpos[2]) > float(cpos[2]) + 0.28:
                continue
            rsz = row.get("extentM") or row.get("sizeM") or ()
            if len(rsz) >= 2 and float(rsz[0]) * float(rsz[1]) >= c_area * 0.92:
                continue
            dx, dy = float(rpos[0]) - float(cpos[0]), float(rpos[1]) - float(cpos[1])
            lx, ly = cc * dx + cs * dy, -cs * dx + cc * dy
            if abs(lx) <= hx and abs(ly) <= hy:
                inside_pts.append((lx, ly))
        if len(inside_pts) < item_count:
            return False, f"Only {len(inside_pts)} of {item_count} packed item(s) observed inside {container['id']} after delivery"
        if packed_slots:
            best_worst = math.inf
            for sign in (1.0, -1.0):
                unused = list(range(len(inside_pts)))
                worst_err = 0.0
                for sx_t, sy_t in packed_slots:
                    if not unused:
                        worst_err = math.inf
                        break
                    best_i = min(unused, key=lambda idx_p: math.hypot(sign * inside_pts[idx_p][0] - sx_t,
                                                                      sign * inside_pts[idx_p][1] - sy_t))
                    err_p = math.hypot(sign * inside_pts[best_i][0] - sx_t, sign * inside_pts[best_i][1] - sy_t)
                    unused.remove(best_i)
                    worst_err = max(worst_err, err_p)
                best_worst = min(best_worst, worst_err)
            if best_worst > 0.055:
                return False, f"Packed item shifted {best_worst:.3f} m from assigned slot inside {container['id']}"
    return True, None

def _pack_clamp_slot(container, slot, item_obj=None):
    """Clamp caller-supplied local slot safely inside the container's usable interior margin."""
    size = container.get("extentM") or container.get("sizeM") or ()
    if len(size) < 2 or not (_finite_number(size[0]) and _finite_number(size[1])):
        return [round(float(slot[0]), 3), round(float(slot[1]), 3)]
    isz = (item_obj or {}).get("extentM") or (item_obj or {}).get("sizeM") or ()
    item_half = (
        max(float(isz[0]), float(isz[1])) / 2.0
        if len(isz) >= 2 and _finite_number(isz[0]) and _finite_number(isz[1]) else 0.0
    )
    margin = max(0.08, item_half + 0.025)
    max_x = max(0.0, float(size[0]) / 2.0 - margin)
    max_y = max(0.0, float(size[1]) / 2.0 - margin)
    cx = max(-max_x, min(max_x, float(slot[0])))
    cy = max(-max_y, min(max_y, float(slot[1])))
    return [round(cx, 3), round(cy, 3)]

async def run(ego, params) -> dict:
    """Pack items into a container, carry the loaded container to destination, and optionally unload/return."""
    return await transport_pack_and_carry_run(ego, params)
