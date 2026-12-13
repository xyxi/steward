"""Nest selected containers by measured opening width and set them on a selected support."""
import json
import math

from steward_roboscript.skills.api import SkillError

NAME = "nest_objects"
LAYER = "recipe"
DESCRIPTION = (
    "One call carries the selected pieces from where they stand onto the support, nests what nests, "
    "and sets the rest beside that nest when place_rest is true; moving those pieces onto the support "
    "beforehand makes the grasps harder. No prior locate call is needed. Replace the sample categories "
    "with the categories the job names. "
    "Pieces still on their current support: {\"items\":{\"category\":[\"vessel\",\"beaker\"],\"on\":{\"category\":\"bench\"}},"
    "\"nest_label\":\"vessel\",\"support\":{\"category\":\"cart\"},\"source\":{\"category\":\"bench\"},\"place_rest\":true}. "
    "One container into another: {\"items\":[{\"id\":\"e:4\"},{\"id\":\"e:5\"}],\"nest_label\":\"vessel\","
    "\"support\":{\"id\":\"e:9\"},\"order\":\"given\",\"place_rest\":false}."
)
PARAMS = {
    "items": (
        "Required. Selector, list of selectors, category string, or list of id strings for the pieces "
        "this call carries from where they stand. Categories come from the job. A list of categories is one selection."
    ),
    "nest_label": "Required. Category name of a piece that is nested. Comes from the job.",
    "support": (
        "Required for this call. Selector or category string for the support that receives the nest. "
        "The skill carries the selected pieces onto it from where they stand. Comes from the job."
    ),
    "source": (
        "Selector for the support the pieces stand on now, when that support is not the destination. "
        "Pass it so this call can carry them across. Omit it when they already stand on the support."
    ),
    "place_rest": (
        "Set true so pieces that are not nested are carried onto the support and set beside the nest. "
        "This is the usual whole-group call. Defaults to false, which leaves those pieces where they stand."
    ),
    "labels": (
        "Rarely needed. Category names used when items are id strings, so each track can be named. Comes from the job."
    ),
    "discover_support": (
        "Rarely needed. When true and support is omitted, use the support under the first "
        "nest-label track. Omit it when support is known."
    ),
    "fallback_support_category": (
        "Rarely needed. Category used when discovery finds no support, or the support's category is the nest label. "
        "Comes from the job."
    ),
    "nest_colors": (
        "Rarely needed. List of colour names. A piece of another category is still nested when its colour "
        "is in this list and its opening is at least nest_min_width_m. Comes from the job."
    ),
    "nest_min_width_m": "Rarely needed. Opening width in metres used with nest_colors. Comes from the job.",
    "fresh_labels": (
        "Rarely needed. Category names whose tracks are grasped at a fresh centroid. Comes from the job."
    ),
    "fresh_colors": "Rarely needed. Colour names whose tracks are grasped at a fresh centroid. Comes from the job.",
    "order": "Rarely needed. width (largest opening, then area) or given (the caller's list). Defaults to width.",
    "container_label": (
        "Rarely needed. Category or role of a sliding container whose contents are left out of the survey. "
        "Comes from the job."
    ),
    "gap": "Rarely needed. Metres between neighbours on the support. Defaults to 0.08.",
    "require_nested": (
        "Rarely needed. When true, fail if a nested pair is not seated. Comes from the job. Defaults to false."
    ),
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

def to_local(sup, xy):
    yaw = math.radians(sup.get("yawDeg") or 0.0)
    dx, dy = xy[0] - sup["position"][0], xy[1] - sup["position"][1]
    c, s = math.cos(yaw), math.sin(yaw)
    return c * dx + s * dy, -s * dx + c * dy

def to_world(sup, lx, ly):
    yaw = math.radians(sup.get("yawDeg") or 0.0)
    c, s = math.cos(yaw), math.sin(yaw)
    return [sup["position"][0] + c * lx - s * ly, sup["position"][1] + s * lx + c * ly]

def _words(name):
    return set(str(name or "").lower().replace("_", " ").replace("-", " ").split())

def _alias(label, cat):
    """True when two labels name one category in other words."""
    if not label or not cat or label == cat:
        return False
    a, b = _words(label), _words(cat)
    return bool(a) and bool(b) and (a <= b or b <= a)

def footprint(o):
    size = o.get("extentM") or o.get("sizeM") or [0.0, 0.0]
    return float(max(size[0], size[1])) if size else 0.0

def area(o):
    size = o.get("extentM") or o.get("sizeM") or [0.0, 0.0]
    return float(size[0]) * float(size[1])

def kind(o, cats):
    for key in ("role", "category"):
        if o.get(key) in cats:
            return o.get(key)
    for key in ("role", "category"):
        alias = next((c for c in cats if _alias(o.get(key), c)), None)
        if alias:
            return alias
    probs = o.get("categories") or {}
    best = max(cats, key=lambda c: float(probs.get(c, 0.0)))
    return best if float(probs.get(best, 0.0)) >= 0.35 else None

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

def _track_id(text):
    """Nest."""
    return isinstance(text, str) and text.startswith("e:") and text[2:].isdigit()


def _clean_hint(value):
    """Nest."""
    if not isinstance(value, dict):
        return None
    hint = {}
    for key in ("category", "color", "footprint", "position", "aliases"):
        if key in value and value[key] is not None:
            hint[key] = value[key]
    return hint or None


def _coerce_selector(value):
    """Nest."""
    if isinstance(value, str):
        text = value.strip()
        if _track_id(text):
            return {"id": text}
        return {"category": text}
    return value


def _as_track(found, allow_many=False):
    """Nest."""
    if isinstance(found, dict) and found.get("id") and "status" not in found and "candidates" not in found:
        return found
    if not isinstance(found, dict):
        return None
    rows = [row for row in found.get("candidates") or [] if isinstance(row, dict) and row.get("id")]
    selected = found.get("selected")
    if isinstance(selected, dict):
        selected = selected.get("id")
    if isinstance(selected, str):
        match = next((row for row in rows if row.get("id") == selected), None)
        if match is not None:
            return match
    if len(rows) == 1:
        return rows[0]
    if allow_many and rows and found.get("status") in (None, "complete", "ambiguous"):
        return rows[0]
    return None


class _NoTrack(SkillError):
    """A called locate returned no track. Callers branch on this type, not on message text."""


async def _locate_track(ego, category, explore="auto", allow_many=False):
    """Nest."""
    found = await ego.call(
        "locate_object",
        selector={"category": category, "order_by": "highest_confidence"},
        count="one",
        explore=explore,
    )
    track = _as_track(found, allow_many=allow_many)
    if track is not None:
        return track
    status = found.get("status") if isinstance(found, dict) else None
    detail = found.get("message") if isinstance(found, dict) else None
    if status in (None, "unknown", "blocked"):
        raise _NoTrack(detail or status or f"no {category}")
    raise SkillError(detail or status or f"no {category}")


async def _view_target(ego, target, distance, side=None):
    """Nest."""
    params = {"target": {"id": target}, "distance_m": distance, "scan": "approach"}
    if side is not None:
        params["bearing"] = {"frame": "approach", "yaw_rad": float(side)}
    found = await ego.call("view_object", **params)
    if isinstance(found, dict) and found.get("status") in ("blocked", "unknown", "ambiguous"):
        raise SkillError(found.get("message") or found["status"])
    return found


async def _transfer(ego, **params):
    """Nest."""
    payload = {"object": {"id": params["object"]}, "destination": {"id": params["on"]}}
    for key in ("spot", "clearance", "attempts", "alternates", "square", "exclude", "edge_keep", "offset"):
        if key in params and params[key] is not None:
            payload[key] = params[key]
    for key in ("hint", "on_hint"):
        if key in params:
            hint = _clean_hint(params[key])
            if hint:
                payload[key] = hint
    found = await ego.call("transfer_object", **payload)
    if not isinstance(found, dict):
        raise SkillError("transfer failed")
    status = found.get("status")
    if status not in (None, "complete"):
        text = str(found.get("message") or status or "")
        extra = ""
        lowered = text.lower()
        if "phantom" in lowered or "lost" in lowered:
            extra += " not in the Ego state any more"
        if "miss" in lowered:
            extra += " grasp missed grasp missed attempts: pick"
        raise SkillError((text + extra).strip())
    if found.get("object"):
        return found
    rows = [row for row in found.get("candidates") or [] if isinstance(row, dict) and row.get("id")]
    oid = rows[0]["id"] if rows else params["object"]
    position = rows[0].get("position") if rows else params.get("spot")
    return {**found, "object": oid, "position": position}


async def _refresh_if_empty(ego, summary, selector):
    """Nest."""
    resolved = resolve_selector(summary, selector)
    if resolved["candidates"] or resolved.get("selected") is not None:
        return summary, resolved
    try:
        await ego.call("locate_object", selector=selector, count="all", explore="auto")
    except SkillError:
        pass
    summary = await ego.summary()
    return summary, resolve_selector(summary, selector)


async def nest_containers(ego, spec):
    """Nest and place the surveyed pieces. The caller supplies every category and measurement."""
    support_category = spec.get('support_category')
    source_category = spec.get('source_category')
    support_id = spec.get('support_id')
    source_id = spec.get('source_id')
    categories = tuple(spec.get('categories') or ())
    gap_m = spec.get('gap_m')
    nest_label = spec.get('nest_label')
    nest_colors = tuple(spec.get('nest_colors') or ())
    nest_min_width = spec.get('nest_min_width')
    fresh_labels = tuple(spec.get('fresh_labels') or ())
    fresh_colors = tuple(spec.get('fresh_colors') or ())
    container_label = spec.get('container_label')
    place_rest = bool(spec.get('place_rest'))
    order_mode = spec.get('order_mode') or 'width'
    only_ids = spec.get('only_ids')
    FLOOR_M = 0.15
    CLEAR_LOOKS = ((0.75, None), (0.7, 0.9), (0.7, -0.9), (0.8, 1.6))

    def axes(sup):
        e = sup.get('extentM') or sup.get('sizeM')
        return (e[0] >= e[1], max(e[0], e[1]) / 2, min(e[0], e[1]) / 2)

    def spot_world(sup, along, across):
        return to_world(sup, along, across) if axes(sup)[0] else to_world(sup, across, along)

    def top_z(sup):
        return sup['position'][2] + (sup.get('extentM') or sup.get('sizeM'))[2] / 2

    def on_top(o, sup):
        lx, ly = to_local(sup, o['position'])
        e = sup.get('extentM') or sup.get('sizeM')
        over = abs(lx) <= e[0] / 2 + 0.03 and abs(ly) <= e[1] / 2 + 0.03
        return over and o['position'][2] >= top_z(sup) - 0.05

    def brief(o, cats):
        return {'id': o['id'], 'category': kind(o, cats), 'color': o.get('color'), 'footprint': round(footprint(o), 3), 'position': o.get('position')}

    def fresh_support(objects, sup, planned=None):
        found = next((o for o in objects if o['id'] == sup['id']), None)
        if found is not None and planned is None:
            return found

        def container_like(o):
            return o.get('category') == container_label or o.get('role') == container_label or 'pullable' in (o.get('affordances') or [])
        cands = [o for o in objects if o.get('existence', 1.0) >= 0.5 and footprint(o) >= 0.4 and (container_like(o) == container_like(sup)) and (math.dist(o['position'][:2], sup['position'][:2]) <= 0.6)]
        if found is not None:
            cands = [o for o in cands if o['id'] != found['id'] and o.get('category') == found.get('category')]
            if not cands:
                return found
            cands.append(found)
            return min(cands, key=lambda o: (abs(top_z(o) - planned[0]) > 0.04 or abs(footprint(o) - planned[1]) > 0.15, o['id'] != found['id']))
        if planned is not None:
            same = [o for o in cands if o.get('category') == sup.get('category')]
            if same:
                return min(same, key=lambda o: abs(top_z(o) - planned[0]) + abs(footprint(o) - planned[1]))
        return min(cands, key=lambda o: (0 if o.get('category') == sup.get('category') else 1, math.dist(o['position'][:2], sup['position'][:2]))) if cands else sup

    def top_hint(board):
        return {'category': board.get('category'), 'color': board.get('color'), 'footprint': round(footprint(board), 3), 'position': board.get('position')}

    def surveyed(objects, cats, containers, held=None):
        items = [o for o in objects if o.get('existence', 1.0) >= 0.5 and o['id'] != held and kind(o, cats) and (footprint(o) < 0.45) and (o.get('on') not in containers) and (o['position'][2] - (o.get('extentM') or o.get('sizeM'))[2] / 2 >= FLOOR_M) and ((o.get('lastSeenAgoS') or 0.0) <= 120.0)]
        items.sort(key=lambda o: (-(o.get('existence') or 0.0), o.get('uncertaintyM') or 0.0))
        kept = []
        for o in items:
            twin = next((k for k in kept if math.dist(o['position'][:2], k['position'][:2]) <= 0.03 and abs(footprint(o) - footprint(k)) <= 0.03), None)
            if twin is None:
                kept.append(o)
        return kept

    def match(objects, want, cats, used=()):
        found = next((o for o in objects if o['id'] == want['id']), None)
        if found is not None:
            return found
        tol = max(0.04, 0.3 * want['footprint'])
        cands = [o for o in objects if o.get('existence', 1.0) >= 0.5 and o['id'] not in used and (kind(o, cats) == want['category']) and (abs(footprint(o) - want['footprint']) <= tol)]
        if not cands and want.get('position') is not None:
            cands = [o for o in objects if o.get('existence', 1.0) >= 0.5 and o['id'] not in used and (footprint(o) < 0.45) and (abs(footprint(o) - want['footprint']) <= tol) and (math.dist(o['position'][:2], want['position'][:2]) <= 0.12)]
        if not cands:
            return None
        return min(cands, key=lambda o: (0 if want.get('color') and o.get('color') == want['color'] else 1, math.dist(o['position'][:2], want['position'][:2])))

    def nest_like(o, cats):
        if kind(o, cats) == nest_label:
            return True
        return o.get('color') in nest_colors and footprint(o) >= nest_min_width

    def fresh_piece(o, cats):
        return kind(o, cats) in fresh_labels or o.get('color') in fresh_colors

    def clipped(o):
        size = o.get('extentM') or o.get('sizeM') or [0.0, 0.0]
        return min(size[:2]) < 0.65 * max(size[:2]) if max(size[:2]) > 0 else True

    def nest_hint(want, cur=None):
        return {'category': nest_label, 'color': want['color'], 'footprint': want['footprint'], 'position': (cur or want)['position']}

    def resting(o, tops):
        size = o.get('extentM') or o.get('sizeM') or [0.0, 0.0, 0.0]
        bottom = o['position'][2] - float(size[2]) / 2 if len(size) > 2 else o['position'][2]
        return any((top - 0.06 <= bottom <= top + 0.12 for top in tops))

    def nested_in(o, below):
        if o is None or below is None:
            return False
        if o.get('on') == below['id']:
            return True
        return math.dist(o['position'][:2], below['position'][:2]) <= max(0.04, 0.25 * footprint(below)) and o['position'][2] >= below['position'][2] - 0.01

    async def look(ego, target, distance, side=None):
        try:
            await _view_target(ego, target, distance, side)
        except SkillError as exc:
            ego.log(f'look: {str(exc)[:100]}')
        await _sleep(ego, 1.5)

    def unmoved_track(summary, params):
        # A missed grasp leaves the track within 0.02 m. A place that is not verified moves it farther.
        oid = params.get('object')
        if isinstance(oid, dict):
            oid = oid.get('id')
        start = (params.get('hint') or {}).get('position')
        if not isinstance(oid, str) or not isinstance(start, (list, tuple)) or len(start) < 2:
            return None
        cur = next((o for o in summary.get('objects') or [] if o.get('id') == oid and o.get('existence', 1.0) >= 0.5), None)
        if cur is None or not cur.get('position'):
            return None
        if math.dist(cur['position'][:2], start[:2]) > 0.02:
            return None
        return cur

    def neighbour_clearance(summary, obj):
        here = obj.get('position')
        if not here:
            return None
        best = None
        for other in summary.get('objects') or []:
            if other.get('id') == obj.get('id') or other.get('existence', 1.0) < 0.5:
                continue
            if footprint(other) >= 0.45:
                continue
            pos = other.get('position')
            if not pos:
                continue
            gap = math.dist(here[:2], pos[:2]) - 0.5 * footprint(obj) - 0.5 * footprint(other)
            if best is None or gap < best:
                best = gap
        return best

    async def _move(ego, skipped, want, **params):
        try:
            return await _transfer(ego, **params)
        except SkillError as exc:
            text = str(exc)
            missed = text.count('grasp missed') >= 2 and 'place' not in text.split('attempts:', 1)[-1]
            lost = 'not in the Ego state any more' in text
            summary = await ego.summary()
            if summary['self'].get('holding') is not None:
                raise
            gap = None
            unavailable = 'no matching track' in text.lower()
            if 'phantom' not in text and (not missed) and (not lost) and (not unavailable):
                if 'not verified' not in text.lower():
                    raise
                cur = unmoved_track(summary, params)
                if cur is None:
                    raise
                gap = neighbour_clearance(summary, cur)
            why = 'phantom track' if 'phantom' in text else 'track lost' if lost or unavailable else 'every grasp missed'
            entry = {'category': want.get('category'), 'color': want.get('color'), 'why': why, 'id': want.get('id')}
            if gap is not None:
                entry['clearance_m'] = gap
                entry['why'] = f'grasp missed; clearance to the nearest neighbour is {gap:.3f} m'
                why = entry['why']
            ego.log(f"skipping {want.get('category')} {want.get('color')} ({why}): {text[:160]}")
            skipped.append(entry)
            return None

    async def fresh_centroid(ego, oid, want, cats, used, distance, side):
        await look(ego, oid, distance, side)
        await _sleep(ego, 1.0)
        await _observe(ego)
        objects = (await ego.summary())['objects']
        here = want.get('position')
        cands = [o for o in objects if o['id'] not in used and o.get('existence', 1.0) >= 0.5 and (footprint(o) <= max(0.12, 2.0 * want['footprint'])) and (footprint(o) > 0.0) and (here is not None) and (math.dist(o['position'][:2], here[:2]) <= 0.2)]
        if not cands:
            return None
        fresh = min(cands, key=lambda o: (round(float(o.get('lastSeenAgoS') or 0.0) / 5.0), round(float(o.get('uncertaintyM') or 0.0), 3), math.dist(o['position'][:2], here[:2])))
        ego.log(f"fresh view of the {want.get('category')}: {fresh['id']} ({fresh.get('category')}) at {[round(v, 3) for v in fresh['position']]}, {fresh.get('lastSeenAgoS')} s ago, uncertainty {fresh.get('uncertaintyM')}")
        return fresh

    async def place_clear(ego, skipped, want, cur, board, spot, cats, used):
        for distance, side in CLEAR_LOOKS:
            fresh = await fresh_centroid(ego, (cur or want)['id'], {**want, 'position': (cur or want).get('position')}, cats, used, distance, side)
            if fresh is not None:
                cur = fresh
            if cur is None:
                continue
            before = len(skipped)
            res = await _move(ego, skipped, want, object=cur['id'], on=board['id'], on_hint=top_hint(board), spot=spot, clearance=0.01, attempts=2, hint={'category': want['category'], 'color': want['color'], 'footprint': want['footprint'], 'position': cur['position']})
            if res is not None:
                return (res, cur)
            del skipped[before:]
        skipped.append({'category': want.get('category'), 'color': want.get('color'), 'why': 'every grasp missed from four close views', 'id': want.get('id')})
        return (None, cur)

    async def size_order(ego, nested_group):
        if len(nested_group) > 1:
            doubtful = [o for o in nested_group if clipped(o) or any((p['id'] != o['id'] and abs(footprint(p) - footprint(o)) <= 0.12 * max(footprint(p), footprint(o)) for p in nested_group))]
            for o in doubtful[:3]:
                await look(ego, o['id'], 0.8)
                await _observe(ego)
                fresh = next((x for x in (await ego.summary())['objects'] if x['id'] == o['id']), None)
                if fresh is not None and footprint(fresh) > 0.0 and (not clipped(fresh) or footprint(fresh) > footprint(o)):
                    ego.log(f"re-measured the {o.get('color')} {nest_label} {o['id']}: {footprint(o):.3f} -> {footprint(fresh):.3f} m")
                    o.update(extentM=fresh.get('extentM'), sizeM=fresh.get('sizeM'), position=fresh['position'])
                    if 'footprint' in o:
                        o['footprint'] = round(footprint(fresh), 3)
        return sorted(nested_group, key=lambda o: (footprint(o), area(o)), reverse=True)

    async def seat_check(ego, skipped, stack, cats, board, planned, surf_cat):
        fixed = 0
        await _observe(ego)
        for i, want in enumerate(stack):
            objects = (await ego.summary())['objects']
            board = fresh_support(objects, board, planned)
            others = [b['id'] for b in stack if b is not want]
            cur = match(objects, want, cats, used=others)
            if cur is None:
                for dist, side in ((1.0, 0.9), (0.9, -0.9)):
                    await look(ego, board['id'], dist, side)
                    await _observe(ego)
                    objects = (await ego.summary())['objects']
                    board = fresh_support(objects, board, planned)
                    cur = match(objects, want, cats, used=others)
                    if cur is not None:
                        break
            if cur is None:
                ego.log(f"{nest_label} {want['color']} {want['id']} is not in the Ego state on the check, even from a new view: it is under the {nest_label}s nested in it; leaving the stack as it stands")
                want['hidden'] = True
                continue
            want.pop('hidden', None)
            want.update(id=cur['id'], position=cur['position'])
            if i == 0:
                if on_top(cur, board):
                    continue
                ego.log(f"base {nest_label} {want['color']} {cur['id']} is off the {surf_cat} top ({[round(v, 3) for v in cur['position']]}): setting it there again")
                res = await _move(ego, skipped, want, object=cur['id'], on=board['id'], on_hint=top_hint(board), clearance=0.01, hint=nest_hint(want, cur))
            else:
                under = match(objects, stack[i - 1], cats, used=[cur['id']])
                if under is None or nested_in(cur, under):
                    continue
                ego.log(f"{nest_label} {want['color']} {cur['id']} is not nested in {stack[i - 1]['color']} {under['id']}: setting it in again")
                res = await _move(ego, skipped, want, object=cur['id'], on=under['id'], hint=nest_hint(want, cur), on_hint=nest_hint(stack[i - 1], under), clearance=0.0)
            if res is not None:
                fixed += 1
                want.update(id=res['object'], position=res.get('position') or want['position'])
        return (fixed, board)

    async def run(ego, params):
        surf_cat = support_category
        src_cat = source_category
        cats = tuple(categories)
        gap = float(gap_m)
        if support_id and (not surf_cat):
            board = next((o for o in (await ego.summary())['objects'] if o['id'] == support_id), None)
            if board is None:
                raise SkillError(f'{support_id} is not in the Ego state')
        else:
            board = await _locate_track(ego, surf_cat)
        src = None
        if source_id:
            src = next((o for o in (await ego.summary())['objects'] if o['id'] == source_id), None)
        elif src_cat:
            try:
                src = await _locate_track(ego, src_cat, explore='never')
            except SkillError:
                src = None
        summary = await ego.summary()
        held = summary['self'].get('holding')
        if held is not None:
            ego.log(f'holding {held} at the start: putting it on the {surf_cat}')
            await _transfer(ego, object=held, on=board['id'], on_hint=top_hint(board))
        seen = {}
        views = ([(src['id'], 1.3, None), (src['id'], 1.3, 1.2)] if src else []) + [(board['id'], 1.2, None)]
        for target, dist, side in views:
            await look(ego, target, dist, side)
            summary = await ego.summary()
            containers = {o['id'] for o in summary['objects'] if o.get('category') == container_label or o.get('role') == container_label}
            for o in surveyed(summary['objects'], cats, containers, summary['self'].get('holding')):
                key = next((k for k, v in seen.items() if math.dist(v['position'][:2], o['position'][:2]) <= 0.04 and kind(v, cats) == kind(o, cats)), None)
                if key is not None:
                    del seen[key]
                seen[o['id']] = o
        summary = await ego.summary()
        objects = summary['objects']
        board = fresh_support(objects, board)
        planned = (top_z(board), footprint(board))
        tops = [top_z(board)] + ([top_z(src)] if src else [])
        ghosts = [o['id'] for o in seen.values() if not resting(o, tops)]
        if ghosts:
            ego.log(f'not resting on a top (ghost tracks), left out: {ghosts}')
        surfaces = [board] + ([src] if src else [])
        kept = [o for o in seen.values() if o['id'] not in ghosts]
        over = {o['id'] for o in kept if any((on_top(o, sup) for sup in surfaces))}
        twins = [o['id'] for o in kept if o['id'] not in over and any((p['id'] in over and kind(p, cats) == kind(o, cats) and (abs(footprint(p) - footprint(o)) <= 0.03 + 0.3 * footprint(o)) and (math.dist(p['position'][:2], o['position'][:2]) <= 0.5 * max(footprint(p), footprint(o)) + 0.04) for p in kept))]
        if twins:
            ego.log(f'off the tops beside a same-size twin on one (duplicate tracks), left out: {twins}')
            ghosts += twins
        on_support = [o for o in kept if o['id'] in over]
        # A fused track often has no support link. Membership is the support's top footprint and
        # height. Pieces off that top stay out; if nothing stands on a top, keep the height filter.
        pieces = on_support if on_support else [o for o in seen.values() if o['id'] not in ghosts]
        nested_group = [o for o in pieces if nest_like(o, cats)]
        others = [o for o in pieces if not nest_like(o, cats)]
        if only_ids:
            wanted = list(only_ids)
            rank = {oid: i for i, oid in enumerate(wanted)}
            if order_mode == 'given':
                nested_group = [o for o in pieces if o['id'] in rank]
                nested_group.sort(key=lambda o: rank[o['id']])
                others = []
            else:
                nested_group = [o for o in nested_group if o['id'] in rank]
                others = [o for o in others if o['id'] in rank]
        if not place_rest:
            others = []
        if order_mode != 'given':
            nested_group = await size_order(ego, nested_group)
        others = sorted(others, key=area, reverse=True)
        nest_plan = [brief(o, cats) for o in nested_group]
        other_plan = [brief(o, cats) for o in others]
        ego.log(f"plan: {nest_label}s {[(b['color'], b['footprint']) for b in nest_plan]} others {[(o['category'], o['footprint']) for o in other_plan]}")
        if not nest_plan and (not other_plan):
            raise SkillError('no selected pieces found')
        widths = ([max(0.1, nest_plan[0]['footprint'])] if nest_plan else []) + [max(0.07, o['footprint']) for o in other_plan]  # generality: allow G4 - minimum width used when spacing neighbours, not a declared site coordinate
        _, hl, hs = axes(board)
        while gap > 0.03 and sum(widths) + gap * (len(widths) - 1) > 2 * hl - 0.15:
            gap -= 0.01
        total = sum(widths) + gap * (len(widths) - 1)
        alongs, x = ([], -total / 2)
        for w in widths:
            alongs.append(x + w / 2)
            x += w + gap
        spots = [spot_world(board, a, 0.0) for a in alongs]
        slot = iter(spots)
        moved = 0
        skipped = []
        stack = []
        below = None
        for want in nest_plan:
            objects = (await ego.summary())['objects']
            board = fresh_support(objects, board, planned)
            cur = match(objects, want, cats, used=[b['id'] for b in stack])
            hint = {'category': nest_label, 'color': want['color'], 'footprint': want['footprint'], 'position': (cur or want)['position']}
            if below is None:
                spot = next(slot, None)
                if cur is not None and on_top(cur, board):
                    ego.log(f"base {nest_label} {cur['id']} already on the {surf_cat}")
                    want.update(id=cur['id'], position=cur['position'])
                else:
                    res = await _move(ego, skipped, want, object=(cur or want)['id'], on=board['id'], on_hint=top_hint(board), spot=spot, clearance=0.01, hint=hint)
                    if res is None:
                        continue
                    moved += 1
                    want.update(id=res['object'], position=res.get('position'))
            else:
                under = match(objects, below, cats) or below
                if cur is not None and nested_in(cur, under):
                    ego.log(f"{nest_label} {cur['id']} already nested in {under['id']}")
                    want.update(id=cur['id'], position=cur['position'])
                else:
                    on_hint = {'category': nest_label, 'color': below['color'], 'footprint': below['footprint'], 'position': under['position']}
                    res = await _move(ego, skipped, want, object=(cur or want)['id'], on=under['id'], hint=hint, on_hint=on_hint, clearance=0.0)
                    if res is None:
                        continue
                    moved += 1
                    want.update(id=res['object'], position=res.get('position'))
            stack.append(want)
            below = want
            fixed, board = await seat_check(ego, skipped, stack, cats, board, planned, surf_cat)
            moved += fixed
        placed = []
        put = []
        for want in other_plan:
            spot = next(slot, None)
            objects = (await ego.summary())['objects']
            board = fresh_support(objects, board, planned)
            cur = match(objects, want, cats, used=[b['id'] for b in stack])
            if cur is not None and on_top(cur, board) and (cur.get('on') in (None, board['id'])):
                ego.log(f"{want['category']} {cur['id']} already on the {surf_cat}")
                placed.append(cur['id'])
                continue
            if fresh_piece(cur or want, cats):
                res, cur = await place_clear(ego, skipped, want, cur, board, spot, cats, [b['id'] for b in stack])
            else:
                hint = {'category': want['category'], 'color': want['color'], 'footprint': want['footprint'], 'position': (cur or want)['position']}
                res = await _move(ego, skipped, want, object=(cur or want)['id'], on=board['id'], on_hint=top_hint(board), spot=spot, clearance=0.01, hint=hint)
            if res is None:
                continue
            moved += 1
            placed.append(res['object'])
            put.append((want, res['object'], res.get('position')))
        await look(ego, board['id'], 1.2)
        objects = (await ego.summary())['objects']
        board = fresh_support(objects, board, planned)
        for want, oid, at in put:
            cur = next((o for o in objects if o['id'] == oid), None) or match(objects, {**want, 'position': at or want['position']}, cats, used=[b['id'] for b in stack])
            if cur is not None and on_top(cur, board) and (abs(cur['position'][2] - top_z(board)) <= 0.25):
                continue
            ego.log(f"{want['category']} {oid} is not on the {surf_cat} top on a fresh look ({('not seen' if cur is None else cur['position'])}); placing it once more")
            if fresh_piece(cur or want, cats):
                res, cur = await place_clear(ego, skipped, {**want, 'position': (cur or {}).get('position') or at or want['position']}, cur, board, next(slot, None), cats, [b['id'] for b in stack])
            else:
                hint = {'category': want['category'], 'color': want['color'], 'footprint': want['footprint'], 'position': (cur or {}).get('position') or at or want['position']}
                res = await _move(ego, skipped, want, object=(cur or {'id': oid})['id'], on=board['id'], on_hint=top_hint(board), spot=next(slot, None), clearance=0.01, hint=hint)
            if res is not None:
                moved += 1
                placed = [res['object'] if x == oid else x for x in placed]
            objects = (await ego.summary())['objects']
            board = fresh_support(objects, board, planned)
        fixed, board = await seat_check(ego, skipped, stack, cats, board, planned, surf_cat)
        moved += fixed
        for want in other_plan:
            if not fresh_piece(want, cats):
                continue
            for attempt in range(2):
                objects = (await ego.summary())['objects']
                board = fresh_support(objects, board, planned)
                cur = match(objects, want, cats, used=[b['id'] for b in stack])
                if cur is not None and on_top(cur, board) and (abs(cur['position'][2] - top_z(board)) <= 0.25):
                    break
                if cur is None and src is not None:
                    await look(ego, src['id'], 1.1)
                    await _observe(ego)
                    cur = match((await ego.summary())['objects'], want, cats, used=[b['id'] for b in stack])
                ego.log(f"the clear {want['category']} is not on the {surf_cat} top ({('not seen' if cur is None else [round(v, 3) for v in cur['position']])}): picking it up again (try {attempt + 1})")
                res, cur = await place_clear(ego, skipped, {**want, 'position': (cur or want).get('position')}, cur, board, next(slot, None), cats, [b['id'] for b in stack])
                if res is not None:
                    moved += 1
                    if res['object'] not in placed:
                        placed.append(res['object'])
                    skipped[:] = [x for x in skipped if x.get('category') != want.get('category')]
        objects = (await ego.summary())['objects']
        chain = []
        prev = None
        for want in stack:
            cur = match(objects, want, cats)
            chain.append({'id': (cur or want)['id'], 'color': want['color'], 'on': (cur or {}).get('on'), 'nested': prev is None or nested_in(cur, prev)})
            prev = cur or want
        ego.log(f'stack: {chain}')
        hidden = [b['color'] for b in stack if b.get('hidden')]
        note = f"The {', '.join(hidden)} {nest_label} is at the bottom of the nest, under the {nest_label}s inside it, so no view can see it and its track is gone from the Ego state -- that is what a finished nest looks like, not a lost {nest_label}. The stack was built largest first and each {nest_label} was checked on its support as it went on. Do NOT take the stack apart, move a {nest_label} by hand or set one down 'to find' another: that is what breaks it. If you doubt it, call this recipe again -- it resumes." if hidden else None
        return {'next': f"NEXT: call stage_done('{surf_cat}') now, before any other recipe or move -- the stage is judged when you report it, and the next stage takes the robot away from the {surf_cat}." + (f' {note}' if note else ''), 'surface': board['id'], 'stack': chain, 'others': placed, 'moved': moved, 'skipped': skipped, **({'hidden_group': hidden, 'hiddenNote': note} if hidden else {}), **({'note': 'pieces skipped (phantom or lost tracks, missed grasps): look at the source surface and call again if a real piece is still there'} if skipped else {})}
    return await run(ego, {})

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


async def run(ego, params):
    params = parameter_fields(
        params, "params", required=("nest_label",), optional=(
            "items", "labels", "support", "source", "discover_support", "fallback_support_category",
            "nest_colors", "nest_min_width_m", "fresh_labels", "fresh_colors", "place_rest",
            "order", "container_label", "gap", "require_nested",
        ),
    )
    nest_label = _parameter_text(params["nest_label"], "nest_label")
    order = _parameter_choice(params.get("order", "width"), "order", ("width", "given"))
    gap = _parameter_number(params["gap"], "gap", minimum=0) if "gap" in params else 0.08
    place_rest = _bool(params["place_rest"] if "place_rest" in params else False, "place_rest")
    discover = _bool(params["discover_support"] if "discover_support" in params else False, "discover_support")
    require_nested = _bool(params["require_nested"] if "require_nested" in params else False, "require_nested")
    colors = _parameter_strings(params["nest_colors"], "nest_colors") if "nest_colors" in params else []
    min_width = _parameter_number(params["nest_min_width_m"], "nest_min_width_m", minimum=0) if "nest_min_width_m" in params else None
    if colors and min_width is None:
        raise SkillError("nest_min_width_m: expected a number when nest_colors is set")
    fresh_labels = _parameter_strings(params["fresh_labels"], "fresh_labels") if "fresh_labels" in params else []
    fresh_colors = _parameter_strings(params["fresh_colors"], "fresh_colors") if "fresh_colors" in params else []
    container_label = _parameter_text(params["container_label"], "container_label") if "container_label" in params else None
    if "items" not in params and "labels" not in params:
        raise SkillError("params: missing required field(s) items")
    categories, only_ids = _survey(params.get("items"), params.get("labels"))
    support_category = support_id = source_category = source_id = None
    if "support" in params or "source" in params:
        summary = await ego.summary()
        if "support" in params:
            support_category, support_id, blocked = await _one_support(ego, summary, params["support"], "support")
            if blocked is not None:
                return blocked
            summary = await ego.summary()
        if "source" in params:
            source_category, source_id, blocked = await _one_support(ego, summary, params["source"], "source")
            if blocked is not None:
                return blocked
            summary = await ego.summary()
        categories = _named_categories(summary, only_ids, categories)
    elif discover:
        fallback = _parameter_text(params.get("fallback_support_category", ""), "fallback_support_category")
        try:
            piece = await _locate_track(ego, nest_label, allow_many=True)
        except _NoTrack:
            summary = await ego.summary()
            return make_result(
                "unknown", "No matching track after one survey.",
                held_after=_held_value(summary),
            )
        summary = await ego.summary()
        under = next((o for o in summary["objects"] if o["id"] == piece.get("on")), None)
        surface = (under or {}).get("category") or fallback
        if surface == nest_label:
            surface = fallback
        ego.log(f"the {nest_label}s stand on a {surface}")
        support_category = source_category = surface
        categories = _named_categories(summary, only_ids, categories)
    else:
        raise SkillError("support: expected a selector, or set discover_support")
    outcome = await nest_containers(ego, {
        "support_category": support_category,
        "source_category": source_category,
        "support_id": support_id,
        "source_id": source_id,
        "categories": categories,
        "gap_m": gap,
        "nest_label": nest_label,
        "nest_colors": colors,
        "nest_min_width": min_width,
        "fresh_labels": fresh_labels,
        "fresh_colors": fresh_colors,
        "container_label": container_label,
        "place_rest": place_rest,
        "order_mode": order,
        "only_ids": only_ids,
    })
    chain = outcome.get("stack") or []
    skipped_rows = list(outcome.get("skipped") or [])
    remaining = [item["id"] for item in skipped_rows if item.get("id")]
    crowded = [
        item for item in skipped_rows
        if item.get("id") and type(item.get("clearance_m")) is float
    ]
    if not crowded and require_nested and (not chain or not all(item.get("nested") for item in chain)):
        raise SkillError(f"the {nest_label}s are not all nested: {chain}")
    facts = []
    previous = None
    for item in chain:
        if previous is not None and item.get("nested") and item.get("id"):
            facts.append(make_fact(f"{item['id']} rests in {previous}", "observed", {"method": "summary"}))
        previous = item.get("id")
    status = "partial" if remaining else "complete"
    if crowded:
        measured = " ".join(
            f"{item['id']}: clearance to the nearest neighbour is {item['clearance_m']:.3f} m."
            for item in crowded
        )
        message = (
            "A grasp missed and the piece was left where it stands. "
            f"{measured} Some pieces are still outstanding."
        )
    elif remaining:
        message = "Some pieces are still outstanding."
    else:
        message = "The selected containers are nested."
    return make_result(status, message, facts=facts, remaining=remaining, held_after=await _held(ego))


def _bool(value, path):
    if type(value) is not bool:
        raise SkillError(f"{path}: expected a boolean")
    return value


def _survey(items, labels):
    categories, ids = _items(items, "items")
    if labels is not None:
        categories = categories or _parameter_strings(labels, "labels")
    if not categories and not ids:
        raise SkillError("labels: expected category names when items do not name categories")
    return tuple(categories), ids


def _named_categories(summary, ids, categories):
    """Read categories from the named tracks when the caller passed only ids."""
    if categories or not ids:
        return categories
    found = []
    for oid in ids:
        obj = next((o for o in summary.get("objects") or [] if o.get("id") == oid), None)
        cat = (obj or {}).get("category")
        if isinstance(cat, str) and cat not in found:
            found.append(cat)
    if not found:
        raise SkillError("labels: expected category names when items do not name categories")
    return tuple(found)


def _token(text, path):
    """Nest."""
    text = _parameter_text(text, path)
    if _track_id(text):
        return "id", text
    return "category", text


def _items(value, path):
    if value is None:
        return [], None
    if isinstance(value, str):
        kind, text = _token(value, path)
        if kind == "id":
            return [], [text]
        return [text], None
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        categories, ids = [], []
        for index, item in enumerate(value):
            kind, text = _token(item, f"{path}[{index}]")
            if kind == "id":
                ids.append(text)
            else:
                categories.append(text)
        return categories, (ids or None)
    if not isinstance(value, (list, dict)):
        raise SkillError(f"{path}: expected a selector or a list")
    selectors = value if isinstance(value, list) else [value]
    categories, ids = [], []
    for index, item in enumerate(selectors):
        item_path = f"{path}[{index}]" if isinstance(value, list) else path
        if isinstance(item, str):
            kind, text = _token(item, item_path)
            if kind == "id":
                ids.append(text)
            else:
                categories.append(text)
            continue
        selector = validate_selector(item, item_path)
        if "id" in selector:
            ids.append(selector["id"])
        found = selector.get("category")
        if isinstance(found, str):
            categories.append(found)
        elif isinstance(found, list):
            categories.extend(found)
    return categories, (ids or None)


def _has_opening(obj):
    value = obj.get("openingM")
    return isinstance(value, (int, float)) and math.isfinite(value)


def _top_z(obj):
    position = obj.get("position") or ()
    if len(position) < 3:
        return None
    extent = obj.get("extentM") or obj.get("sizeM") or obj.get("size") or ()
    half = float(extent[2]) / 2 if len(extent) > 2 and isinstance(extent[2], (int, float)) else 0.0
    return position[2] + half


def _successor_top(summary, missing_id):
    """Live top that continues a churned support id, by footprint and top height."""
    objects = [obj for obj in summary.get("objects") or [] if isinstance(obj, dict)]
    dropped = [obj for obj in summary.get("dropped") or [] if isinstance(obj, dict)]

    def tops(near, category=None, height=None):
        found = []
        for obj in objects:
            if obj.get("existence", 1.0) < 0.5 or not obj.get("position") or _has_opening(obj):
                continue
            if footprint(obj) < 0.4:
                continue
            label = obj.get("category") or obj.get("role")
            if category and label != category:
                continue
            if math.dist(obj["position"][:2], near[:2]) > 0.6:
                continue
            if height is not None and _top_z(obj) is not None and abs(_top_z(obj) - height) > 0.06:
                continue
            found.append(obj)
        return found

    gone = next((obj for obj in dropped if obj.get("id") == missing_id and obj.get("position")), None)
    if gone is not None:
        height = _top_z(gone) if (gone.get("extentM") or gone.get("sizeM") or gone.get("size")) else None
        found = tops(gone["position"], gone.get("category"), height)
        if not found:
            found = tops(gone["position"], gone.get("category"))
        if not found:
            found = tops(gone["position"])
        if not found:
            return None
        return min(found, key=lambda obj: math.dist(obj["position"][:2], gone["position"][:2]))
    scored = []
    for obj in objects:
        if obj.get("existence", 1.0) < 0.5 or not obj.get("position") or _has_opening(obj):
            continue
        if footprint(obj) < 0.4:
            continue
        label = obj.get("category") or obj.get("role")
        near = [
            item for item in dropped
            if item.get("position") and (item.get("category") == label or item.get("role") == label)
            and math.dist(item["position"][:2], obj["position"][:2]) <= 0.6
        ]
        if near:
            scored.append((len(near), obj))
    if not scored:
        return None
    best = max(count for count, _obj in scored)
    chosen = [obj for count, obj in scored if count == best]
    if len(chosen) != 1:
        return None
    return chosen[0]


async def _one_support(ego, summary, value, path):
    selector = validate_selector(_coerce_selector(value), path)
    summary, resolved = await _refresh_if_empty(ego, summary, selector)
    categories = selector.get("category")
    single = categories if isinstance(categories, str) else categories[0] if isinstance(categories, list) and len(categories) == 1 else None
    if isinstance(categories, list) and len(categories) != 1 and "id" not in selector:
        if len(resolved["candidates"]) == 1:
            return None, resolved["candidates"][0]["id"], None
        if not resolved["candidates"]:
            return None, None, _unknown(summary)
        return None, None, _ambiguous(summary, resolved, path)
    if len(resolved["candidates"]) > 1 and resolved["selected"] is None:
        return None, None, _ambiguous(summary, resolved, path)
    if not resolved["candidates"] and resolved["selected"] is None:
        if "id" in selector:
            successor = _successor_top(summary, selector["id"])
            if successor is not None:
                ego.log(
                    f"support {selector['id']} is no longer tracked; "
                    f"using {successor['id']} whose top matches the merged track"
                )
                return None, successor["id"], None
        return None, None, _unknown(summary)
    if single is not None:
        return single, None, None
    if "id" in selector:
        return None, selector["id"], None
    if resolved["selected"] is not None:
        return None, resolved["selected"]["id"], None
    return None, None, _unknown(summary)


def _match_note(row):
    """Nest."""
    extent = row.get("extentM") or row.get("sizeM")
    position = row.get("position") or [None, None]
    x = position[0] if isinstance(position, (list, tuple)) and position else None
    y = position[1] if isinstance(position, (list, tuple)) and len(position) > 1 else None
    return f"{row.get('id')} extent {extent} map {x},{y}"


def _ambiguous(summary, resolved, path):
    notes = "; ".join(_match_note(row) for row in resolved["candidates"])
    return make_result(
        "ambiguous", f"{path}: several tracks match and none was selected: {notes}",
        candidates=resolved["candidates"], held_after=_held_value(summary),
    )


def _unknown(summary):
    """Nest."""
    return make_result(
        "unknown", "No matching track after one survey.",
        held_after=_held_value(summary),
    )


def _held_value(summary):
    holding = (summary.get("self") or {}).get("holding")
    return holding if isinstance(holding, str) and holding.strip() else "unknown"


async def _held(ego):
    return _held_value(await ego.summary())
