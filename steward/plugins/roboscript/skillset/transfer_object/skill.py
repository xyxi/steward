"""Transport skill. Shared helpers are inlined from skill_src."""
import json
import math

from steward_roboscript.skills.api import SkillError

NAME = "transfer_object"
LAYER = "recipe"
DESCRIPTION = (
    "Move every track in the request onto its destination in one call, including every move of a job, "
    "and look for tracks that are not in view. Call this first with categories from the job. "
    "Do not call locate_object, pick_object, place_held, or view_object before or after it. "
    "One call for the whole request: {\"transfers\": [{\"object\": {\"category\": [\"vessel\"], "
    "\"on\": {\"category\": [\"bin\"]}}, \"destination\": {\"category\": [\"crate\"], "
    "\"order_by\": \"nearest\"}}, {\"object\": {\"category\": [\"parcel\"], \"on\": {\"category\": [\"pedestal\"]}}, "
    "\"destination\": {\"category\": [\"bin\"], \"order_by\": \"nearest\"}}], \"fit\": \"given\", "
    "\"attempts\": 3, \"relation\": \"on\"}. "
    "One call for a single track: {\"object\": {\"category\": [\"vessel\"], \"order_by\": \"nearest\"}, "
    "\"destination\": {\"category\": [\"crate\"], \"order_by\": \"nearest\"}, \"fit\": \"free\"}."
)
PARAMS = {
    "transfers": "Every move of the job, in order, in this one call. Each item uses the same fields as one transfer. fit, attempts and relation written beside this list apply to every item unless that item sets its own. Pass a returned remaining list back as transfers.",
    "object": "Selector of the track to move. Pass a category from the job instruction. An id is optional and only for a track already reported. A plain string containing ':' is an id; any other plain string is one category.",
    "destination": "Selector of the support, or of the track to place on. Pass a category from the job instruction. An id is optional and only for a track already reported.",
    "source": "Optional selector. When set, a load already on the destination is not treated as done.",
    "relation": "on (default), inside, or centred. The post-release check the job instruction asks for.",
    "placement": "Optional placement. From the job instruction or a measured point.",
    "fit": "given (default), free, front, or centred. The placement procedure the job instruction names.",
    "attempts": "Optional tries. Omit for 3 on given and free, and for 2 on front and centred.",
    "constraints": "Optional motion limits.",
    "fallback": "Optional ordered fallback list of {kind, selector, pose}. From the job instruction. Tried when the transfer fails.",
    "retain": "Optional {label, affordances} applied to the moved track only when the caller supplies it.",
    "retain_support": "Optional {label, affordances} applied to a destination whose footprint is under 0.55 m.",
    "hint": "Optional {category, color, footprint, position, aliases} for rebinding the moved track. aliases is a caller list.",
    "on_hint": "Optional hint for the destination track, with the same fields as hint.",
    "exclude": "Optional ids that must not be grasped.",
    "alternates": "Optional destination ids tried when the first support has no room.",
    "spot": "Optional map [x, y] for a given fit.",
    "offset": "Optional support-local [x, y] offset.",
    "clearance": "Optional metres. Sent only when set, except a centred fit which sends 0.",
    "square": "Optional boolean. A centred fit squares to the support first.",
    "edge_keep": "Optional centre-to-edge minimum. A centred fit sends 0.04.",
    "look_first": "Optional auto (default), always, or never, for a look before the first grasp.",
    "yaw_rad": "Optional release heading in radians (world frame, or support-relative when placement mode is centre/offset). Mutually exclusive with yaw_deg and face_toward.",
    "yaw_deg": "Optional release heading in degrees. Mutually exclusive with yaw_rad and face_toward.",
    "face_toward": "Optional selector or {frame: 'map', xy: [x, y]} toward which the item's local feature_axis should point at release.",
    "feature_axis": "Optional local axis ('+x', '+y', '-x', '-y') used with face_toward. Omit for '+y'.",
    "feature_axis_deg": "Optional local feature angle in degrees used with face_toward (mutually exclusive with feature_axis).",
    "approach_yaw_deg": "Optional required robot heading in degrees during grasp; pre-positions and refuses execution if planned pick yaw deviates beyond approach_tol_deg.",
    "approach_yaw_rad": "Optional required robot heading in radians during grasp (mutually exclusive with approach_yaw_deg).",
    "approach_tol_deg": "Optional tolerance in degrees for approach_yaw verification (1..90). Omit for 15.",
    "keep_held_on_failure": "Optional boolean: keep the track held instead of putting it back on source if placement fails.",
    "keep_contents": "Optional boolean: do not auto-empty inner contents out of a container before picking it.",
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

def transport_item_fields():
    return tuple(name for name in transport_transfer_fields() if name != "transfers")

def transport_transfer_fields():
    return (
        "transfers", "object", "destination", "source", "relation", "placement", "fit", "attempts", "constraints",
        "fallback", "retain", "retain_support", "hint", "on_hint", "exclude", "alternates", "spot", "offset",
        "clearance", "square", "edge_keep", "look_first", "yaw_rad", "yaw_deg",
        "face_toward", "feature_axis", "feature_axis_deg",
        "approach_yaw_deg", "approach_yaw_rad", "approach_tol_deg",
        "keep_held_on_failure", "keep_contents",
    )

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

def transport_retain_spec(value, path):
    if value is None:
        return None
    spec = parameter_fields(transport_load_object(value, path), path, required=("label",), optional=("affordances",))
    spec["label"] = _parameter_text(spec["label"], f"{path}.label")
    if "affordances" in spec:
        spec["affordances"] = _parameter_strings(spec["affordances"], f"{path}.affordances")
    return spec

def transport_attempts(value, path, default):
    if value is None:
        return default
    if type(value) is not int or value < 1:
        raise SkillError(f"{path}: expected a positive integer")
    return value

def transport_selector(value, path):
    return validate_selector(transport_load_object(value, path), path)

def transport_held(summary):
    """The held track id, None when the hand is empty, or unknown when the pose is missing."""
    self = summary.get("self")
    if not isinstance(self, dict) or "holding" not in self:
        return "unknown"
    return self.get("holding")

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

def transport_dump(value):
    """Serialize one pending item so it can be passed back as a parameter."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

async def transport_run_transfer(ego, item):
    item = dict(item)
    pose = item.get("placement")
    if isinstance(pose, dict) and pose.get("mode") == "relative":
        summary = await ego.summary()
        resolved = resolve_placement(summary, pose)
        if resolved.get("status") != "complete":
            return resolved
        mapped = resolved.get("pose") or {}
        if mapped.get("xy") is not None:
            item["spot"] = [float(mapped["xy"][0]), float(mapped["xy"][1])]
            item["strict_offset"] = True
        if mapped.get("yaw_rad") is not None and "yaw_rad" not in item:
            item["pose_yaw_rad"] = float(mapped["yaw_rad"])
            item["pose_yaw_mode"] = "map"
    constraints = item.get("constraints") or {}
    keys = item.get("constraints_set") or set()
    if "max_retries" in keys:
        cap = int(constraints["max_retries"]) + 1
        item["attempts"] = min(int(item.get("attempts") or cap), cap)
    if "approach_side" in keys and constraints.get("approach_side") not in (None, "auto"):
        summary = await ego.summary()
        return make_result(
            "unknown", "The requested approach side has no established front frame.",
            held_after=transport_held(summary),
        )
    if "keep_upright" in keys and constraints.get("keep_upright"):
        summary = await ego.summary()
        issue = transport_upright_issue(summary)
        if issue:
            return make_result("unknown", issue, held_after=transport_held(summary))
    if "time_budget_s" in keys and constraints.get("time_budget_s") is not None:
        summary = await ego.summary()
        clock = await ego.summary()
        issue = transport_budget_issue(summary.get("t"), clock.get("t"), constraints["time_budget_s"])
        if issue:
            return make_result("unknown", issue, held_after=transport_held(clock))
    fit = item.get("fit") or "given"
    if item.get("face_toward") is not None and fit in ("free", "front"):
        fit = "given"
    if fit == "free":
        return await transport_fit_free(ego, item)
    if fit == "front":
        return await transport_fit_front(ego, item)
    if fit == "centred":
        return await transport_fit_centred(ego, item)
    return await transport_fit_given(ego, item)

async def transport_fit_centred(ego, item):
    """Centred release: squared to the support first, then the grasped heading."""
    attempts = max(1, int(item.get("attempts") or 2))
    summary = await ego.summary()
    if transport_held(summary) is None:
        summary, obj, _ = await transport_bind_id(ego, summary, item.get("object"))
        summary, support, _ = await transport_bind_id(ego, summary, item.get("destination"))
        if obj is not None and support is not None and transport_rests(obj, support, "centred"):
            return make_result("complete", "The track already rests on the destination.", held_after=None)
    last = None
    for square in (True, False)[:attempts]:
        forced = dict(item)
        forced.update({
            "offset": [0.0, 0.0], "clearance": 0.0, "edge_keep": 0.04, "square": square,
            "relation": "centred", "attempts": 2, "fit": "given",
        })
        last = await transport_fit_given(ego, forced)
        if last.get("status") == "complete":
            return last
    return last or make_result("blocked", "The track was not centred on the destination.", remaining=["repeat the transfer"])

async def transport_fit_given(ego, item):
    """Pick, place and verify. Same waits as the deployed move."""
    await transport_await(ego)
    summary = await ego.summary()
    exclude = {str(value) for value in (item.get("exclude") or [])}
    summary, obj, missing = await transport_bind_id(ego, summary, item.get("object"), exclude)
    if missing is not None:
        return missing
    exclude -= {obj["id"]}
    summary, support, missing = await transport_bind_id(ego, summary, item.get("destination"))
    if missing is not None:
        return missing
    hint = dict(item.get("hint") or transport_describe(obj) or {})
    on_hint = dict(item.get("on_hint") or transport_describe(support) or {})
    spot = item.get("spot")
    offset = item.get("offset")
    clearance = item.get("clearance")
    if item.get("fit") == "centred" and (clearance is None or float(clearance) == 0.0) and transport_footprint(support) >= 0.60:
        sup_pos = support.get("position") or ()
        if len(sup_pos) >= 2:
            sup_yaw = math.radians(float(support.get("yawDeg") or 0.0))
            cs, sn = math.cos(sup_yaw), math.sin(sup_yaw)
            for row in summary.get("objects") or ():
                if row.get("id") == obj["id"] or row.get("on") != support["id"] or row.get("existence", 1.0) < 0.5:
                    continue
                rpos = row.get("position") or ()
                if len(rpos) < 2:
                    continue
                dx, dy = float(rpos[0]) - float(sup_pos[0]), float(rpos[1]) - float(sup_pos[1])
                lx = cs * dx + sn * dy
                ly = -sn * dx + cs * dy
                if math.hypot(lx, ly) <= 0.15:
                    clearance = 0.02
                    break
    square = bool(item.get("square"))
    edge_keep = item.get("edge_keep")
    relation = item.get("relation") or "on"
    attempts = max(1, int(item.get("attempts") or 3))
    retain = item.get("retain")
    retain_support = item.get("retain_support")
    start_xy = list(obj["position"][:2]) if obj.get("position") else None
    alternates = [str(value) for value in (item.get("alternates") or []) if str(value) != support["id"]]
    source = obj.get("on")
    history = []
    missed = {}
    phantoms = set(exclude)
    orig_obj_id = obj["id"]
    placed_once = False
    before_on_support = set()
    before_scene_ids = set()
    last_where = None
    attempt = 0
    while attempt < attempts + min(len(phantoms - exclude), 2):
        attempt += 1
        summary = await ego.summary()
        held = transport_held(summary)
        if held not in (None, "unknown") and held != obj["id"]:
            summary, blocked = await transport_release_stranger(ego, summary, held, obj["id"], support)
            if blocked is not None:
                return blocked
            held = transport_held(summary)
        if held is None:
            rematch_excl = phantoms | (before_on_support - {orig_obj_id}) if placed_once else phantoms
            found = (transport_rematch(summary["objects"], obj["id"], hint, exclude=rematch_excl)
                     or transport_rematch(summary["objects"], obj["id"], hint, far=obj["id"] not in phantoms,
                                          exclude=rematch_excl))
            if found is None and obj["id"] in phantoms:
                anchor = support["id"] if source is None else source
                looked = next((row for row in summary["objects"] if row["id"] == anchor), support)
                await transport_view_approach(ego, summary, looked, 1.0)
                summary = await ego.summary()
                found = transport_rematch(summary["objects"], obj["id"], hint, exclude=rematch_excl)
                if found is None:
                    return make_result(
                        "unknown", "The track was lost and nothing matching the hint is seen.",
                        held_after=transport_held(summary), remaining=["locate the track"],
                    )
            if found is None and source is not None:
                looked = next((row for row in summary["objects"] if row["id"] == source), None)
                if looked is not None:
                    await transport_view_approach(ego, summary, looked, 1.0)
                    summary = await ego.summary()
                    found = (transport_rematch(summary["objects"], obj["id"], hint, exclude=rematch_excl)
                             or transport_rematch(summary["objects"], obj["id"], hint, far=True, exclude=rematch_excl))
            if found is None:
                return make_result(
                    "unknown", "The track is not in the latest snapshot.",
                    held_after=transport_held(summary), remaining=["locate the track"],
                )
            obj = found
            hint["position"] = obj.get("position")
            if placed_once:
                sup_now = transport_rematch(summary["objects"], support["id"], on_hint) or support
                if transport_rests(obj, sup_now, relation) and (
                    obj["id"] == orig_obj_id or obj["id"] not in before_scene_ids
                ):
                    near_ok = (last_where is None or obj.get("position") is None
                               or transport_distance(obj["position"][:2], last_where[:2]) <= 0.25)
                    if near_ok:
                        await transport_observe(ego)
                        fresh_s = await ego.summary()
                        sup_now = transport_rematch(fresh_s["objects"], support["id"], on_hint) or sup_now
                        refreshed_obj = transport_rematch(fresh_s["objects"], obj["id"], hint, exclude=rematch_excl)
                        seen_ago = (refreshed_obj or {}).get("lastSeenAgoS")
                        if (refreshed_obj is not None and transport_rests(refreshed_obj, sup_now, relation)
                                and seen_ago is not None and float(seen_ago) <= 5.0):
                            ego.log(f"transfer: {refreshed_obj['id']} already rests on {sup_now['id']} after release; skipping re-pick")
                            return {
                                **make_result("complete", "The track rests on the destination.", held_after=None, facts=[make_fact(
                                    "The released track rests on the destination.", "observed",
                                    {"method": "ego.summary", "id": refreshed_obj["id"], "t": None},
                                )]),
                                "object": refreshed_obj["id"], "on": sup_now["id"], "position": refreshed_obj.get("position"),
                                "verified": True, "attempts": attempt,
                            }
            if attempt == 1 and not item.get("keep_held_on_failure"):
                if await _transfer_dest_blocked_by_barrier(ego, summary, obj, support):
                    return make_result(
                        "blocked",
                        f"Destination {support['id']} is currently unreachable behind a barrier; map/route around the barrier first or pass keep_held_on_failure=true / use pick_object + move_base + place_held.",
                        held_after=None, remaining=["route around the barrier before transferring"],
                    )
            held, obj, why = await transport_pick_tracked(
                ego, obj, hint, attempt, rematch_excl,
                keep_contents=bool(item.get("keep_contents")),
                approach_yaw=item.get("approach_yaw_rad"),
                approach_tol_rad=float(item.get("approach_tol_rad") or 0.2618),
            )
            if held is not None and retain:
                now = next((row for row in (await ego.summary())["objects"] if row["id"] == held), None)
                if now is not None and transport_label_rank(now, {"category": retain.get("label")}) == 0:
                    await transport_retain(ego, now, retain)
            if held is None:
                history.append({"attempt": attempt, "pick": obj["id"], "failed": why})
                if "missed" in str(why):
                    missed[obj["id"]] = missed.get(obj["id"], 0) + 1
                    if missed[obj["id"]] >= 2:
                        summary = await ego.summary()
                        await transport_view_approach(
                            ego, summary, obj, 0.9, 0.9 if missed[obj["id"]] == 2 else -0.9,
                        )
                        await transport_sleep(ego, 1.0)
                        still = next((row for row in (await ego.summary())["objects"] if row["id"] == obj["id"]
                                      and row.get("existence", 1.0) >= 0.5), None)
                        if still is None:
                            phantoms.add(obj["id"])
                        else:
                            missed[obj["id"]] = 0
                continue
        eff_yaw = item.get("yaw_rad") if item.get("yaw_rad") is not None else item.get("pose_yaw_rad")
        eff_yaw_mode = None if item.get("yaw_rad") is not None else item.get("pose_yaw_mode")
        if eff_yaw is None and item.get("face_toward") is not None:
            summary_now = await ego.summary()
            sup_now = transport_rematch(summary_now["objects"], support["id"], on_hint, held=transport_held(summary_now)) or support
            if spot is not None:
                place_xy = list(spot[:2])
            elif offset is not None and sup_now.get("position"):
                syaw = math.radians(float(sup_now.get("yawDeg") or 0.0))
                cs, sn = math.cos(syaw), math.sin(syaw)
                place_xy = [float(sup_now["position"][0]) + cs * float(offset[0]) - sn * float(offset[1]),
                            float(sup_now["position"][1]) + sn * float(offset[0]) + cs * float(offset[1])]
            else:
                place_xy = _object_xy(sup_now)
            eff_yaw, face_err = transport_face_toward_yaw(
                summary_now, place_xy, item["face_toward"],
                feature_axis_rad=float(item.get("feature_axis_rad", math.pi / 2.0)),
            )
            eff_yaw_mode = None
            if face_err is not None:
                return make_result(
                    "unknown", f"Could not resolve face_toward heading: {face_err}.",
                    held_after=transport_held(summary_now), remaining=["resolve face_toward target"],
                )
        pre_snap = await ego.summary()
        sup_pre = transport_rematch(pre_snap["objects"], support["id"], on_hint, held=held) or support
        before_scene_ids = {
            row["id"] for row in pre_snap["objects"]
            if row.get("id") and row.get("id") != held and row.get("existence", 1.0) >= 0.5
        }
        before_on_support = {
            row["id"] for row in pre_snap["objects"]
            if row.get("id") not in (held, sup_pre["id"]) and row.get("existence", 1.0) >= 0.5
            and (transport_rests(row, sup_pre, relation) or transport_rests(row, sup_pre, "on"))
        }
        job, support, receipt = await transport_place_given(
            ego, support, on_hint, spot, offset, clearance, square, edge_keep, hint, retain, retain_support,
            yaw=eff_yaw, yaw_mode=eff_yaw_mode, strict_offset=bool(item.get("strict_offset")),
        )
        if job is None and alternates:
            for alt_id in alternates:
                alt_snap = await ego.summary()
                alt = next((row for row in alt_snap["objects"] if row["id"] == alt_id), None)
                if alt is None:
                    continue
                ego.log(f"transfer: {support['id']} has no room; trying {alt_id}")
                alt_before = {
                    row["id"] for row in alt_snap["objects"]
                    if row.get("id") not in (held, alt["id"]) and row.get("existence", 1.0) >= 0.5
                    and (transport_rests(row, alt, relation) or transport_rests(row, alt, "on"))
                }
                alt_scene = {
                    row["id"] for row in alt_snap["objects"]
                    if row.get("id") and row.get("id") != held and row.get("existence", 1.0) >= 0.5
                }
                job, alt, receipt = await transport_place_given(
                    ego, alt, transport_describe(alt), None, None, clearance,
                )
                if job is not None:
                    support, on_hint = alt, dict(transport_describe(alt) or {})
                    before_on_support = alt_before
                    before_scene_ids = alt_scene
                    break
        if job is None:
            history.append({"attempt": attempt, "place": support["id"], "failed": transport_short(receipt or {})})
            continue
        where = None
        plan = (receipt or {}).get("plan") or {}
        if isinstance(plan.get("spot"), list):
            where = plan["spot"]
        elif spot is not None:
            where = spot
        if transport_held(await ego.summary()) is None:
            placed_once = True
            last_where = where
        ok, landed, support = await transport_verify(
            ego, held, hint, support, on_hint, where, relation, advisory=False,
            exclude_ids=before_on_support, pre_scene_ids=before_scene_ids,
        )
        if ok:
            return {
                **make_result("complete", "The track rests on the destination.", held_after=None, facts=[make_fact(
                    "The released track rests on the destination.", "observed",
                    {"method": "ego.summary", "id": landed["id"], "t": None},
                )]),
                "object": landed["id"], "on": support["id"], "position": landed.get("position"),
                "verified": True, "attempts": attempt,
            }
        still = transport_held(await ego.summary())
        history.append({"attempt": attempt, "place": support["id"], "failed": "not verified", "holding": still})
        if landed is not None:
            obj = landed
            hint["position"] = landed.get("position")
    summary = await ego.summary()
    if transport_held(summary) is not None and source and not item.get("keep_held_on_failure"):
        back = next((row for row in summary["objects"] if row["id"] == source), None)
        if back is not None:
            ego.log(f"transfer failed: putting the held track back on {source}")
            job = None
            if start_xy is not None and transport_inside({"position": start_xy}, back, -0.05):
                cx, cy = back["position"][0], back["position"][1]
                distance = math.dist(start_xy, [cx, cy])
                scale = min(0.06, distance) / distance if distance > 1e-6 else 0.0
                nudged = [start_xy[0] + scale * (cx - start_xy[0]), start_xy[1] + scale * (cy - start_xy[1])]
                job, _, _ = await transport_place_given(
                    ego, back, transport_describe(back), nudged, None, 0.0,
                )
            if job is None:
                await transport_place_given(ego, back, transport_describe(back), None, None, None)
    summary = await ego.summary()
    return make_result(
        "blocked", "The track was not verified on the destination.",
        held_after=transport_held(summary), remaining=["repeat the transfer"],
    )

def transport_describe(obj):
    if obj is None:
        return None
    return {
        "category": obj.get("role") or obj.get("category"),
        "color": obj.get("color"),
        "footprint": round(transport_footprint(obj), 3),
        "position": obj.get("position"),
    }

def transport_footprint(obj):
    size = (obj or {}).get("extentM") or (obj or {}).get("sizeM") or [0.0, 0.0]
    return float(max(size[:2])) if size else 0.0

async def transport_sleep(ego, seconds, advisory=True):
    """Let world time pass. An advisory wait that times out is not a skill failure."""
    if not advisory:
        await ego.sleep(seconds)
        return
    try:
        await ego.sleep(seconds)
    except Exception as exc:  # noqa: BLE001 - advisory wait
        ego.log(f"sleep {seconds} s cut short: {str(exc)[:100]}")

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

async def transport_finish(ego, receipt, wait, polls, job_wait):
    """Run a receipt and poll while it is still running."""
    job = await ego.run(receipt, wait_s=wait)
    for _ in range(polls):
        if job.get("state") != "running":
            break
        job = await ego.job(job["id"], job_wait)
    return job

async def transport_observe(ego, advisory=True):
    """Take a fresh look. An advisory look that times out is skipped."""
    if not advisory:
        await ego.observe()
        return
    try:
        await ego.observe()
    except Exception as exc:  # noqa: BLE001 - the state is refreshed by keyframes anyway
        ego.log(f"observe skipped: {str(exc)[:100]}")

async def transport_retain(ego, obj, retain):
    """Apply a caller label when the snapshot names the track otherwise."""
    if obj is None or not retain or not retain.get("label"):
        return False
    label = retain["label"]
    affordances = retain.get("affordances")
    has = not affordances or set(affordances) <= set(obj.get("affordances") or [])
    if obj.get("category") == label and obj.get("role") == label and has:
        return False
    try:
        await ego.annotate(obj["id"], label=label, affordances=affordances)
        ego.log(f"retained {obj['id']} as {label}")
        return True
    except Exception as exc:  # noqa: BLE001 - an id that just vanished
        ego.log(f"annotate {obj['id']}: {str(exc)[:100]}")
        return False

def transport_label_rank(obj, hint):
    """2 when a caller label matches exactly, 1 when it is only likely, 1 when no label was given."""
    hint = hint or {}
    names = []
    if hint.get("category"):
        names.append(hint["category"])
    for alias in hint.get("aliases") or []:
        if alias not in names:
            names.append(alias)
    if not names:
        return 1
    likely = 0
    for name in names:
        if obj.get("role") == name or obj.get("category") == name:
            return 2
        if float((obj.get("categories") or {}).get(name, 0.0)) >= 0.25:
            likely = 1
    return likely

def transport_rematch(objects, want_id, hint, held=None, far=False, exclude=(), loose=False):
    """The track as the latest snapshot knows it: same id, else the caller hint nearby."""
    found = next((row for row in objects if row["id"] == want_id and row["id"] not in exclude), None)
    if found is not None:
        return found
    if not hint:
        return None
    pos = hint.get("position")
    footprint = float(hint.get("footprint") or 0.0)
    color = hint.get("color")
    big = footprint >= 0.5
    reach = 10.0 if far else (0.7 if big else 0.3)
    tolerance = max(0.04, 0.35 * footprint)
    found = []
    for row in objects:
        if row.get("existence", 1.0) < 0.5 or (held and row["id"] == held) or row["id"] in exclude:
            continue
        if pos is not None and row.get("position") is not None and math.dist(row["position"][:2], pos[:2]) > reach:
            continue
        rank = transport_label_rank(row, hint)
        spot = loose and pos is not None and rank > 0 and row.get("position") is not None \
            and math.dist(row["position"][:2], pos[:2]) <= 0.08
        have = transport_footprint(row)
        if footprint and abs(have - footprint) > tolerance and not (big and have >= 0.4) and not spot:
            continue
        same_place = pos is not None and footprint > 0 and row.get("position") is not None \
            and math.dist(row["position"][:2], pos[:2]) <= 0.12
        if rank == 0 and not big and not same_place:
            continue
        if rank == 0 and big and not {"support-surface", "receptacle"} & set(row.get("affordances") or []):
            continue
        if rank == 0 and far and pos is not None and row.get("position") is not None \
                and math.dist(row["position"][:2], pos[:2]) > 0.7:
            continue
        found.append(row)
    if not found:
        return None

    def sort_key(row):
        color_ok = 0 if (color and row.get("color") == color) else 1
        distance = math.dist(row["position"][:2], pos[:2]) if pos is not None and row.get("position") else 0.0
        return (-transport_label_rank(row, hint), color_ok, round(distance, 2), abs(transport_footprint(row) - footprint))

    return min(found, key=sort_key)

async def transport_place_given(ego, support, on_hint, spot, offset, clearance, square=False, edge_keep=None,
                                hint=None, retain=None, retain_support=None, yaw=None, yaw_mode=None,
                                strict_offset=False):
    """Predict and run a place. A wrist-turn or edge-margin refusal retries squared orientations or shrinks inward."""
    receipt = None
    yaws = []
    if yaw is not None:
        if yaw_mode in ("centre", "offset"):
            target_world = math.radians(float(support.get("yawDeg") or 0.0)) + float(yaw)
        else:
            target_world = float(yaw)
        yaws = [target_world]
    elif square:
        base = await transport_held_yaw(ego)
        if base is not None:
            yaws = transport_squared(support, base)[:2]
    looks = 0
    tries = 0
    limit = 6
    predict_budget = {"used": 0, "limit": limit}
    half_tried = False
    pinned = False
    cur_offset = [float(offset[0]), float(offset[1])] if offset is not None else None
    offset_shrinks = 0
    nest_looks = ((None, None), (None, 0.8), (0.8, -0.8), (0.75, 1.3), (0.75, -1.3))
    while tries < limit and predict_budget["used"] < predict_budget["limit"]:
        tries += 1
        summary = await ego.summary()
        objects, held = summary["objects"], transport_held(summary)
        support = (transport_rematch(objects, support["id"], on_hint, held=held)
                   or transport_rematch(objects, support["id"], on_hint, held=held, far=True)
                   or transport_rematch(objects, support["id"], on_hint, held=held, loose=True) or support)
        if retain_support and transport_footprint(support) < 0.55:
            await transport_retain(ego, support, retain_support)
        held_row = next((row for row in objects if row.get("id") == held), None)
        close_rel = bool(held_row and "pourable" in (held_row.get("affordances") or ()))
        if tries == 1:
            summary, support = await transport_refresh_support(
                ego, summary, support, close_rel=close_rel, strict_offset=strict_offset,
            )
            objects, held = summary["objects"], transport_held(summary)
            support = (transport_rematch(objects, support["id"], on_hint, held=held) or support)
            held_row = next((row for row in objects if row.get("id") == held), held_row)
        extra = {}
        if spot is not None:
            extra["offset"] = transport_local_offset(support, spot, 4)
        elif cur_offset is not None:
            extra["offset"] = [float(cur_offset[0]), float(cur_offset[1])]
        if clearance is not None:
            extra["clearance"] = float(clearance)
        if edge_keep is not None:
            extra["edgeKeep"] = max(0.03, float(edge_keep))
        if (tries == limit or predict_budget["used"] + 1 >= predict_budget["limit"]) and not strict_offset:
            extra.pop("offset", None)
        if yaws:
            extra["yaw"] = round(yaws.pop(0), 4)
        elif yaw is not None:
            if yaw_mode in ("centre", "offset"):
                extra["yaw"] = round(math.radians(float(support.get("yawDeg") or 0.0)) + float(yaw), 4)
            else:
                extra["yaw"] = round(float(yaw), 4)
        if close_rel:
            extra["closeRelease"] = True
        predict_budget["used"] += 1
        receipt = await ego.predict("place", on=support["id"], **extra)
        if receipt.get("withinRiskLimit"):
            cur_off = extra.get("offset")
            is_center_off = (
                cur_off is not None and len(cur_off) >= 2
                and math.hypot(float(cur_off[0]), float(cur_off[1])) <= 0.025
            )
            extra, receipt = await _place_optimize_gentle_reach(
                ego, support, extra, receipt, center_target=is_center_off,
                allow_180_flip=(yaw is None),
                predict_budget=predict_budget,
                held_obj=held_row,
            )
            if not receipt.get("withinRiskLimit"):
                continue
            try:
                job = await transport_finish(ego, receipt, 600.0, 6, 300.0)
            except SkillError as exc:
                ego.log(f"place: receipt refused ({str(exc)[:100]})")
                continue
            ego.log(f"place on {support['id']} {extra}: {job.get('state')} {str(job.get('message'))[:120]}")
            return job, support, receipt
        ego.log(f"place on {support['id']} {extra}: {transport_short(receipt)}")
        issues = " ".join(str(item) for item in receipt.get("issues") or [])
        offset_edge_refused = ("requested offset is within" in issues or "of the edge" in issues) and "offset" in extra
        if offset_edge_refused:
            if (cur_offset is not None and not strict_offset
                    and math.hypot(cur_offset[0], cur_offset[1]) > 1e-4 and offset_shrinks < 4):
                parsed_keep = 0.0
                if "within " in issues:
                    try:
                        parsed_keep = float(issues.split("within ", 1)[1].split()[0])
                    except (ValueError, IndexError):
                        parsed_keep = 0.0
                held_fp = transport_footprint(held_row) if held_row else 0.0
                keep_m = max(held_fp / 2.0, parsed_keep) + 0.008
                sup_sz = support.get("extentM") or support.get("sizeM") or ()
                new_off = None
                if len(sup_sz) >= 2 and _finite_number(sup_sz[0]) and _finite_number(sup_sz[1]):
                    lim_x = max(0.0, float(sup_sz[0]) / 2.0 - keep_m)
                    lim_y = max(0.0, float(sup_sz[1]) / 2.0 - keep_m)
                    if lim_x > 1e-4 or lim_y > 1e-4:
                        clamped = [
                            round(max(-lim_x, min(lim_x, cur_offset[0])), 4),
                            round(max(-lim_y, min(lim_y, cur_offset[1])), 4),
                        ]
                        if math.hypot(clamped[0] - cur_offset[0], clamped[1] - cur_offset[1]) >= 0.008:
                            new_off = clamped
                if new_off is None:
                    norm = math.hypot(cur_offset[0], cur_offset[1])
                    if norm <= 0.025:
                        new_off = [0.0, 0.0]
                    else:
                        scale = max(0.0, norm - max(0.025, 0.30 * norm)) / norm
                        new_off = [round(cur_offset[0] * scale, 4), round(cur_offset[1] * scale, 4)]
                ego.log(f"place on {support['id']}: shrinking edge-rejected offset {cur_offset} -> {new_off}")
                cur_offset = new_off
                offset_shrinks += 1
                limit = min(9, max(limit, tries + 2))
                predict_budget["limit"] = max(predict_budget["limit"], limit)
                continue
            if strict_offset:
                if yaw is None and not half_tried:
                    half_tried = True
                    sup_yaw = math.radians(float(support.get("yawDeg") or 0.0))
                    yaws = [transport_wrap(sup_yaw + k * (math.pi / 2.0)) for k in range(4)]
                    continue
                if looks >= 1:
                    break
        if "from the edge" in issues and yaw is None and not half_tried:
            half_tried = True
            await transport_observe(ego)
            await transport_observe(ego)
            fresh_obs = await ego.summary()
            support = (transport_rematch(fresh_obs["objects"], support["id"], on_hint, held=transport_held(fresh_obs))
                       or support)
            sup_yaw = math.radians(float(support.get("yawDeg") or 0.0))
            yaws = [transport_wrap(sup_yaw + k * (math.pi / 2.0)) for k in range(4)]
            continue
        if "wrist turn" in issues and yaw is None and not yaws and not half_tried:
            half_tried = True
            base = await transport_held_yaw(ego)
            if base is not None:
                yaws = transport_squared(support, base + math.pi)[:3]
                continue
        if "no free spot" in issues and "offset" not in extra:
            break
        if "open it first" in issues:
            break
        if any(k in issues for k in ("does not nest", "too large to nest", "not a support", "neither a surface")) and not pinned:
            if "does not nest inside" in issues and retain:
                pinned = True
                summary = await ego.summary()
                held_row = next((row for row in summary["objects"] if row["id"] == transport_held(summary)), None)
                if await transport_retain(ego, held_row, retain):
                    continue
            ssz = support.get("sizeM") or support.get("extentM") or ()
            orig_saff = list(support.get("affordances") or ())
            saff = set(orig_saff)
            if (not retain and len(ssz) >= 3 and float(ssz[2]) <= 0.075 and min(float(ssz[0]), float(ssz[1])) >= 0.20
                    and "pullable" not in saff and "pourable" not in saff
                    and ("receptacle" in saff or "support-surface" not in saff)):
                pinned = True
                new_saff = sorted((saff - {"receptacle", "container"}) | {"support-surface"})
                try:
                    await ego.annotate(support["id"], affordances=new_saff)
                    probe = await ego.predict("place", on=support["id"], **extra)
                    if probe.get("withinRiskLimit"):
                        try:
                            job = await transport_finish(ego, probe, 600.0, 6, 300.0)
                            if job.get("state") == "succeeded":
                                ego.log(f"place on {support['id']} {extra}: {job.get('state')} {str(job.get('message'))[:120]}")
                                return job, support, probe
                        except SkillError as exc:
                            ego.log(f"place: receipt refused ({str(exc)[:100]})")
                    await ego.annotate(support["id"], affordances=orig_saff)
                except Exception:  # noqa: BLE001
                    try:
                        await ego.annotate(support["id"], affordances=orig_saff)
                    except Exception:  # noqa: BLE001
                        pass
        if yaws:
            continue
        nest = "of clearance with" in issues or "too large to nest" in issues
        if nest:
            limit = 9
            predict_budget["limit"] = max(predict_budget["limit"], limit)
        if looks < (len(nest_looks) if nest else 2):
            dist, side = nest_looks[looks] if nest else (None, [None, 0.8][looks])
            summary = await ego.summary()
            await transport_view_approach(
                ego, summary, support, dist or (1.0 if transport_footprint(support) < 0.4 else 1.1), side,
            )
            if nest:
                await transport_sleep(ego, 1.5)
            looks += 1
        elif tries < limit - 1:
            tries = limit - 1
    return None, support, receipt

def transport_squared(support, want):
    axis = math.radians(support.get("yawDeg") or 0.0)
    return sorted((transport_wrap(axis + k * math.pi / 2) for k in range(4)),
                  key=lambda angle: abs(transport_wrap(angle - want)))

def transport_wrap(angle):
    return math.atan2(math.sin(angle), math.cos(angle))

def transport_short(receipt):
    return (f"feasible={receipt.get('feasible')} risk={float(receipt.get('risk') or 0.0):.2f} "
            f"issues={[str(item)[:100] for item in (receipt.get('issues') or [])[:2]]}")

async def transport_held_yaw(ego):
    summary = await ego.summary()
    held = transport_held(summary)
    obj = next((row for row in summary["objects"] if row["id"] == held), None)
    return math.radians(obj.get("yawDeg") or 0.0) if obj is not None else None

def transport_local_offset(support, point, places=3):
    """Support-local offset of a map point, rounded like the deployed release."""
    yaw = math.radians(support.get("yawDeg") or 0.0)
    dx = point[0] - support["position"][0]
    dy = point[1] - support["position"][1]
    return [round(math.cos(yaw) * dx + math.sin(yaw) * dy, places),
            round(-math.sin(yaw) * dx + math.cos(yaw) * dy, places)]

def transport_inside(obj, support, margin=0.05):
    size = support.get("extentM") or support.get("sizeM")
    if not size or obj.get("position") is None or support.get("position") is None:
        return False
    local = transport_local_offset(support, obj["position"], 4)
    return abs(local[0]) <= size[0] / 2 + margin and abs(local[1]) <= size[1] / 2 + margin

async def transport_pick_tracked(ego, obj, hint, attempt, exclude=(), keep_contents=False,
                                 approach_yaw=None, approach_tol_rad=0.2618):
    """Grasp used by a transfer. A fresh first try does not look unless heading or rim positioning applies."""
    summary = await ego.summary()
    orig_obj = dict(obj)
    start_xy = [float(obj["position"][0]), float(obj["position"][1])] if obj.get("position") else None
    had_inner = bool(_grasp_inner_tracks(summary, obj))
    stale = (obj.get("uncertaintyM") or 0.0) > 0.02 or (obj.get("lastSeenAgoS") or 0.0) > 30.0
    if approach_yaw is not None:
        if attempt > 1 or not _grasp_on_approach_ray(summary, obj, approach_yaw, approach_tol_rad):
            heading_offsets = (0.0, 0.16, -0.16)
            stand_ang = transport_wrap(float(approach_yaw) + math.pi + heading_offsets[(max(1, int(attempt)) - 1) % len(heading_offsets)])
            dist_pre = _grasp_approach_distance(summary, obj, stand_ang, 0.85)
            ego.log(f"pick {obj['id']}: pre-positioning for approach_yaw={math.degrees(approach_yaw):.1f} deg")
            await transport_view_approach(ego, summary, obj, dist_pre, side=stand_ang, absolute=True)
            summary = await ego.summary()
            obj = transport_rematch(summary["objects"], obj["id"], hint, exclude=exclude) or obj
    elif had_inner or keep_contents:
        safe_bearing = _grasp_safest_rim_bearing(summary, obj)
        if safe_bearing is not None:
            ego.log(f"pick {obj['id']}: loaded container; pre-positioning to safest rim {safe_bearing:.2f} rad")
            await transport_view_approach(ego, summary, obj, 0.85, side=safe_bearing, absolute=True)
            summary = await ego.summary()
            obj = transport_rematch(summary["objects"], obj["id"], hint, exclude=exclude) or obj
    elif attempt > 1 or stale:
        await transport_view_approach(ego, summary, obj, 0.9, None if attempt < 3 else 1.0)
        summary = await ego.summary()
        obj = transport_rematch(summary["objects"], obj["id"], hint, exclude=exclude) or obj
    annotated_id = obj["id"]
    marked_pourable, orig_affs = await _grasp_ensure_pourable(
        ego, summary, obj, had_inner=had_inner, keep_contents=keep_contents,
    )
    try:
        receipt, obj = await transport_predict_pick(ego, obj, hint, exclude)
    except Exception:
        if marked_pourable:
            try:
                await ego.annotate(annotated_id, affordances=orig_affs)
            except Exception:  # noqa: BLE001
                pass
        raise
    if not receipt.get("withinRiskLimit") and marked_pourable:
        try:
            await ego.annotate(annotated_id, affordances=orig_affs)
            marked_pourable = False
            receipt, obj = await transport_predict_pick(ego, obj, hint, exclude)
        except Exception:  # noqa: BLE001
            pass
    tries = 0
    emptied = False
    while not receipt.get("withinRiskLimit") and tries < 3:
        inner = [] if keep_contents else transport_held_contents(receipt, obj["id"])
        if inner and not emptied and obj.get("on"):
            emptied = True
            for cid in inner:
                ego.log(f"pick {obj['id']}: it holds {cid}; taking that out first")
                try:
                    await transport_fit_given(ego, {
                        "object": {"id": cid}, "destination": {"id": obj["on"]}, "attempts": 2, "fit": "given",
                    })
                except SkillError as exc:
                    ego.log(f"taking {cid} out of {obj['id']}: {str(exc)[:120]}")
            summary = await ego.summary()
            obj = transport_rematch(summary["objects"], obj["id"], hint, exclude=exclude) or obj
            had_inner = bool(_grasp_inner_tracks(summary, obj))
            receipt, obj = await transport_predict_pick(ego, obj, hint, exclude)
            continue
        tries += 1
        ego.log(f"pick {obj['id']}: {transport_short(receipt)}; looking closer")
        summary = await ego.summary()
        if approach_yaw is not None:
            retry_ang = transport_wrap(float(approach_yaw) + math.pi + (0.0, 0.18, -0.18)[tries - 1])
            await transport_view_approach(ego, summary, obj, 0.85, side=retry_ang, absolute=True)
        else:
            await transport_view_approach(
                ego, summary, obj, 0.9 if tries < 3 else 0.75, [None, 0.8, -0.8][tries - 1],
            )
        summary = await ego.summary()
        obj = transport_rematch(summary["objects"], obj["id"], hint, exclude=exclude) or obj
        had_inner = bool(_grasp_inner_tracks(summary, obj))
        annotated_id = obj["id"]
        marked_pourable, orig_affs = await _grasp_ensure_pourable(
            ego, summary, obj, had_inner=had_inner, keep_contents=keep_contents,
        )
        try:
            receipt, obj = await transport_predict_pick(ego, obj, hint, exclude)
        except Exception:
            if marked_pourable:
                try:
                    await ego.annotate(annotated_id, affordances=orig_affs)
                except Exception:  # noqa: BLE001
                    pass
            raise
        if not receipt.get("withinRiskLimit") and marked_pourable:
            try:
                await ego.annotate(annotated_id, affordances=orig_affs)
                marked_pourable = False
                receipt, obj = await transport_predict_pick(ego, obj, hint, exclude)
            except Exception:  # noqa: BLE001
                pass
    if not receipt.get("withinRiskLimit"):
        if marked_pourable:
            try:
                await ego.annotate(annotated_id, affordances=orig_affs)
            except Exception:  # noqa: BLE001
                pass
        return None, obj, transport_short(receipt)
    heading_ok, plan_yaw = _grasp_approach_ok(receipt, approach_yaw, approach_tol_rad)
    if not heading_ok:
        if marked_pourable:
            try:
                await ego.annotate(annotated_id, affordances=orig_affs)
            except Exception:  # noqa: BLE001
                pass
        got_txt = "missing" if plan_yaw is None else f"{math.degrees(plan_yaw):.1f} deg"
        want_txt = f"{math.degrees(float(approach_yaw)):.1f} deg (+/-{math.degrees(float(approach_tol_rad)):.1f})"
        ego.log(f"pick {obj['id']}: planned heading {got_txt} != requested {want_txt}; refusing execution")
        return None, obj, f"approach heading mismatch ({got_txt} vs {want_txt})"
    try:
        job = await transport_finish(ego, receipt, 600.0, 6, 300.0)
    except SkillError as exc:
        if marked_pourable:
            try:
                await ego.annotate(annotated_id, affordances=orig_affs)
            except Exception:  # noqa: BLE001
                pass
        return None, obj, f"receipt refused: {str(exc)[:120]}"
    summary = await ego.summary()
    held = transport_held(summary)
    if held is not None and (had_inner or keep_contents):
        await transport_observe(ego)
        summary = await ego.summary()
        left_box = _grasp_container_left_behind(summary, orig_obj, start_xy)
        if left_box is not None:
            if marked_pourable:
                try:
                    await ego.annotate(annotated_id, affordances=orig_affs)
                except Exception:  # noqa: BLE001
                    pass
            ego.log(f"pick {obj['id']}: container {left_box['id']} remained at source; putting inner item back")
            put_ok = await transport_put_back(ego, left_box, None)
            if not put_ok:
                return None, left_box, "grasped inner item instead of container and put-back failed"
            return None, left_box, "grasped inner item instead of container"
    if held not in (None, "unknown") and keep_contents:
        await _grasp_mark_held_pourable(ego, summary, held, orig_obj)
    if held is None and marked_pourable:
        try:
            await ego.annotate(annotated_id, affordances=orig_affs)
        except Exception:  # noqa: BLE001
            pass
    ego.log(f"pick {obj['id']}: {job.get('state')} {str(job.get('message'))[:120]} holding={held}")
    return held, obj, f"{job.get('state')}: {str(job.get('message'))[:120]}"

async def transport_predict_pick(ego, obj, hint, exclude=()):
    receipt = await ego.predict("pick", target=obj["id"])
    if not receipt.get("feasible") and any("unknown" in str(item) for item in receipt.get("issues") or []):
        fresh = transport_rematch((await ego.summary())["objects"], obj["id"], hint, exclude=exclude)
        if fresh is not None and fresh["id"] != obj["id"]:
            ego.log(f"pick: rematched {obj['id']} -> {fresh['id']}")
            obj = fresh
            receipt = await ego.predict("pick", target=obj["id"])
    return receipt, obj

def transport_held_contents(receipt, obj_id):
    """Ids a pick refusal says rest in the track."""
    for issue in receipt.get("issues") or []:
        text = str(issue)
        if "take those out first" in text and " holds " in text:
            part = text.split(" holds ", 1)[1].split(";", 1)[0]
            return [word.strip() for word in part.split(",") if word.strip().startswith("e:") and word.strip() != obj_id]
    return []

async def transport_verify(ego, held_id, hint, support, on_hint, where, relation, advisory=False,
                           exclude_ids=(), pre_scene_ids=None):
    obj = None
    excl_base = (set(exclude_ids or ()) - {held_id}) if held_id else set(exclude_ids or ())
    pre_all = ((set(pre_scene_ids) - {held_id}) if held_id else set(pre_scene_ids)) if pre_scene_ids is not None else set()
    for clear in (False, True):
        if clear:
            summary = await ego.summary()
            distance = 1.0 if transport_footprint(support) < 0.4 else 1.1
            await transport_view_approach(ego, summary, support, distance)
        else:
            await transport_sleep(ego, 1.0)
            if advisory:
                await transport_observe(ego)
            else:
                await ego.observe()
        summary = await ego.summary()
        objects = summary["objects"]
        if transport_held(summary) is not None:
            return False, None, support
        support = transport_rematch(objects, support["id"], on_hint) or support
        excl = excl_base | {support["id"]}
        minted_excl = excl | pre_all
        refreshed = dict(hint or {})
        if where is not None:
            refreshed["position"] = [where[0], where[1], 0.0]
        obj = transport_rematch(objects, held_id, refreshed, exclude=excl)
        if obj is None and hint:
            obj = transport_rematch(objects, held_id, hint, exclude=excl)
        evidence = (obj or {}).get("placementEvidence") or {}
        if transport_rests(obj, support, relation) and (clear or evidence.get("status") == "observed"):
            return True, obj, support
        # Identity-independent fallback: if the estimator replaced the released ID with a unique brand-new
        # post-release track (absent from pre_scene_ids) resting on support near where, verify that new track.
        need_minted = (
            obj is None
            or not transport_rests(obj, support, relation)
            or (not clear and obj.get("id") == held_id and evidence.get("status") != "observed")
        )
        if need_minted and pre_scene_ids is not None:
            minted_pool = [
                row for row in objects
                if row.get("id") not in minted_excl and row.get("id") != held_id
                and row.get("existence", 1.0) >= 0.5 and transport_rests(row, support, relation)
            ]
            if where is not None:
                minted_pool = [
                    row for row in minted_pool
                    if row.get("position") and len(row["position"]) >= 2
                    and transport_distance(row["position"][:2], where[:2]) <= 0.25
                ]
            minted = None
            if len(minted_pool) == 1:
                cand = minted_pool[0]
                hint_fp = float((hint or {}).get("footprint") or 0.0)
                fp_tol = max(0.05, 0.35 * hint_fp) if hint_fp > 0.0 else None
                if (transport_rematch([cand], None, refreshed, far=(where is None), loose=True) is not None
                        or (where is not None and (fp_tol is None or abs(transport_footprint(cand) - hint_fp) <= fp_tol))):
                    minted = cand
            elif len(minted_pool) > 1:
                m_cands = [
                    row for row in minted_pool
                    if transport_rematch([row], None, refreshed, far=(where is None), loose=False) is not None
                ]
                if len(m_cands) == 1:
                    minted = m_cands[0]
            if minted is not None:
                seen_ago = minted.get("lastSeenAgoS")
                if seen_ago is not None and float(seen_ago) <= 5.0:
                    return True, minted, support
                obj = minted
        if not clear and obj is not None and transport_rests(obj, support, relation):
            # Track rests on support: confirm visually in place with inspect + observe before driving base.
            inspect_seen = False
            try:
                insp = await ego.inspect(obj["id"])
                cov = (insp or {}).get("coverage") if isinstance(insp, dict) else None
                inspect_seen = bool(_finite_number(cov) and float(cov) >= 0.05)
            except Exception:  # noqa: BLE001
                pass
            if advisory:
                await transport_observe(ego)
            else:
                await ego.observe()
            fresh = await ego.summary()
            if transport_held(fresh) is not None:
                return False, None, support
            support2 = transport_rematch(fresh["objects"], support["id"], on_hint)
            obj2 = transport_rematch(fresh["objects"], obj["id"], refreshed, exclude=excl)
            if support2 is not None and obj2 is not None and transport_rests(obj2, support2, relation):
                ev2 = (obj2.get("placementEvidence") or {}).get("status")
                seen_ago = obj2.get("lastSeenAgoS")
                fresh_seen = inspect_seen and seen_ago is not None and float(seen_ago) <= 2.5
                if ev2 == "observed" or fresh_seen:
                    return True, obj2, support2
    return False, obj, support

def transport_rests(obj, support, relation):
    if obj is None or support is None or obj.get("position") is None or support.get("position") is None:
        return False
    if obj.get("on") == support["id"]:
        return True
    if relation == "centred":
        return math.dist(obj["position"][:2], support["position"][:2]) <= max(0.05, 0.3 * transport_footprint(support)) \
            and obj["position"][2] >= support["position"][2] - 0.03
    if relation == "inside":
        return transport_inside(obj, support, 0.03)
    return transport_inside(obj, support, 0.03) and obj["position"][2] >= support["position"][2] - 0.05

async def transport_await(ego):
    """Wait for a motion that is still running before starting another."""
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

async def transport_bind_id(ego, summary, selector, exclude=()):
    if selector is None:
        return summary, None, None
    summary, resolved, _support, _flags = await resolve_observed(
        ego, selector, exclude=exclude, summary=summary, survey=True,
    )
    held = transport_held(summary)
    if resolved["selected"] is not None:
        return summary, resolved["selected"], None
    if resolved["candidates"]:
        message = noted("ambiguous", "Choose one candidate by id or a decisive ordering.", resolved["candidates"])
        return summary, None, make_result(
            "ambiguous", message,
            candidates=resolved["candidates"], remaining=["select one candidate"], held_after=held,
        )
    return summary, None, make_result(
        "unknown", "No matching track is available.",
        remaining=["locate matching tracks"], held_after=held,
    )

async def transport_fit_front(ego, item):
    """Place on the facing edge. The reference point is the robot position from before the carry."""
    summary = await ego.summary()
    summary, support, missing = await transport_bind_id(ego, summary, item.get("destination"))
    if missing is not None:
        return missing
    me = [summary["self"]["x"], summary["self"]["y"]]
    on_hint = dict(item.get("on_hint") or transport_describe(support) or {})
    seen = await transport_seen_on(ego, support, None, item.get("object"))
    if seen is not None:
        return make_result("complete", "A matching track already rests on the destination.", held_after=None)
    attempts = max(1, int(item.get("attempts") or 2))
    want_id = None
    for attempt in range(1, attempts + 1):
        summary = await ego.summary()
        held = transport_held(summary)
        named = transport_requested_id(summary, item.get("object"))
        if held not in (None, "unknown") and named is not None and held != named:
            summary, blocked = await transport_release_stranger(ego, summary, held, named, support)
            if blocked is not None:
                return blocked
            held = transport_held(summary)
        want_id = held or want_id
        if held is None:
            summary, obj, missing = await transport_bind_id(ego, summary, item.get("object"), {support["id"]})
            if obj is None:
                return missing
            home = None
            if obj.get("position"):
                home = [float(obj["position"][0]), float(obj["position"][1])]
            picked = await transport_pick_direct(
                ego, summary, obj, attempts=1, home=home,
                approach_yaw=item.get("approach_yaw_rad"),
                approach_tol_rad=float(item.get("approach_tol_rad") or 0.2618),
            )
            if picked.get("status") != "complete":
                continue
            want_id = transport_held(await ego.summary()) or obj["id"]
        job, support = await transport_place_front(ego, support, me, on_hint)
        if job is None or support is None:
            continue
        seen = await transport_seen_on(ego, support, want_id, item.get("object"))
        if seen is None:
            summary = await ego.summary()
            await transport_view_approach(ego, summary, support, 1.1)
            seen = await transport_seen_on(ego, support, want_id, item.get("object"))
        if seen is not None:
            return {
                **make_result("complete", "The track was seen on the destination.", held_after=None),
                "object": seen["id"], "on": support["id"], "position": seen.get("position"),
                "attempts": attempt, "verified": True,
            }
    summary = await ego.summary()
    if transport_held(summary) is not None and not item.get("keep_held_on_failure"):
        ego.log("transfer failed: setting the held track down")
        fresh = await ego.summary()
        support = transport_rematch(fresh["objects"], support["id"], on_hint) or support
        await transport_place_reach(ego, fresh, support)
    summary = await ego.summary()
    return make_result(
        "blocked", "The track was not seen on the destination.",
        held_after=transport_held(summary), remaining=["repeat the transfer"],
    )

async def transport_seen_on(ego, support, want_id, selector, summary_objects=None):
    await ego.observe()
    summary = await ego.summary()
    if transport_held(summary) is not None:
        return None
    support = next((row for row in summary["objects"] if row["id"] == support["id"]), None)
    if support is None or support.get("position") is None:
        return None
    top = support["position"][2] + transport_size(support)[2] / 2
    matches = {want_id} if want_id else set()
    if selector:
        matches.update(row["id"] for row in resolve_selector(summary, selector)["candidates"])
    for row in summary["objects"]:
        if row["id"] not in matches or (row.get("lastSeenAgoS") or 0.0) > 8.0 or row.get("position") is None:
            continue
        half = max(transport_size(row)[:2]) / 2
        if transport_over(row, support, max(0.0, half - 0.02)) and row["position"][2] >= top - 0.03:
            return row
    return None

def transport_size(obj):
    return (obj or {}).get("extentM") or (obj or {}).get("sizeM") or [0.0, 0.0, 0.0]

def transport_over(obj, support, margin):
    if obj.get("position") is None or support.get("position") is None:
        return False
    local = transport_support_local(support, obj["position"])
    size = transport_size(support)
    return abs(local[0]) <= size[0] / 2 - margin and abs(local[1]) <= size[1] / 2 - margin

def transport_support_local(support, xy):
    yaw = math.radians(support.get("yawDeg") or 0.0)
    dx, dy = xy[0] - support["position"][0], xy[1] - support["position"][1]
    return [math.cos(yaw) * dx + math.sin(yaw) * dy, -math.sin(yaw) * dx + math.cos(yaw) * dy]

async def transport_pick_direct(ego, summary, obj, attempts=3, support=None, home=None, protected_ids=(),
                                keep_contents=False, approach_yaw=None, approach_tol_rad=0.2618):
    """Grasp one bound track. An acceptable prediction is run for 1200 s, with up to 3 polls."""
    held = transport_held(summary)
    if held == obj["id"]:
        return make_result(
            "complete", "The hand already holds the selected track.",
            held_after=held, facts=[make_fact(
                "The selected track is already held.", "observed",
                {"method": "ego.summary", "id": obj["id"], "t": summary.get("t")},
            )],
        )
    if held not in (None, "unknown"):
        await transport_put_back(ego, support, home)
        summary = await ego.summary()
        return make_result(
            "blocked", "The hand held a different track, so it was put back.",
            held_after=transport_held(summary),
            remaining=["clear the hand and grasp the selected track"],
        )
    orig_obj = dict(obj)
    start_xy = [float(obj["position"][0]), float(obj["position"][1])] if obj.get("position") else None
    had_inner = bool(_grasp_inner_tracks(summary, obj))
    need_rim_prepos = had_inner and approach_yaw is None
    need_heading_prepos = approach_yaw is not None
    heading_offsets = (0.0, 0.16, -0.16, 0.30, -0.30)
    last = None
    last_heading_msg = None
    for attempt in range(max(1, int(attempts))):
        if need_heading_prepos and approach_yaw is not None:
            if attempt > 0 or not _grasp_on_approach_ray(summary, obj, approach_yaw, approach_tol_rad):
                stand_ang = transport_wrap(float(approach_yaw) + math.pi + heading_offsets[attempt % len(heading_offsets)])
                dist_pre = _grasp_approach_distance(summary, obj, stand_ang, 0.85 if attempt % 2 == 0 else 0.96)
                ego.log(f"pick {obj['id']}: pre-positioning for approach_yaw={math.degrees(approach_yaw):.1f} deg")
                await transport_view_approach(ego, summary, obj, dist_pre, side=stand_ang, absolute=True)
                summary = await ego.summary()
                obj = next((row for row in summary["objects"] if row["id"] == obj["id"]), obj)
        elif need_rim_prepos:
            need_rim_prepos = False
            safe_bearing = _grasp_safest_rim_bearing(summary, obj)
            if safe_bearing is not None:
                ego.log(f"pick {obj['id']}: loaded container; approaching safest rim bearing {safe_bearing:.2f} rad")
                await transport_view_approach(ego, summary, obj, 0.85, side=safe_bearing, absolute=True)
                summary = await ego.summary()
                obj = next((row for row in summary["objects"] if row["id"] == obj["id"]), obj)
        annotated_id = obj["id"]
        marked_pourable, orig_affs = await _grasp_ensure_pourable(
            ego, summary, obj, had_inner=had_inner, keep_contents=keep_contents, protected_ids=protected_ids,
        )
        try:
            receipt = await ego.predict("pick", target=obj["id"])
        except Exception:
            if marked_pourable:
                try:
                    await ego.annotate(annotated_id, affordances=orig_affs)
                except Exception:  # noqa: BLE001
                    pass
            raise
        if not receipt.get("withinRiskLimit") and marked_pourable:
            try:
                await ego.annotate(annotated_id, affordances=orig_affs)
                marked_pourable = False
                receipt = await ego.predict("pick", target=obj["id"])
            except Exception:  # noqa: BLE001
                pass
        if not receipt.get("withinRiskLimit"):
            ego.log(f"pick {obj['id']} try {attempt}: {transport_pick_brief(receipt)}")
            last = receipt
            fresh = await ego.summary()
            look_side = transport_wrap(float(approach_yaw) + math.pi) if approach_yaw is not None else None
            await transport_view_clearance(ego, fresh, obj, 0.85, side=look_side, looks=2)
            fresh = await ego.summary()
            obj = next((row for row in fresh["objects"] if row["id"] == obj["id"]), None)
            if obj is None:
                return make_result(
                    "unknown", "The selected track was not seen after looking.",
                    remaining=["locate the selected track"], held_after=transport_held(fresh),
                )
            annotated_id = obj["id"]
            marked_pourable, orig_affs = await _grasp_ensure_pourable(
                ego, fresh, obj, had_inner=had_inner, keep_contents=keep_contents, protected_ids=protected_ids,
            )
            try:
                receipt = await ego.predict("pick", target=obj["id"])
            except Exception:
                if marked_pourable:
                    try:
                        await ego.annotate(annotated_id, affordances=orig_affs)
                    except Exception:  # noqa: BLE001
                        pass
                raise
            if not receipt.get("withinRiskLimit") and marked_pourable:
                try:
                    await ego.annotate(annotated_id, affordances=orig_affs)
                    marked_pourable = False
                    receipt = await ego.predict("pick", target=obj["id"])
                except Exception:  # noqa: BLE001
                    pass
            if not receipt.get("withinRiskLimit"):
                ego.log(f"pick {obj['id']} after look: {transport_pick_brief(receipt)}")
                last = receipt
                continue
        heading_ok, plan_yaw = _grasp_approach_ok(receipt, approach_yaw, approach_tol_rad)
        if not heading_ok:
            if marked_pourable:
                try:
                    await ego.annotate(annotated_id, affordances=orig_affs)
                except Exception:  # noqa: BLE001
                    pass
                marked_pourable = False
            got_txt = "missing" if plan_yaw is None else f"{math.degrees(plan_yaw):.1f} deg"
            want_txt = f"{math.degrees(float(approach_yaw)):.1f} deg (+/-{math.degrees(float(approach_tol_rad)):.1f})"
            last_heading_msg = f"Planned pick heading {got_txt} did not match requested {want_txt}."
            ego.log(f"pick {obj['id']} try {attempt}: {last_heading_msg} Refusing execution.")
            summary = await ego.summary()
            continue
        try:
            job = await transport_finish(ego, receipt, 1200.0, 3, 1200.0)
        except SkillError as exc:
            if marked_pourable:
                try:
                    await ego.annotate(annotated_id, affordances=orig_affs)
                except Exception:  # noqa: BLE001
                    pass
                marked_pourable = False
            ego.log(f"pick {obj['id']}: receipt refused: {str(exc)[:120]}")
            continue
        summary = await ego.summary()
        held = transport_held(summary)
        ego.log(f"pick {obj['id']}: {job.get('state')} {str(job.get('message'))[:140]} holding={held}")
        if held == obj["id"]:
            if had_inner or keep_contents:
                await transport_observe(ego)
                summary = await ego.summary()
                left_box = _grasp_container_left_behind(summary, orig_obj, start_xy)
                if left_box is not None:
                    if marked_pourable:
                        try:
                            await ego.annotate(annotated_id, affordances=orig_affs)
                        except Exception:  # noqa: BLE001
                            pass
                        marked_pourable = False
                    ego.log(f"pick {obj['id']}: container {left_box['id']} stayed behind (inner item attached); putting back")
                    put_ok = await transport_put_back(ego, left_box, None)
                    summary = await ego.summary()
                    if not put_ok or transport_held(summary) not in (None, "unknown"):
                        return make_result(
                            "blocked",
                            f"Grasped an inner item instead of container {left_box['id']} and could not put it back.",
                            held_after=transport_held(summary),
                            remaining=["set down the inner item and grasp the container rim"],
                        )
                    obj = next((row for row in summary["objects"] if row["id"] == left_box["id"]), left_box)
                    need_rim_prepos = True
                    continue
            if keep_contents:
                await _grasp_mark_held_pourable(ego, summary, held, orig_obj)
            return make_result(
                "complete", "The selected track is held.",
                held_after=held, facts=[make_fact(
                    "The grasp closed on the selected track.", "observed",
                    {"method": "ego.summary", "id": held, "t": summary.get("t")},
                )],
            )
        if marked_pourable:
            try:
                await ego.annotate(annotated_id, affordances=orig_affs)
            except Exception:  # noqa: BLE001
                pass
            marked_pourable = False
        if held not in (None, "unknown"):
            back = home
            if back is None and obj.get("position"):
                back = [float(obj["position"][0]), float(obj["position"][1])]
            await transport_put_back(ego, support, back)
            summary = await ego.summary()
            return make_result(
                "blocked", "The hand closed on a different track, so it was put back.",
                held_after=transport_held(summary),
                remaining=["grasp the selected track"],
            )
        summary = await ego.summary()
        obj = next((row for row in summary["objects"] if row["id"] == obj["id"]), None)
        if obj is None:
            return make_result(
                "unknown", "The selected track was not seen after a failed grasp.",
                remaining=["locate the selected track"], held_after=transport_held(summary),
            )
    summary = await ego.summary()
    reason = last_heading_msg or f"The grasp was not accepted: {transport_pick_brief(last or {})}"
    return make_result(
        "blocked", reason,
        held_after=transport_held(summary), remaining=["grasp the selected track"],
    )

def transport_pick_brief(receipt):
    return (f"feasible={receipt.get('feasible')} risk={receipt.get('risk')} within={receipt.get('withinRiskLimit')} "
            f"issues={[str(item)[:160] for item in (receipt.get('issues') or [])[:3]]}")

async def transport_put_back(ego, support, at):
    """Release the held track onto a support. True when the hand is empty afterwards."""
    if support is None:
        return False
    summary = await ego.summary()
    result = await transport_place_reach(
        ego, summary, support, at=at, avoid=(), keep_away=0.1, keep_out=(),
    )
    return result.get("status") == "complete"

async def transport_place_reach(ego, summary, support, *, at=None, yaw=None, edge_keep=None, roll=None, flip=False,
                                avoid=(), keep_away=0.1, keep_out=(), use_edge_yaw=False, long_edge=False,
                                clearance=None, time_budget_s=None, started_t=None, predict_limit=None,
                                plan_only=False, strict_yaw=False):
    """Reach-strip release. The point asked for, then four reachable spots, then the host free spot.

    A caller exclusion zone is never a release: the asked-for point is skipped, and a predicted
    spot inside a zone is refused. A set time budget is read again before each place prediction.
    """
    def spot_excluded(spot):
        """True when a map point lies inside a caller exclusion zone."""
        if not spot or len(spot) < 2:
            return False
        if any(transport_distance(spot, point) < float(keep_away) for point in avoid):
            return True
        return any(
            len(circle) >= 3 and transport_distance(spot, circle[:2]) < float(circle[2])
            for circle in keep_out
        )

    held = transport_held(summary)
    if held in (None, "unknown") or not held:
        return make_result("unknown", "The hand is empty, so there is nothing to put down.", held_after=held)
    me = [summary["self"]["x"], summary["self"]["y"]]
    support = next((row for row in summary["objects"] if row["id"] == support["id"]), support)
    old_sup_pos = list(support["position"][:2]) if support.get("position") and len(support["position"]) >= 2 else None
    obj = next((row for row in summary["objects"] if row["id"] == held), None)
    close_rel = bool(obj and "pourable" in (obj.get("affordances") or ()))
    if not plan_only:
        summary, support = await transport_refresh_support(
            ego, summary, support, close_rel=close_rel, strict_offset=(at is not None),
        )
        me = [summary["self"]["x"], summary["self"]["y"]]
        obj = next((row for row in summary["objects"] if row["id"] == held), obj)
        new_sup_pos = support.get("position") or ()
        if at and len(at) >= 2 and old_sup_pos is not None and len(new_sup_pos) >= 2:
            at = [
                float(at[0]) + (float(new_sup_pos[0]) - float(old_sup_pos[0])),
                float(at[1]) + (float(new_sup_pos[1]) - float(old_sup_pos[1])),
            ]
    if use_edge_yaw and obj is not None and not strict_yaw:
        yaw = transport_edge_yaw(
            support, me, math.radians(obj.get("yawDeg") or 0.0),
            held_size=obj.get("sizeM") or obj.get("extentM"), long_edge=long_edge,
        )
    fails = transport_fail_store().get(held, 0)
    if fails >= 3 and (at or yaw is not None) and not strict_yaw:
        ego.log(f"set down {held}: {fails} failed tries in a row; dropping the spot and heading asked for")
        at, yaw = None, None
    if edge_keep is not None:
        edge_keep = max(0.03, float(edge_keep))
    blocked = [((float(point[0]), float(point[1])), float(keep_away)) for point in avoid]
    blocked += [((float(circle[0]), float(circle[1])), float(circle[2])) for circle in keep_out if len(circle) >= 3]
    neighbour_gap = 0.08 if clearance is None else 0.08 + float(clearance)
    for row in summary["objects"]:
        if row["id"] != held and row.get("on") == support["id"] and row.get("position"):
            blocked.append(((float(row["position"][0]), float(row["position"][1])),
                            max((row.get("sizeM") or [0.0, 0.0])[:2]) / 2 + neighbour_gap))
    tries = []
    if at and not spot_excluded(at):
        off = transport_local_offset(support, at)
        if yaw is not None:
            tries.append((off, yaw))
            if use_edge_yaw:
                tries.append((off, transport_wrap(yaw + math.pi)))
        if not strict_yaw:
            tries.append((off, None))
    reach = transport_reach_spots(support, me, blocked, at)
    if reach:
        start = (fails * 4) % len(reach)
        picked = (reach[start:] + reach[:start])[:4]
        ego.log(f"reach {held}: {len(reach)} reachable spots on {support['id']}; trying "
                f"{[[round(world[0], 3), round(world[1], 3)] for world in picked]}")
        tries += [(transport_local_offset(support, world), yaw) for world in picked]
        if yaw is not None and not strict_yaw:
            tries.append((transport_local_offset(support, picked[0]), None))
    free_from = len(tries)
    tries += ([(None, yaw)] if yaw is not None else []) + ([] if (strict_yaw and yaw is not None) else [(None, None)])
    if len(tries) > 10:
        raise SkillError("reach release built more than 10 place tries")
    predicts = 0
    saw_edge_risk = False
    saw_no_spot = False
    flat_annotated = False
    for index, (off, heading) in enumerate(tries):
        if predict_limit is not None and predicts >= predict_limit:
            break
        if time_budget_s is not None:
            clock = await ego.summary()
            issue = transport_budget_issue(started_t, clock.get("t"), time_budget_s)
            if issue:
                return make_result("unknown", issue, held_after=transport_held(clock))
        extra = transport_place_kwargs(off, heading, edge_keep, roll, flip=flip, close_release=close_rel)
        receipt = await ego.predict("place", on=support["id"], **extra)
        predicts += 1
        if not receipt.get("withinRiskLimit"):
            issues_txt = " ".join(str(item) for item in (receipt.get("issues") or []))
            if not plan_only and not flat_annotated and any(
                k in issues_txt for k in ("does not nest", "too large to nest", "not a support", "neither a surface")
            ):
                ssz = support.get("sizeM") or support.get("extentM") or ()
                orig_saff = list(support.get("affordances") or ())
                saff = set(orig_saff)
                if (len(ssz) >= 3 and float(ssz[2]) <= 0.075 and min(float(ssz[0]), float(ssz[1])) >= 0.20
                        and "pullable" not in saff and "pourable" not in saff
                        and ("receptacle" in saff or "support-surface" not in saff)):
                    flat_annotated = True
                    new_saff = sorted((saff - {"receptacle", "container"}) | {"support-surface"})
                    try:
                        await ego.annotate(support["id"], affordances=new_saff)
                        retry_rcpt = await ego.predict("place", on=support["id"], **extra)
                        predicts += 1
                        if retry_rcpt.get("withinRiskLimit"):
                            receipt = retry_rcpt
                        else:
                            await ego.annotate(support["id"], affordances=orig_saff)
                    except Exception:  # noqa: BLE001
                        try:
                            await ego.annotate(support["id"], affordances=orig_saff)
                        except Exception:  # noqa: BLE001
                            pass
        if not receipt.get("withinRiskLimit"):
            ego.log(f"set down {held} {extra}: {transport_pick_brief(receipt)}")
            issues_l = " ".join(str(item) for item in (receipt.get("issues") or []))
            if "from the edge" in issues_l or "support uncertainty" in issues_l:
                saw_edge_risk = True
            if "no free spot" in issues_l or "occupied by" in issues_l:
                saw_no_spot = True
            continue
        spot = (receipt.get("plan") or {}).get("spot")
        if spot_excluded(spot):
            ego.log(f"set down {held}: spot {spot} is inside a caller exclusion zone; trying the next option")
            continue
        if plan_only:
            return {
                **make_result("complete", "Dry-run plan only (no physical release executed).", held_after=held),
                "plan_only": True, "feasible": True, "on": support["id"], "params": extra,
                "spot": [round(float(value), 3) for value in spot[:2]] if spot else None,
            }
        if index >= free_from:
            ego.log(f"reach {held}: no spot on the reachable strip was accepted; using the host free spot {spot}")
        is_center_off = (off is not None and len(off) >= 2 and math.hypot(float(off[0]), float(off[1])) <= 0.025)
        if not avoid and not keep_out:
            probe_budget = {"used": predicts, "limit": predict_limit}
            extra, receipt = await _place_optimize_gentle_reach(
                ego, support, extra, receipt, center_target=is_center_off,
                spot_excluded=spot_excluded, allow_180_flip=(use_edge_yaw and not strict_yaw),
                predict_budget=probe_budget, time_budget_s=time_budget_s, started_t=started_t,
                held_obj=obj,
            )
            predicts = probe_budget["used"]
            if not receipt.get("withinRiskLimit"):
                continue
            spot = (receipt.get("plan") or {}).get("spot")
        try:
            job = await transport_finish(ego, receipt, 1200.0, 3, 1200.0)
        except SkillError as exc:
            ego.log(f"set down {held}: refused {str(exc)[:120]}")
            continue
        now = await ego.summary()
        ego.log(f"set down {held} {extra}: {job.get('state')} {str(job.get('message'))[:120]}")
        if not transport_held(now):
            transport_fail_store().pop(held, None)
            return {
                **make_result("complete", "The held track was put down.", held_after=None, facts=[make_fact(
                    "The held track was released on the support.", "observed",
                    {"method": "ego.summary", "id": support["id"], "t": now.get("t")},
                )]),
                "placed": held, "on": support["id"], "params": extra,
                "spot": [round(float(value), 3) for value in spot[:2]] if spot else None,
            }
    if (saw_edge_risk or saw_no_spot) and yaw is None and not flip and roll is None and (predict_limit is None or predicts < predict_limit):
        # Tight/uncertain-support recovery: approach if distant or uncertain, refresh observations, then try centre squared yaws.
        cur_obs = await ego.summary()
        cur_me = [cur_obs["self"]["x"], cur_obs["self"]["y"]]
        sup_pos = support.get("position") or ()
        sup_unc = float(support.get("uncertaintyM") or 0.0)
        if not plan_only and len(sup_pos) >= 2 and (transport_distance(cur_me, sup_pos[:2]) > 1.5 or sup_unc >= 0.03):
            await transport_view_approach(ego, cur_obs, support, 1.1)
        await transport_observe(ego)
        await transport_observe(ego)
        fresh_obs = await ego.summary()
        refreshed_sup = next((row for row in fresh_obs.get("objects") or () if row.get("id") == support["id"]), None)
        if refreshed_sup is not None:
            support = refreshed_sup
        sup_yaw = math.radians(float(support.get("yawDeg") or 0.0))
        recovery_tries = [
            {"offset": [0.0, 0.0], "yaw": round(transport_wrap(sup_yaw + k * (math.pi / 2.0)), 4)}
            for k in range(4)
        ]
        if saw_no_spot:
            recovery_tries.append({})
        for base_extra in recovery_tries:
            if predict_limit is not None and predicts >= predict_limit:
                break
            if time_budget_s is not None:
                clock = await ego.summary()
                issue = transport_budget_issue(started_t, clock.get("t"), time_budget_s)
                if issue:
                    return make_result("unknown", issue, held_after=transport_held(clock))
            extra = dict(base_extra)
            if edge_keep is not None and "offset" in extra:
                extra["edgeKeep"] = edge_keep
            if close_rel:
                extra["closeRelease"] = True
            receipt = await ego.predict("place", on=support["id"], **extra)
            predicts += 1
            if not receipt.get("withinRiskLimit"):
                continue
            spot = (receipt.get("plan") or {}).get("spot")
            if spot_excluded(spot):
                continue
            if plan_only:
                return {
                    **make_result("complete", "Dry-run plan only (no physical release executed).", held_after=held),
                    "plan_only": True, "feasible": True, "on": support["id"], "params": extra,
                    "spot": [round(float(value), 3) for value in spot[:2]] if spot else None,
                }
            try:
                job = await transport_finish(ego, receipt, 1200.0, 3, 1200.0)
            except SkillError:
                continue
            now = await ego.summary()
            if not transport_held(now):
                transport_fail_store().pop(held, None)
                return {
                    **make_result("complete", "The held track was put down.", held_after=None, facts=[make_fact(
                        "The held track was released centred and squared on the support.", "observed",
                        {"method": "ego.summary", "id": support["id"], "t": now.get("t")},
                    )]),
                    "placed": held, "on": support["id"], "params": extra,
                    "spot": [round(float(value), 3) for value in spot[:2]] if spot else None,
                }
    if (avoid or keep_out) and (predict_limit is None or predicts < predict_limit):
        if time_budget_s is not None:
            clock = await ego.summary()
            issue = transport_budget_issue(started_t, clock.get("t"), time_budget_s)
            if issue:
                return make_result("unknown", issue, held_after=transport_held(clock))
        fb_extra = {}
        if strict_yaw and yaw is not None:
            fb_extra["yaw"] = round(yaw, 3)
        if close_rel:
            fb_extra["closeRelease"] = True
        receipt = await ego.predict("place", on=support["id"], **fb_extra)
        spot = (receipt.get("plan") or {}).get("spot")
        if receipt.get("withinRiskLimit") and not spot_excluded(spot):
            if plan_only:
                return {
                    **make_result("complete", "The placement spot was planned.", held_after=held),
                    "feasible": True, "on": support["id"], "params": fb_extra,
                    "spot": [round(float(value), 3) for value in spot[:2]] if spot else None,
                }
            await transport_finish(ego, receipt, 1200.0, 3, 1200.0)
            now = await ego.summary()
            if not transport_held(now):
                transport_fail_store().pop(held, None)
                return {
                    **make_result("complete", "The held track was put down.", held_after=None),
                    "placed": held, "on": support["id"], "params": fb_extra,
                }
    if not plan_only:
        transport_fail_store()[held] = fails + 1
    now = await ego.summary()
    return make_result(
        "blocked", "No reachable release on the support was accepted.",
        held_after=transport_held(now), remaining=["choose another placement"],
    )

def transport_distance(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])

def transport_fail_store():
    """Per-track refusal counts for the reach-strip release. One process, one store."""
    try:
        store = transport_fail_store.values
    except AttributeError:
        transport_fail_store.values = store = {}
    return store

def transport_place_kwargs(offset, yaw, edge_keep, roll, align=False, flip=False, close_release=False):
    extra = {}
    if offset is not None:
        extra["offset"] = offset
        if edge_keep is not None:
            extra["edgeKeep"] = edge_keep
    if yaw is not None:
        extra["yaw"] = round(yaw, 3)
    if flip:
        extra["flip"] = True
    elif roll is not None:
        extra["roll"] = float(roll)
    if align:
        extra["alignHoles"] = False
    if close_release:
        extra["closeRelease"] = True
    return extra

def transport_edge_yaw(support, me, held_yaw, held_size=None, long_edge=False):
    """Target yaw aligning the held object's long axis with the support edge (closest half-turn to held_yaw)."""
    yaw = math.radians(support.get("yawDeg") or 0.0)
    sx, sy = (support.get("sizeM") or support.get("extentM") or [1.0, 1.0])[:2]
    if long_edge:
        edge = yaw if float(sx) >= float(sy) else yaw + math.pi / 2.0
    else:
        dx, dy = me[0] - support["position"][0], me[1] - support["position"][1]
        lx = math.cos(yaw) * dx + math.sin(yaw) * dy
        ly = -math.sin(yaw) * dx + math.cos(yaw) * dy
        edge = yaw if abs(ly) / max(sy / 2, 1e-3) >= abs(lx) / max(sx / 2, 1e-3) else yaw + math.pi / 2
    across = 0.0
    if held_size and len(held_size) >= 2:
        hsx, hsy = float(held_size[0]), float(held_size[1])
        if max(hsx, hsy) > min(hsx, hsy) * 1.15 and hsy > hsx:
            across = math.pi / 2.0
    shaft = held_yaw + across
    first, second = transport_wrap(edge), transport_wrap(edge + math.pi)
    target_shaft = first if abs(transport_wrap(first - shaft)) <= abs(transport_wrap(second - shaft)) else second
    return transport_wrap(target_shaft - across)

def transport_reach_spots(support, me, blocked, prefer=None):
    """World spots the arm reaches from outside the support, best first."""
    depths = (0.30, 0.38, 0.22)
    end = 0.14
    step = 0.08
    yaw = math.radians(support.get("yawDeg") or 0.0)
    size = support.get("sizeM") or [1.0, 1.0]
    hx, hy = float(size[0]) / 2, float(size[1]) / 2
    cx, cy = support["position"][:2]
    c, s = math.cos(yaw), math.sin(yaw)
    lx = c * (me[0] - cx) + s * (me[1] - cy)
    ly = -s * (me[0] - cx) + c * (me[1] - cy)
    sides = sorted((((-1, 0), -lx - hx), ((1, 0), lx - hx), ((0, -1), -ly - hy), ((0, 1), ly - hy)),
                   key=lambda item: -item[1])
    ref = prefer or me
    out = []
    for (nx, ny), _ in sides[:2]:
        across, along = (hx, hy) if nx else (hy, hx)
        count = int(max(0.0, 2 * along - 2 * end) / step + 1e-9)
        ticks = [-along + end + step * i for i in range(count + 1)] if along >= end else []
        rows = []
        for depth in depths:
            if 2 * across - depth < end:
                continue
            row = []
            for tick in ticks:
                px, py = (nx * (across - depth), tick) if nx else (tick, ny * (across - depth))
                world = (cx + c * px - s * py, cy + s * px + c * py)
                if all(transport_distance(world, block[0]) >= block[1] for block in blocked):
                    row.append(world)
            row.sort(key=lambda world: transport_distance(world, ref))
            rows.append(row)
        for index in range(max((len(row) for row in rows), default=0)):
            out += [row[index] for row in rows if index < len(row)]
    return out

async def transport_view_clearance(ego, summary, obj, distance, side=None, looks=None, margin=0.55, extra_ids=()):
    """Face a track while preferring low-risk viewpoints outside remembered obstacle boxes."""
    distance = 0.9 if distance is None else float(distance)
    looks = 2 if looks is None else int(looks)
    me = summary["self"]
    tx, ty = obj["position"][:2]
    base = math.atan2(me["y"] - ty, me["x"] - tx)
    if side is not None:
        base = float(side)
    held_cur = transport_held(summary)
    skip_ids = {obj["id"]}
    if held_cur not in (None, "unknown"):
        skip_ids.add(held_cur)
    boxes = transport_remember_boxes(summary["objects"], exclude_ids=skip_ids)
    for extra in extra_ids:
        if extra == obj["id"] or any(box[0] == extra for box in boxes):
            continue
        row = next((item for item in summary["objects"] if item["id"] == extra), None)
        size = (row or {}).get("sizeM") or (row or {}).get("extentM")
        pos = (row or {}).get("position")
        if row and size and pos and len(size) >= 2:
            boxes.append((row["id"], float(pos[0]), float(pos[1]), math.radians(float(row.get("yawDeg") or 0.0)),
                          size[0] / 2.0, size[1] / 2.0))
    sup_id = obj.get("on")
    sup_row = next((item for item in (summary.get("objects") or ()) if item.get("id") == sup_id), None) if sup_id else None
    sup_sz_chk = (sup_row or {}).get("sizeM") or (sup_row or {}).get("extentM") or ()
    obj_sz_chk = obj.get("sizeM") or obj.get("extentM") or ()
    unc_max = max(float(obj.get("uncertaintyM") or 0.0), float((sup_row or {}).get("uncertaintyM") or 0.0))
    path_m = 0.44
    big_uncertain_sup = (
        (sup_row and len(sup_sz_chk) >= 2 and max(float(sup_sz_chk[0]), float(sup_sz_chk[1])) >= 0.60)
        or (len(obj_sz_chk) >= 2 and max(float(obj_sz_chk[0]), float(obj_sz_chk[1])) >= 0.60)
    )
    if big_uncertain_sup and unc_max >= 0.03:
        margin = max(float(margin), 0.68)
        path_m = 0.54
        distance = max(distance, 1.15)
    headings = (0.0, 0.45, -0.45, 0.9, -0.9, 1.4, -1.4, 2.2, -2.2)
    spots = []
    for scale in (1.0, 1.3, 1.65, 2.0):
        for off in headings:
            ang = base + off
            spots.append((tx + scale * distance * math.cos(ang), ty + scale * distance * math.sin(ang)))
    clear = [spot for spot in spots if transport_clear_of(boxes, *spot, margin)] if boxes else list(spots)
    if boxes and len(clear) < len(spots):
        ego.log(f"view: {len(spots) - len(clear)} of {len(spots)} viewpoints of {obj['id']} within "
                f"{margin} m of an obstacle box; trying the clear ones first")
    relaxed = [spot for spot in spots if transport_clear_of(boxes, *spot, max(0.45, path_m)) and spot not in set(clear)] if boxes else []
    deferred = []
    for x, y in clear:
        receipt = await ego.predict("navigate", x=x, y=y, yaw=math.atan2(ty - y, tx - x))
        if not receipt.get("withinRiskLimit"):
            continue
        issues_text = " ".join(str(item) for item in (receipt.get("issues") or ()))
        p_gap, _, _ = transport_path_clearance((receipt.get("plan") or {}).get("path") or [], boxes)
        if float(receipt.get("risk") or 0.0) > 0.05 or "passes within" in issues_text or p_gap < path_m:
            deferred.append((x, y, receipt))
            continue
        try:
            job = await transport_finish(ego, receipt, 1200.0, 3, 1200.0)
        except SkillError as exc:
            ego.log(f"view: navigate refused: {str(exc)[:120]}")
            continue
        if job.get("state") != "succeeded":
            ego.log(f"view: navigate {job.get('state')}: {str(job.get('message'))[:120]}")
            continue
        for _ in range(max(1, looks)):
            await transport_sleep(ego, 1.0)
            await ego.observe()
        return {"navigated": True, "at": [round(x, 3), round(y, 3)], "target": obj["id"]}
    p2_floor = max(0.40, path_m - 0.04)
    moved_failed = False
    for x, y, receipt in deferred + [(rx, ry, None) for rx, ry in relaxed]:
        if receipt is None or moved_failed:
            if moved_failed:
                snap_now = await ego.summary()
                boxes = transport_remember_boxes(snap_now.get("objects") or (), exclude_ids=skip_ids)
            receipt = await ego.predict("navigate", x=x, y=y, yaw=math.atan2(ty - y, tx - x))
            if not receipt.get("withinRiskLimit"):
                continue
        p2_gap, _, _ = transport_path_clearance((receipt.get("plan") or {}).get("path") or [], boxes)
        if p2_gap < p2_floor:
            continue
        try:
            job = await transport_finish(ego, receipt, 1200.0, 3, 1200.0)
        except SkillError as exc:
            ego.log(f"view: navigate refused: {str(exc)[:120]}")
            moved_failed = True
            continue
        if job.get("state") != "succeeded":
            ego.log(f"view: navigate {job.get('state')}: {str(job.get('message'))[:120]}")
            moved_failed = True
            continue
        for _ in range(max(1, looks)):
            await transport_sleep(ego, 1.0)
            await ego.observe()
        return {"navigated": True, "at": [round(x, 3), round(y, 3)], "target": obj["id"]}
    ego.log(f"view: no clear reachable viewpoint of {obj['id']}")
    await ego.observe()
    return {"navigated": False, "target": obj["id"]}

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

def transport_remember_boxes(objects, exclude_ids=()):
    """Keep, per track id, the largest box seen (a split track shrinks the box it is left with)."""
    skip = set(exclude_ids or ())
    store = transport_box_store()
    for box in transport_support_boxes(objects, exclude_ids=skip):
        old = store.get(box[0])
        if old is None or box[4] * box[5] >= old[4] * old[5]:
            store[box[0]] = box
    return [box for box in store.values() if box[0] not in skip]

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

def transport_box_store():
    """Largest support box seen by the clearance scan, keyed by track id."""
    try:
        store = transport_box_store.values
    except AttributeError:
        transport_box_store.values = store = {}
    return store

async def transport_place_front(ego, support, me, on_hint):
    fallback = None
    close_rel = False
    for look in range(3):
        summary = await ego.summary()
        support = transport_rematch(summary["objects"], support["id"], on_hint) or \
            next((row for row in summary["objects"] if row["id"] == support["id"]), None)
        if support is None:
            return None, None
        held_row = next((row for row in summary["objects"] if row["id"] == transport_held(summary)), None)
        close_rel = bool(held_row and "pourable" in (held_row.get("affordances") or ()))
        held_half = max(transport_size(held_row)[:2]) / 2 if held_row else 0.08
        want = transport_facing_yaw(support, me)
        best = None
        for index, off in enumerate(transport_front_candidates(support, me, held_half) + [None]):
            extra = {"offset": off} if off is not None else {}
            if close_rel:
                extra["closeRelease"] = True
            receipt = await ego.predict("place", on=support["id"], **extra)
            plan = receipt.get("plan") or {}
            if not receipt.get("withinRiskLimit"):
                continue
            dock_yaw = plan.get("yaw")
            front = dock_yaw is None or abs(transport_wrap(float(dock_yaw) - want)) <= 0.6
            tilt = abs(float(plan.get("wristPitch") or 0.0))
            if not front:
                fallback = fallback or off or "none"
                continue
            key = (round(tilt, 2), index)
            if best is None or key < best[0]:
                best = (key, off)
        if best is not None:
            off = best[1]
            extra = {"offset": off} if off is not None else {}
            if close_rel:
                extra["closeRelease"] = True
            receipt = await ego.predict("place", on=support["id"], **extra)
            if receipt.get("withinRiskLimit"):
                try:
                    return await transport_finish(ego, receipt, 900.0, 4, 300.0), support
                except SkillError as exc:
                    ego.log(f"place receipt refused: {str(exc)[:120]}")
        if look < 2:
            summary = await ego.summary()
            await transport_view_approach(ego, summary, support, 1.1 + 0.3 * look)
    if fallback is not None:
        extra = {"offset": fallback} if fallback != "none" else {}
        if close_rel:
            extra["closeRelease"] = True
        receipt = await ego.predict("place", on=support["id"], **extra)
        if receipt.get("withinRiskLimit"):
            return await transport_finish(ego, receipt, 900.0, 4, 300.0), support
    return None, support

def transport_front_candidates(support, me, held_half):
    """Offsets inside the edge that faces me."""
    size = transport_size(support)
    half = [size[0] / 2, size[1] / 2]
    local = transport_support_local(support, me)
    axis = 0 if abs(local[0]) / max(half[0], 1e-3) >= abs(local[1]) / max(half[1], 1e-3) else 1
    other = 1 - axis
    keep = held_half + 0.05
    if half[axis] <= keep or half[other] <= keep:
        return []
    inner = 2 * half[axis] - keep
    depths = []
    for depth in (0.30, 0.24, 0.36):
        depth = round(max(keep, min(inner, depth)), 3)
        if depth not in depths:
            depths.append(depth)
    limit = max(0.0, half[other] - held_half - 0.12)
    base = max(-limit, min(limit, local[other]))
    along = []
    for shift in (0.0, -0.25, 0.25, -0.5, 0.5, -limit - base, limit - base):
        value = round(max(-limit, min(limit, base + shift)), 3)
        if all(abs(value - previous) > 0.05 for previous in along):
            along.append(value)
    out = []
    for value in along:
        for depth in depths:
            off = [0.0, 0.0]
            off[axis] = round((1.0 if local[axis] >= 0 else -1.0) * (half[axis] - depth), 3)
            off[other] = value
            out.append(off)
    return out

def transport_facing_yaw(support, me):
    size = transport_size(support)
    half = [size[0] / 2, size[1] / 2]
    local = transport_support_local(support, me)
    axis = 0 if abs(local[0]) / max(half[0], 1e-3) >= abs(local[1]) / max(half[1], 1e-3) else 1
    normal = [0.0, 0.0]
    normal[axis] = 1.0 if local[axis] >= 0 else -1.0
    yaw = math.radians(support.get("yawDeg") or 0.0)
    wx = math.cos(yaw) * normal[0] - math.sin(yaw) * normal[1]
    wy = math.sin(yaw) * normal[0] + math.cos(yaw) * normal[1]
    return math.atan2(-wy, -wx)

async def transport_fit_free(ego, item):
    """Carry onto a support. The first place omits the offset unless the caller set one."""
    await transport_await(ego)
    summary = await ego.summary()
    summary, support, missing = await transport_bind_id(ego, summary, item.get("destination"))
    if missing is not None:
        return missing
    on_hint = dict(item.get("on_hint") or transport_describe(support) or {})
    support = transport_rematch(summary["objects"], support["id"], on_hint) or support
    source_selector = item.get("source")
    held = transport_held(summary)
    resting = [row for row in summary["objects"] if row["id"] != support["id"] and transport_rests(row, support, "on")]
    if held is None and not source_selector and resting:
        wanted = None
        if item.get("object"):
            wanted = {row["id"] for row in resolve_selector(summary, item["object"])["candidates"]}
        matched = [row for row in resting if wanted is None or row["id"] in wanted]
        if matched:
            return make_result(
                "complete", "A matching track already rests on the destination.",
                held_after=None, candidates=[matched[0]],
            )
    attempts = max(1, int(item.get("attempts") or 3))
    look_first = item.get("look_first") or "auto"
    offset = item.get("offset")
    relation = item.get("relation") or "on"
    history = []
    source = None
    last = None
    hint = dict(item.get("hint") or {})
    for attempt in range(1, attempts + 1):
        summary = await ego.summary()
        held = transport_held(summary)
        if held not in (None, "unknown"):
            requested = transport_requested_id(summary, item.get("object"))
            if requested is not None and held != requested:
                summary, blocked = await transport_release_stranger(
                    ego, summary, held, requested, support,
                )
                if blocked is not None:
                    return blocked
                held = transport_held(summary)
        if held is not None:
            held_id = held
            ego.log(f"attempt {attempt}: already holding {held}")
        else:
            summary, obj, missing = await transport_bind_id(ego, summary, item.get("object"))
            if missing is not None and last is not None:
                obj = transport_rematch(summary["objects"], last.get("id"), hint) 
            if obj is None:
                return missing or make_result(
                    "unknown", "No matching track is available.",
                    held_after=held, remaining=["locate matching tracks"],
                )
            if source_selector and attempt == 1:
                summary, source, _ = await transport_bind_id(ego, summary, source_selector)
            elif source is None and obj.get("on"):
                source = next((row for row in summary["objects"] if row["id"] == obj["on"]), None)
            hint = dict(item.get("hint") or transport_describe(obj) or {})
            if attempt == 1 and not item.get("keep_held_on_failure"):
                if await _transfer_dest_blocked_by_barrier(ego, summary, obj, support):
                    return make_result(
                        "blocked",
                        f"Destination {support['id']} is currently unreachable behind a barrier; map/route around the barrier first or pass keep_held_on_failure=true / use pick_object + move_base + place_held.",
                        held_after=None, remaining=["route around the barrier before transferring"],
                    )
            stale = (obj.get("uncertaintyM") or 0.0) > 0.02 or (obj.get("lastSeenAgoS") or 0.0) > 30.0
            if look_first == "always" or attempt > 1 or (look_first == "auto" and stale):
                await transport_view_approach(ego, summary, obj, 0.9)
                summary = await ego.summary()
                obj = transport_rematch(summary["objects"], obj["id"], hint) or obj
            last = obj
            excl = {str(v) for v in (item.get("exclude") or ())}
            if item.get("keep_contents") or excl or item.get("approach_yaw_rad") is not None:
                picked_id, obj, _why = await transport_pick_tracked(
                    ego, obj, hint, attempt, excl,
                    keep_contents=bool(item.get("keep_contents")),
                    approach_yaw=item.get("approach_yaw_rad"),
                    approach_tol_rad=float(item.get("approach_tol_rad") or 0.2618),
                )
                last = obj
                summary = await ego.summary()
                if picked_id is None:
                    if transport_held(summary) not in (None, "unknown"):
                        return make_result(
                            "blocked", f"Pick aborted to protect container contents: {_why}",
                            held_after=transport_held(summary), remaining=["recover held item and retry"],
                        )
                    held_id = None
                else:
                    held_id = transport_held(summary)
            else:
                job, obj, receipt = await transport_execute(ego, "pick", "target", obj, hint, None, 0.9)
                last = obj
                summary = await ego.summary()
                held_id = transport_held(summary)
            if held_id is None:
                history.append({"attempt": attempt, "pick": obj["id"]})
                continue
        pre_free = await ego.summary()
        sup_pre_f = transport_rematch(pre_free["objects"], support["id"], on_hint, held=held_id) or support
        before_scene_f = {
            row["id"] for row in pre_free["objects"]
            if row.get("id") and row.get("id") != held_id and row.get("existence", 1.0) >= 0.5
        }
        before_on_sup_f = {
            row["id"] for row in pre_free["objects"]
            if row.get("id") not in (held_id, sup_pre_f["id"]) and row.get("existence", 1.0) >= 0.5
            and (transport_rests(row, sup_pre_f, relation) or transport_rests(row, sup_pre_f, "on"))
        }
        job, support = await transport_place_free(ego, support, on_hint, offset)
        verify_hint = hint
        if not verify_hint:
            held_row = next((row for row in summary["objects"] if row.get("id") == held_id), None)
            verify_hint = transport_describe(held_row) or {}
        ok, placed, support = await transport_verify(
            ego, held_id, verify_hint, support, on_hint, None, relation, advisory=True,
            exclude_ids=before_on_sup_f, pre_scene_ids=before_scene_f,
        )
        if ok:
            return {
                **make_result("complete", "The track rests on the destination.", held_after=None),
                "object": placed["id"], "on": support["id"], "attempts": attempt,
                "position": placed.get("position"), "verified": True,
            }
        history.append({"attempt": attempt, "failed": "not verified"})
        last = placed if placed is not None else support
    summary = await ego.summary()
    if transport_held(summary) is not None and not item.get("keep_held_on_failure"):
        down = source
        fallback = item.get("fallback")
        if isinstance(fallback, list) and fallback:
            kind = fallback[0]
            if kind.get("kind") == "support":
                summary, down, _ = await transport_bind_id(ego, summary, kind.get("selector"))
        if down is not None:
            ego.log(f"transfer failed: putting the held track down on {down['id']}")
            await transport_place_free(ego, down, transport_describe(down), None)
    summary = await ego.summary()
    return make_result(
        "blocked", "The track was not verified on the destination.",
        held_after=transport_held(summary), remaining=["repeat the transfer"],
    )

async def transport_place_free(ego, support, hint, offset):
    offsets = [offset] if offset is not None else [None, [0.08, 0.0], [-0.08, 0.0], [0.0, 0.08], [0.0, -0.08]]
    summary = await ego.summary()
    held_id = transport_held(summary)
    held_row = next((row for row in summary.get("objects") or () if row.get("id") == held_id), None)
    close_rel = bool(held_row and "pourable" in (held_row.get("affordances") or ()))
    job = None
    receipt = None
    for off in offsets[:3]:
        extra = {"offset": off} if off is not None else {}
        if close_rel:
            extra["closeRelease"] = True
        job, support, receipt = await transport_execute(ego, "place", "on", support, hint, extra, 1.1)
        if job is not None and job.get("state") == "succeeded":
            return job, support
        if transport_held(await ego.summary()) is None:
            return job, support
        if job is None:
            ego.log(f"place on {support['id']} offset={off}: {transport_short(receipt)}")
    return job, support

async def transport_execute(ego, skill, key, thing, hint, extra=None, look_distance=1.0):
    """Predict and run. A risky prediction looks once, then predicts again."""
    extra = dict(extra or {})
    receipt = await ego.predict(skill, **{key: thing["id"]}, **extra)
    if not receipt.get("feasible") and any("unknown" in str(item) for item in receipt.get("issues") or []):
        fresh = transport_rematch((await ego.summary())["objects"], thing["id"], hint)
        if fresh is not None:
            ego.log(f"{skill}: rematched {thing['id']} -> {fresh['id']}")
            thing = fresh
            receipt = await ego.predict(skill, **{key: thing["id"]}, **extra)
    if not receipt.get("withinRiskLimit"):
        ego.log(f"{skill} on {thing['id']}: {transport_short(receipt)}; observing closer")
        summary = await ego.summary()
        await transport_view_approach(ego, summary, thing, look_distance)
        for _ in range(3):
            thing = transport_rematch((await ego.summary())["objects"], thing["id"], hint) or thing
            receipt = await ego.predict(skill, **{key: thing["id"]}, **extra)
            if receipt.get("withinRiskLimit"):
                break
            await transport_sleep(ego, 1.0)
    if not receipt.get("withinRiskLimit"):
        return None, thing, receipt
    try:
        job = await transport_finish(ego, receipt, 600.0, 6, 300.0)
    except SkillError as exc:
        ego.log(f"{skill}: receipt refused ({str(exc)[:100]}); predicting again")
        receipt = await ego.predict(skill, **{key: thing["id"]}, **extra)
        if not receipt.get("withinRiskLimit"):
            return None, thing, receipt
        job = await transport_finish(ego, receipt, 600.0, 6, 300.0)
    ego.log(f"{skill} {thing['id']}: {job.get('state')} {str(job.get('message'))[:160]}")
    return job, thing, receipt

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


def transport_budget_issue(started, now, budget):
    """A reason the caller budget cannot be met, or None while time remains."""
    try:
        started_f = float(started)
        now_f = float(now)
        budget_f = float(budget)
    except (TypeError, ValueError):
        return "The time budget cannot be checked because the clock is missing."
    if not math.isfinite(started_f) or not math.isfinite(now_f) or not math.isfinite(budget_f):
        return "The time budget cannot be checked because the clock is missing."
    if now_f - started_f > budget_f:
        return "The time budget was exceeded before the release."
    return None


def transport_upright_issue(summary, *, roll=None, held_roll=0.0, held_standing=False):
    """A reason the held track cannot stay upright, or None when it can."""
    if held_standing or abs(float(held_roll or 0.0)) > 0.2 or (roll is not None and abs(float(roll)) > 0.2):
        return "The held track is not upright."
    held = transport_held(summary)
    obj = next((row for row in summary.get("objects") or [] if row.get("id") == held), None)
    if not isinstance(obj, dict) or not obj.get("position"):
        return "The held track has no pose, so upright handling cannot be checked."
    orientation = obj.get("orientation")
    if isinstance(orientation, str) and orientation.strip():
        if orientation.strip().lower() not in ("upright", "vertical"):
            return "The held track is not upright."
        return None
    size = obj.get("extentM") or obj.get("sizeM")
    if not isinstance(size, (list, tuple)) or len(size) < 3:
        return "The held track has no pose, so upright handling cannot be checked."
    try:
        wide = max(float(size[0]), float(size[1]))
        tall = float(size[2])
    except (TypeError, ValueError):
        return "The held track has no pose, so upright handling cannot be checked."
    if not math.isfinite(wide) or not math.isfinite(tall) or wide > tall:
        return "The held track is not upright."
    return None


def transport_requested_id(summary, selector):
    """The id a selector names when that id is explicit or the only match."""
    if not isinstance(selector, dict):
        return None
    if "id" in selector and not any(key in selector for key in ("category", "exclude", "on", "near", "order_by")):
        return selector["id"]
    resolved = resolve_selector(summary, selector)
    selected = resolved.get("selected")
    if isinstance(selected, dict) and selected.get("id"):
        return selected["id"]
    candidates = [row for row in resolved.get("candidates") or [] if isinstance(row, dict)]
    if len(candidates) == 1:
        return candidates[0].get("id")
    return None


async def transport_release_stranger(ego, summary, held_id, requested_id, destination):
    """Set down a track that is not the one this transfer asked for."""
    stranger = next((row for row in summary["objects"] if row.get("id") == held_id), None)
    home = None
    at = None
    if stranger is not None and stranger.get("on"):
        home = next((row for row in summary["objects"] if row.get("id") == stranger["on"]), None)
        if stranger.get("position"):
            at = [float(stranger["position"][0]), float(stranger["position"][1])]
    if home is None:
        home = destination
    if home is None:
        return summary, make_result(
            "blocked",
            f"The hand holds {held_id} instead of {requested_id}, and there is nowhere to set it down.",
            held_after=held_id,
            remaining=["set down the held track and grasp the requested one"],
            facts=[make_fact(
                f"The hand holds {held_id} instead of {requested_id}.", "observed",
                {"method": "ego.summary", "id": held_id, "t": summary.get("t")},
            )],
        )
    await transport_put_back(ego, home, at)
    summary = await ego.summary()
    still = transport_held(summary)
    if still not in (None, "unknown"):
        return summary, make_result(
            "blocked",
            f"The hand still holds {still} instead of {requested_id}.",
            held_after=still,
            remaining=["set down the held track and grasp the requested one"],
            facts=[make_fact(
                f"The hand holds {still} instead of {requested_id}.", "observed",
                {"method": "ego.summary", "id": still, "t": summary.get("t")},
            )],
        )
    return summary, None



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

def _grasp_inner_tracks(summary, obj):
    """Other non-held tracks resting inside obj's oriented XY footprint."""
    pos = obj.get("position") or ()
    size = obj.get("sizeM") or obj.get("extentM") or ()
    if len(pos) < 3 or len(size) < 2:
        return []
    affs = set(obj.get("affordances") or ())
    if "flat" in affs or (len(size) >= 3 and float(size[2]) < 0.025):
        return []
    ox, oy, oz = float(pos[0]), float(pos[1]), float(pos[2])
    sx, sy = float(size[0]), float(size[1])
    hx, hy = sx / 2.0, sy / 2.0
    hz = float(size[2]) / 2.0 if len(size) >= 3 else 0.03
    if min(hx, hy) < 0.02:
        return []
    obj_area = sx * sy
    yaw = math.radians(float(obj.get("yawDeg") or 0.0))
    c, s = math.cos(yaw), math.sin(yaw)
    inner = []
    for row in summary.get("objects") or ():
        rid = row.get("id")
        if not rid or rid == obj.get("id") or row.get("existence", 1.0) < 0.5:
            continue
        rpos = row.get("position") or ()
        if len(rpos) < 3 or float(rpos[2]) < oz - hz - 0.003 or float(rpos[2]) > oz + hz + 0.35:
            continue
        rsize = row.get("sizeM") or row.get("extentM") or ()
        if len(rsize) >= 2:
            rsx, rsy = float(rsize[0]), float(rsize[1])
            if (rsx * rsy >= obj_area * 0.92
                    or max(rsx, rsy) >= max(sx, sy) + 0.01
                    or min(rsx, rsy) >= min(sx, sy) + 0.02):
                continue
        dx, dy = float(rpos[0]) - ox, float(rpos[1]) - oy
        lx = c * dx + s * dy
        ly = -s * dx + c * dy
        if abs(lx) <= hx + 0.015 and abs(ly) <= hy + 0.015:
            inner.append((row, lx, ly))
    return inner

def _grasp_safest_rim_bearing(summary, obj):
    """World bearing from obj toward the rim midpoint farthest from inner tracks (broadside on tie)."""
    inner = _grasp_inner_tracks(summary, obj)
    if not inner:
        return None
    size = obj.get("sizeM") or obj.get("extentM") or ()
    hx, hy = float(size[0]) / 2.0, float(size[1]) / 2.0
    yaw = math.radians(float(obj.get("yawDeg") or 0.0))
    # Rim midpoints in local frame: (rx, ry, local_normal_angle, edge_length)
    rims = (
        (hx, 0.0, 0.0, 2.0 * hy),
        (-hx, 0.0, math.pi, 2.0 * hy),
        (0.0, hy, math.pi / 2.0, 2.0 * hx),
        (0.0, -hy, -math.pi / 2.0, 2.0 * hx),
    )
    me = summary.get("self") or {}
    pos = obj.get("position") or (0.0, 0.0)
    cur_ang = math.atan2(float(me.get("y", pos[1])) - float(pos[1]),
                         float(me.get("x", pos[0])) - float(pos[0]))
    best = None
    for rx, ry, local_ang, edge_len in rims:
        min_d = min(math.hypot(rx - lx, ry - ly) for _, lx, ly in inner)
        world_ang = transport_wrap(yaw + local_ang)
        turn_cost = abs(transport_wrap(world_ang - cur_ang))
        score = (round(min_d, 3), round(edge_len, 3), -round(turn_cost, 2))
        if best is None or score > best[0]:
            best = (score, world_ang)
    return best[1] if best is not None else None

async def _grasp_ensure_pourable(ego, summary, obj, *, had_inner=False, keep_contents=False, protected_ids=()):
    """Annotate ONLY 'pourable' (never 'container') on a loaded open container so pick uses rim + gentle motion.

    Compact closed containers (< 0.25 m) without visible inner tracks defer 'pourable' until after lift so
    native pick uses a balanced center grasp instead of extreme rim leverage.
    """
    orig_affs = list(obj.get("affordances") or ())
    affs = set(orig_affs)
    if "pullable" in affs or "support-surface" in affs or "flat" in affs:
        return False, orig_affs
    if "receptacle" in affs and not keep_contents:
        return False, orig_affs
    size = obj.get("sizeM") or obj.get("extentM") or ()
    pos = obj.get("position") or ()
    if len(size) < 3 or len(pos) < 3:
        return False, orig_affs
    sx, sy, sz = float(size[0]), float(size[1]), float(size[2])
    if max(sx, sy) >= 0.70 or sz >= 0.45 or sz < (0.02 if keep_contents else 0.035):
        return False, orig_affs
    protected_inside = False
    if protected_ids:
        ox, oy, oz = float(pos[0]), float(pos[1]), float(pos[2])
        hx, hy, hz = sx / 2.0, sy / 2.0, sz / 2.0
        yaw = math.radians(float(obj.get("yawDeg") or 0.0))
        c, s = math.cos(yaw), math.sin(yaw)
        pid_set = set(protected_ids)
        for row in summary.get("objects") or ():
            if row.get("id") not in pid_set or row.get("id") == obj.get("id"):
                continue
            rpos = row.get("position") or ()
            if len(rpos) < 3 or float(rpos[2]) < oz - hz - 0.04 or float(rpos[2]) > oz + hz + 0.35:
                continue
            dx, dy = float(rpos[0]) - ox, float(rpos[1]) - oy
            lx = c * dx + s * dy
            ly = -s * dx + c * dy
            if abs(lx) <= hx + 0.03 and abs(ly) <= hy + 0.03:
                protected_inside = True
                break
    compact_closed = bool(
        keep_contents and not had_inner and not protected_inside
        and "receptacle" not in affs and max(sx, sy) < 0.25
    )
    if compact_closed:
        if "pourable" in affs:
            try:
                await ego.annotate(obj["id"], affordances=sorted(affs - {"pourable"}))
                ego.log(f"pick {obj['id']}: temporarily cleared 'pourable' for compact center grasp")
                return True, orig_affs
            except Exception:  # noqa: BLE001
                return False, orig_affs
        return False, orig_affs
    if "pourable" in affs:
        return False, orig_affs
    should_mark = bool(had_inner or protected_inside or keep_contents)
    if not should_mark:
        return False, orig_affs
    new_affs = sorted(affs | {"pourable"})
    try:
        await ego.annotate(obj["id"], affordances=new_affs)
        ego.log(f"pick {obj['id']}: annotated 'pourable' for rim-safe gentle carry")
        return True, orig_affs
    except Exception as exc:  # noqa: BLE001 - best-effort gentle rim hint
        ego.log(f"pick {obj['id']}: pourable annotate skipped: {str(exc)[:100]}")
        return False, orig_affs

async def _grasp_mark_held_pourable(ego, summary, held_id, orig_obj):
    """Ensure a held keep_contents container has 'pourable' active post-lift for gentle transit and release."""
    row = next((r for r in summary.get("objects") or () if r.get("id") == held_id), None) or orig_obj or {}
    affs = set(row.get("affordances") or ())
    if "pourable" in affs or "pullable" in affs or "support-surface" in affs or "flat" in affs:
        return
    size = row.get("sizeM") or row.get("extentM") or (orig_obj or {}).get("sizeM") or ()
    if len(size) < 3:
        return
    sx, sy, sz = float(size[0]), float(size[1]), float(size[2])
    if max(sx, sy) >= 0.70 or sz >= 0.45 or sz < 0.02:
        return
    try:
        await ego.annotate(held_id, affordances=sorted(affs | {"pourable"}))
        ego.log(f"pick {held_id}: post-lift annotated 'pourable' for gentle carry")
    except Exception:  # noqa: BLE001
        pass


def _grasp_container_left_behind(summary, orig_obj, start_xy):
    """Return container track still freshly resting at start_xy (same z, category, color & footprint) after a pick."""
    if start_xy is None or not orig_obj:
        return None
    orig_pos = orig_obj.get("position") or ()
    orig_z = float(orig_pos[2]) if len(orig_pos) >= 3 else None
    orig_size = orig_obj.get("sizeM") or orig_obj.get("extentM") or ()
    orig_fp = max(float(orig_size[0]), float(orig_size[1])) if len(orig_size) >= 2 else 0.0
    if orig_fp < 0.20:
        return None
    orig_cat = orig_obj.get("category")
    orig_color = orig_obj.get("color")
    held = transport_held(summary)
    for row in summary.get("objects") or ():
        if row.get("id") == held or row.get("existence", 1.0) < 0.5:
            continue
        seen_ago = row.get("lastSeenAgoS")
        if seen_ago is not None and float(seen_ago) > 5.0:
            continue
        if orig_color and row.get("color") and row.get("color") != orig_color:
            continue
        rpos = row.get("position") or ()
        rsize = row.get("sizeM") or row.get("extentM") or ()
        if len(rpos) < 2 or len(rsize) < 2:
            continue
        if orig_z is not None and len(rpos) >= 3 and abs(float(rpos[2]) - orig_z) > 0.08:
            continue
        rfp = max(float(rsize[0]), float(rsize[1]))
        if math.hypot(float(rpos[0]) - start_xy[0], float(rpos[1]) - start_xy[1]) <= 0.08:
            if abs(rfp - orig_fp) <= 0.05 and (not orig_cat or row.get("category") == orig_cat):
                return row
    return None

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

def _grasp_approach_ok(receipt, approach_yaw, approach_tol_rad):
    """True when no approach heading was requested or receipt.plan.yaw is within tolerance."""
    if approach_yaw is None:
        return True, None
    plan = (receipt or {}).get("plan") or {}
    plan_yaw = plan.get("yaw")
    if plan_yaw is None or not _finite_number(plan_yaw):
        return False, None
    err = abs(transport_wrap(float(plan_yaw) - float(approach_yaw)))
    return err <= float(approach_tol_rad), float(plan_yaw)

def transport_face_toward_yaw(summary, place_xy, face_toward, feature_axis_rad=math.pi / 2.0):
    """Compute world release yaw so a local feature axis points from place_xy toward face_toward."""
    if place_xy is None or face_toward is None:
        return None, "missing reference point for face_toward"
    ref_xy = None
    if isinstance(face_toward, dict) and ("xy" in face_toward or "frame" in face_toward):
        ref_xy = face_toward.get("xy")
    else:
        resolved = resolve_selector(summary, face_toward)
        selected = resolved.get("selected")
        if selected is None:
            if resolved.get("candidates"):
                return None, "ambiguous face_toward selector"
            return None, "no track matches face_toward selector"
        ref_xy = _object_xy(selected)
    if ref_xy is None or len(ref_xy) < 2:
        return None, "face_toward target has no map position"
    dx = float(ref_xy[0]) - float(place_xy[0])
    dy = float(ref_xy[1]) - float(place_xy[1])
    if math.hypot(dx, dy) < 1e-4:
        return None, "face_toward reference coincides with placement point"
    bearing = math.atan2(dy, dx)
    return transport_wrap(bearing - float(feature_axis_rad)), None

def _grasp_on_approach_ray(summary, obj, approach_yaw, approach_tol_rad):
    """True when robot already stands cleanly on the requested approach ray with a fresh low-uncertainty track."""
    if approach_yaw is None or float(obj.get("uncertaintyM") or 0.0) > 0.02 or float(obj.get("lastSeenAgoS") or 0.0) > 30.0:
        return False
    me = summary.get("self") or {}
    pos = obj.get("position") or ()
    if len(pos) < 2 or not (_finite_number(me.get("x")) and _finite_number(me.get("y")) and _finite_number(me.get("yawDeg"))):
        return False
    dx = float(pos[0]) - float(me["x"])
    dy = float(pos[1]) - float(me["y"])
    dist = math.hypot(dx, dy)
    if dist < 0.55 or dist > 1.55:
        return False
    ray_err = abs(transport_wrap(math.atan2(dy, dx) - float(approach_yaw)))
    face_err = abs(transport_wrap(math.radians(float(me["yawDeg"])) - float(approach_yaw)))
    return ray_err <= min(float(approach_tol_rad), 0.15) and face_err <= float(approach_tol_rad)

def _grasp_approach_distance(summary, obj, stand_ang, base_dist=0.85):
    """Ensure pre-position distance along stand_ang clears obj's support half-extent."""
    sup_id = obj.get("on")
    if not sup_id:
        return base_dist
    sup = next((row for row in (summary.get("objects") or ()) if row.get("id") == sup_id), None)
    sz = (sup or {}).get("sizeM") or (sup or {}).get("extentM") or ()
    if not sup or len(sz) < 2:
        return base_dist
    syaw = math.radians(float(sup.get("yawDeg") or 0.0))
    rel = stand_ang - syaw
    edge_r = abs((float(sz[0]) / 2.0) * math.cos(rel)) + abs((float(sz[1]) / 2.0) * math.sin(rel))
    return max(base_dist, edge_r + 0.50)

async def transport_approach_broadside(ego, summary, support):
    """Best-effort move to a large support's broadside when holding a pourable load on a narrow end."""
    if not support or not support.get("position"):
        return summary
    sz = support.get("sizeM") or support.get("extentM") or ()
    me = summary.get("self") or {}
    if len(sz) < 2 or not (_finite_number(me.get("x")) and _finite_number(me.get("y"))):
        return summary
    sx, sy = float(sz[0]), float(sz[1])
    if max(sx, sy) < 0.80 or abs(sx - sy) < 0.15:
        return summary
    cx, cy = float(support["position"][0]), float(support["position"][1])
    mx, my = float(me["x"]), float(me["y"])
    yaw = math.radians(float(support.get("yawDeg") or 0.0))
    c, s = math.cos(yaw), math.sin(yaw)
    lx_me = c * (mx - cx) + s * (my - cy)
    ly_me = -s * (mx - cx) + c * (my - cy)
    hx, hy = sx / 2.0, sy / 2.0
    # Only reposition if currently approaching from the narrow/short end (long reach to centre).
    if sx >= sy:
        if abs(ly_me) / max(hy, 1e-3) >= abs(lx_me) / max(hx, 1e-3):
            return summary
        signs = (1.0, -1.0) if ly_me >= 0.0 else (-1.0, 1.0)
        targets = [(0.0, sg * (hy + 0.56)) for sg in signs]
    else:
        if abs(lx_me) / max(hx, 1e-3) >= abs(ly_me) / max(hy, 1e-3):
            return summary
        signs = (1.0, -1.0) if lx_me >= 0.0 else (-1.0, 1.0)
        targets = [(sg * (hx + 0.56), 0.0) for sg in signs]
    held_cur = transport_held(summary)
    skip_ids = {held_cur} if held_cur not in (None, "unknown") else ()
    boxes = transport_support_boxes(summary.get("objects") or (), exclude_ids=skip_ids)
    for lx, ly in targets:
        wx = cx + c * lx - s * ly
        wy = cy + s * lx + c * ly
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
            return await ego.summary()
    return summary

async def transport_refresh_support(ego, summary, support, *, close_rel=False, strict_offset=False):
    """Refresh stale or distant destination support localization before placing."""
    pos = support.get("position") or ()
    if len(pos) < 2 or not (_finite_number(pos[0]) and _finite_number(pos[1])):
        return summary, support
    me_row = summary.get("self") or {}
    me = [float(me_row.get("x", pos[0])), float(me_row.get("y", pos[1]))]
    ssz = support.get("sizeM") or support.get("extentM") or ()
    sx = float(ssz[0]) if len(ssz) >= 1 and _finite_number(ssz[0]) else 0.0
    sy = float(ssz[1]) if len(ssz) >= 2 and _finite_number(ssz[1]) else 0.0
    small_sup = (len(ssz) < 2) or (min(sx, sy) <= 0.55)
    sup_unc = float(support.get("uncertaintyM") or 0.0)
    sup_age = float(support.get("lastSeenAgoS") or 0.0)
    dist = transport_distance(me, pos[:2])
    need_refresh = (small_sup and sup_unc >= 0.05) or (
        (close_rel or strict_offset) and (sup_unc >= 0.025 or dist > 1.5 or sup_age > 15.0)
    )
    if not need_refresh:
        if close_rel:
            summary = await transport_approach_broadside(ego, summary, support)
            support = next((row for row in summary.get("objects") or () if row.get("id") == support["id"]), support)
        return summary, support
    side_ang = None
    abs_side = False
    if close_rel and max(sx, sy) >= 0.80 and abs(sx - sy) >= 0.08:
        syaw = math.radians(float(support.get("yawDeg") or 0.0))
        c, s = math.cos(syaw), math.sin(syaw)
        dx, dy = me[0] - float(pos[0]), me[1] - float(pos[1])
        lx, ly = c * dx + s * dy, -s * dx + c * dy
        if sx >= sy:
            side_ang = transport_wrap(syaw + (math.pi / 2.0 if ly >= 0.0 else -math.pi / 2.0))
        else:
            side_ang = transport_wrap(syaw + (0.0 if lx >= 0.0 else math.pi))
        abs_side = True
    ego.log(f"refresh support {support['id']}: unc={sup_unc:.3f} m dist={dist:.2f} m age={sup_age:.1f} s")
    await transport_view_approach(ego, summary, support, 1.1, side=side_ang, absolute=abs_side)
    summary = await ego.summary()
    support = next((row for row in summary.get("objects") or () if row.get("id") == support["id"]), support)
    return summary, support


async def _place_optimize_gentle_reach(
    ego, support, extra, receipt, *, center_target=False, spot_excluded=None, allow_180_flip=False,
    predict_budget=None, time_budget_s=None, started_t=None, held_obj=None,
):
    """Minimize reach on gentle-load placements via near-side rim 180-deg flip and footprint-bounded inward bias."""
    if not extra.get("closeRelease"):
        return extra, receipt

    async def _can_probe(need=1):
        if predict_budget is not None:
            limit = predict_budget.get("limit")
            if limit is not None and predict_budget["used"] + int(need) > limit:
                return False
        if time_budget_s is not None:
            clock = await ego.summary()
            if transport_budget_issue(started_t, clock.get("t"), time_budget_s):
                return False
        return True

    def _plan_path_len(p):
        pl = (p or {}).get("pathLength")
        if _finite_number(pl) and float(pl) >= 0.0:
            return float(pl)
        pts = (p or {}).get("path")
        if not isinstance(pts, (list, tuple)) or not pts:
            return None
        for pt in pts:
            if not (isinstance(pt, (list, tuple)) and len(pt) >= 2 and _finite_number(pt[0]) and _finite_number(pt[1])):
                return None
        if len(pts) == 1:
            return 0.0
        total = 0.0
        for i in range(len(pts) - 1):
            a, b = pts[i], pts[i + 1]
            total += math.hypot(float(b[0]) - float(a[0]), float(b[1]) - float(a[1]))
        return total

    plan = receipt.get("plan") or {}
    plan_reach = plan.get("reach")
    plan_yaw = plan.get("yaw")
    if not (_finite_number(plan_reach) and _finite_number(plan_yaw)):
        return extra, receipt
    plan_reach = float(plan_reach)
    plan_path_len = _plan_path_len(plan)
    safe_target = 0.350
    long_drive = allow_180_flip and extra.get("yaw") is not None and plan_path_len is not None and plan_path_len > 1.0
    if plan_reach <= 0.352 and not long_drive:
        return extra, receipt
    # Step 1: When orientation is symmetric (auto-squared/along_edge, never explicit caller yaw), test a 180-deg
    # flip so the gripped rim sits on the near side while preserving exact edge alignment — triggered both when
    # reach > 0.352 m (even with wristPitch >= 0.15) and when the initial yaw forces a long (> 1.0 m) drive-around.
    if allow_180_flip and extra.get("yaw") is not None and await _can_probe():
        fy = round(transport_wrap(float(extra["yaw"]) + math.pi), 4)
        cand_extra = dict(extra)
        cand_extra["yaw"] = fy
        if predict_budget is not None:
            predict_budget["used"] += 1
        try:
            cand = await ego.predict("place", on=support["id"], **cand_extra)
        except Exception:  # noqa: BLE001
            cand = None
        if cand and cand.get("withinRiskLimit"):
            cand_plan = cand.get("plan") or {}
            cand_spot = cand_plan.get("spot")
            cand_reach = cand_plan.get("reach")
            cand_yaw = cand_plan.get("yaw")
            cand_path_len = _plan_path_len(cand_plan)
            shorter_reach = _finite_number(cand_reach) and float(cand_reach) < plan_reach - 0.05
            risk_ok = float(cand.get("risk") or 0.0) <= float(receipt.get("risk") or 0.0) + 0.05
            shorter_drive = (
                long_drive and risk_ok and cand_path_len is not None and _finite_number(cand_reach)
                and float(cand_reach) <= max(plan_reach + 0.02, 0.355)
                and cand_path_len < plan_path_len - 0.60
            )
            if (spot_excluded is None or not spot_excluded(cand_spot)) and (shorter_reach or shorter_drive):
                p_from = f"{plan_path_len:.2f}" if plan_path_len is not None else "?"
                p_to = f"{cand_path_len:.2f}" if cand_path_len is not None else "?"
                ego.log(
                    f"gentle rim flip on {support['id']}: reach {plan_reach:.3f} -> {float(cand_reach):.3f} m, "
                    f"path {p_from} -> {p_to} m (yaw={fy})"
                )
                extra, receipt = cand_extra, cand
                plan = cand_plan
                plan_reach = float(cand_reach)
                if _finite_number(cand_yaw):
                    plan_yaw = cand_yaw
                if plan_reach <= 0.352:
                    return extra, receipt
    if plan_reach <= 0.352:
        return extra, receipt
    # Step 1b: When an explicit heading was requested (cannot flip yaw) and the gripped rim sits on the far side
    # (reach > 0.46 m or tilted wrist), reposition the base to the opposite broadside so exact yaw is preserved
    # while bringing the gripped rim to the near side. Reserve budget for navigate + post-move place before moving.
    pitch_now = (receipt.get("plan") or {}).get("wristPitch")
    far_side_rim = plan_reach > 0.46 or (pitch_now is not None and _finite_number(pitch_now) and abs(float(pitch_now)) >= 0.15)
    if (not allow_180_flip and extra.get("yaw") is not None and far_side_rim and await _can_probe(need=2)):
        sup_sz_b = support.get("extentM") or support.get("sizeM") or ()
        sup_pos_b = support.get("position") or ()
        if len(sup_sz_b) >= 2 and len(sup_pos_b) >= 2 and max(float(sup_sz_b[0]), float(sup_sz_b[1])) >= 0.60:
            snap_b = await ego.summary()
            me_b = snap_b.get("self") or {}
            if _finite_number(me_b.get("x")) and _finite_number(me_b.get("y")):
                sx_b, sy_b = float(sup_sz_b[0]), float(sup_sz_b[1])
                cx_b, cy_b = float(sup_pos_b[0]), float(sup_pos_b[1])
                mx_b, my_b = float(me_b["x"]), float(me_b["y"])
                syaw_b = math.radians(float(support.get("yawDeg") or 0.0))
                cb, sb = math.cos(syaw_b), math.sin(syaw_b)
                lx_b = cb * (mx_b - cx_b) + sb * (my_b - cy_b)
                ly_b = -sb * (mx_b - cx_b) + cb * (my_b - cy_b)
                # Project planned dock forward (+cos(plan_yaw), +sin(plan_yaw)) across support to find opposite broadside.
                fwd_x, fwd_y = math.cos(float(plan_yaw)), math.sin(float(plan_yaw))
                dlx_p = cb * fwd_x + sb * fwd_y
                dly_p = -sb * fwd_x + cb * fwd_y
                if sx_b >= sy_b:
                    opp_sign = (1.0 if dly_p >= 0.0 else -1.0) if abs(dly_p) >= 0.25 else (-1.0 if ly_b >= 0.0 else 1.0)
                    opp_lx, opp_ly = 0.0, opp_sign * (sy_b / 2.0 + 0.56)
                else:
                    opp_sign = (1.0 if dlx_p >= 0.0 else -1.0) if abs(dlx_p) >= 0.25 else (-1.0 if lx_b >= 0.0 else 1.0)
                    opp_lx, opp_ly = opp_sign * (sx_b / 2.0 + 0.56), 0.0
                wx_b = cx_b + cb * opp_lx - sb * opp_ly
                wy_b = cy_b + sb * opp_lx + cb * opp_ly
                held_b = transport_held(snap_b)
                skip_b = {held_b} if held_b not in (None, "unknown") else ()
                boxes_b = transport_support_boxes(snap_b.get("objects") or (), exclude_ids=skip_b)
                if not boxes_b or transport_clear_of(boxes_b, wx_b, wy_b, 0.46):
                    nav_yaw_b = math.atan2(cy_b - wy_b, cx_b - wx_b)
                    if predict_budget is not None:
                        predict_budget["used"] += 1
                    try:
                        nav_r = await ego.predict("navigate", x=round(wx_b, 3), y=round(wy_b, 3), yaw=round(nav_yaw_b, 4))
                    except Exception:  # noqa: BLE001
                        nav_r = None
                    nav_risk = (nav_r or {}).get("risk")
                    nav_path = ((nav_r or {}).get("plan") or {}).get("path") or []
                    if (nav_r and nav_r.get("feasible") and nav_r.get("withinRiskLimit")
                            and _finite_number(nav_risk) and float(nav_risk) <= 0.08 and nav_path):
                        p_gap_b, _, _ = transport_path_clearance(nav_path, boxes_b)
                        if p_gap_b >= 0.44:
                            moved_ok = False
                            try:
                                nav_job = await transport_finish(ego, nav_r, 600.0, 6, 300.0)
                                moved_ok = nav_job.get("state") == "succeeded"
                            except SkillError:
                                moved_ok = False
                            if moved_ok:
                                snap_after = await ego.summary()
                                if transport_held(snap_after) in (None, "unknown"):
                                    return extra, {"withinRiskLimit": False, "feasible": False, "issues": ["held item lost during reposition"]}
                                if predict_budget is not None:
                                    predict_budget["used"] += 1
                                try:
                                    cand = await ego.predict("place", on=support["id"], **extra)
                                except Exception:  # noqa: BLE001
                                    cand = None
                                if cand and cand.get("withinRiskLimit"):
                                    cand_plan = cand.get("plan") or {}
                                    cand_spot = cand_plan.get("spot")
                                    cand_reach = cand_plan.get("reach")
                                    cand_yaw = cand_plan.get("yaw")
                                    if (spot_excluded is None or not spot_excluded(cand_spot)) and _finite_number(cand_reach):
                                        ego.log(f"gentle opposite-side reposition on {support['id']}: reach {plan_reach:.3f} -> {float(cand_reach):.3f} m")
                                        receipt = cand
                                        plan = cand_plan
                                        plan_reach = float(cand_reach)
                                        if _finite_number(cand_yaw):
                                            plan_yaw = cand_yaw
                                        if plan_reach <= 0.352:
                                            return extra, receipt
                                    else:
                                        return extra, {"withinRiskLimit": False, "feasible": False, "issues": ["repositioned placement spot excluded"]}
                                else:
                                    # Pose changed: invalidate stale pre-navigation receipt rather than executing it.
                                    return extra, (cand if isinstance(cand, dict) else {"withinRiskLimit": False, "feasible": False, "issues": ["repositioned placement plan unavailable"]})
    pitch = (receipt.get("plan") or {}).get("wristPitch")
    if pitch is not None and _finite_number(pitch) and abs(float(pitch)) >= 0.15:
        return extra, receipt
    if not center_target or plan_reach <= 0.352 or not await _can_probe():
        return extra, receipt
    hsz = (held_obj or {}).get("extentM") or (held_obj or {}).get("sizeM") or ()
    if len(hsz) >= 2 and _finite_number(hsz[0]) and _finite_number(hsz[1]):
        hx_h, hy_h = float(hsz[0]) / 2.0, float(hsz[1]) / 2.0
        held_fp = max(float(hsz[0]), float(hsz[1]))
        max_bias = min(0.072, max(0.030, 0.25 * held_fp))
    else:
        hx_h, hy_h = 0.0, 0.0
        max_bias = 0.055
    bias = min(max_bias, plan_reach - safe_target)
    if bias < 0.008:
        return extra, receipt
    # Step 2: Shift opposite plan["yaw"] (toward the docked base) in support-local coordinates, bounded by support interior.
    syaw = math.radians(float(support.get("yawDeg") or 0.0))
    ux_w = -math.cos(float(plan_yaw))
    uy_w = -math.sin(float(plan_yaw))
    c, s = math.cos(syaw), math.sin(syaw)
    dir_lx = c * ux_w + s * uy_w
    dir_ly = -s * ux_w + c * uy_w
    base_off = extra.get("offset") or [0.0, 0.0]
    bx, by = float(base_off[0]), float(base_off[1])
    sup_sz = support.get("extentM") or support.get("sizeM") or ()
    if len(sup_sz) >= 2 and _finite_number(sup_sz[0]) and _finite_number(sup_sz[1]) and max(hx_h, hy_h) > 0.0:
        sup_unc = float(support.get("uncertaintyM") or 0.0)
        edge_keep = float(extra.get("edgeKeep") or 0.03)
        cand_yaw = extra.get("yaw")
        if cand_yaw is not None and _finite_number(cand_yaw):
            rel_yaw = float(cand_yaw) - syaw
            rc, rs = abs(math.cos(rel_yaw)), abs(math.sin(rel_yaw))
            proj_hx = rc * hx_h + rs * hy_h
            proj_hy = rs * hx_h + rc * hy_h
        else:
            proj_hx = proj_hy = max(hx_h, hy_h)
        pad = edge_keep + 2.0 * sup_unc + 0.005
        lim_x = max(0.0, float(sup_sz[0]) / 2.0 - (proj_hx + pad))
        lim_y = max(0.0, float(sup_sz[1]) / 2.0 - (proj_hy + pad))
        avail = bias
        if abs(dir_lx) > 1e-6:
            edge_x = (lim_x - bx) / dir_lx if dir_lx > 0.0 else (-lim_x - bx) / dir_lx
            avail = min(avail, max(0.0, edge_x))
        if abs(dir_ly) > 1e-6:
            edge_y = (lim_y - by) / dir_ly if dir_ly > 0.0 else (-lim_y - by) / dir_ly
            avail = min(avail, max(0.0, edge_y))
        bias = avail
        if bias < 0.008:
            return extra, receipt
    new_off = [round(bx + dir_lx * bias, 4), round(by + dir_ly * bias, 4)]
    if math.hypot(new_off[0], new_off[1]) > max_bias + 0.002:
        return extra, receipt
    cand_extra = dict(extra)
    cand_extra["offset"] = new_off
    if predict_budget is not None:
        predict_budget["used"] += 1
    try:
        cand = await ego.predict("place", on=support["id"], **cand_extra)
    except Exception:  # noqa: BLE001
        return extra, receipt
    if not cand.get("withinRiskLimit"):
        return extra, receipt
    cand_spot = (cand.get("plan") or {}).get("spot")
    if spot_excluded is not None and spot_excluded(cand_spot):
        return extra, receipt
    cand_reach = (cand.get("plan") or {}).get("reach")
    crossed_safe = _finite_number(cand_reach) and float(cand_reach) <= 0.355 < plan_reach
    if _finite_number(cand_reach) and (crossed_safe or float(cand_reach) < plan_reach - 0.016):
        ego.log(f"gentle reach optimize on {support['id']}: reach {plan_reach:.3f} -> {float(cand_reach):.3f} m at offset {new_off}")
        return cand_extra, cand
    return extra, receipt


async def _transfer_dest_blocked_by_barrier(ego, summary, obj, support):
    """Read-only pre-pick route probe when an intervening barrier bisects source and destination."""
    obj_xy = _object_xy(obj)
    sup_xy = _object_xy(support)
    if obj_xy is None or sup_xy is None:
        return False
    if obj.get("on") == support.get("id") or transport_distance(obj_xy, sup_xy) <= 2.5:
        return False
    skip = {obj.get("id"), support.get("id")}
    if obj.get("on"):
        skip.add(obj.get("on"))
    boxes = transport_support_boxes(summary.get("objects") or (), exclude_ids=skip)
    if not boxes:
        return False
    direct_gap, _, _ = transport_path_clearance([obj_xy, sup_xy], boxes)
    if direct_gap >= 0.35:
        return False
    ssz = support.get("sizeM") or support.get("extentM") or ()
    shx = float(ssz[0]) / 2.0 if len(ssz) >= 1 and _finite_number(ssz[0]) else 0.30
    shy = float(ssz[1]) / 2.0 if len(ssz) >= 2 and _finite_number(ssz[1]) else 0.30
    syaw = math.radians(float(support.get("yawDeg") or 0.0))
    diag_r = math.hypot(shx, shy)
    base_ang = math.atan2(obj_xy[1] - sup_xy[1], obj_xy[0] - sup_xy[0])
    all_boxes = transport_support_boxes(summary.get("objects") or (), exclude_ids={obj.get("id")})
    probed = 0
    infeasible_count = 0
    for off in (0.0, math.pi / 2.0, -math.pi / 2.0, math.pi, 0.75, -0.75):
        if probed >= 3:
            break
        ang = transport_wrap(base_ang + off)
        rel = ang - syaw
        edge_r = min(shx / max(abs(math.cos(rel)), 1e-6), shy / max(abs(math.sin(rel)), 1e-6), diag_r)
        stand_r = edge_r + 0.55
        vx = sup_xy[0] + stand_r * math.cos(ang)
        vy = sup_xy[1] + stand_r * math.sin(ang)
        if all_boxes and not transport_clear_of(all_boxes, vx, vy, 0.36):
            continue
        try:
            rcpt = await ego.predict("navigate", x=round(vx, 3), y=round(vy, 3), yaw=round(math.atan2(sup_xy[1] - vy, sup_xy[0] - vx), 4))
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(rcpt, dict):
            continue
        probed += 1
        if rcpt.get("withinRiskLimit") or rcpt.get("feasible"):
            return False
        if rcpt.get("feasible") is False:
            infeasible_count += 1
    return probed > 0 and infeasible_count == probed


async def run(ego, params):
    return await transport_transfer_run(ego, params)
