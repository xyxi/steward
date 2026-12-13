"""Transport skill. Shared helpers are inlined from skill_src."""
import json
import math

from steward_roboscript.skills.api import SkillError

NAME = "place_held"
LAYER = "skill"
DESCRIPTION = (
    "Put the held track on the selected support and leave it there. "
    "Use transfer_object when the job is to move a track onto a support. No prior locate call is needed. "
    "One call for the requested release: {\"support\": {\"category\": [\"crate\"], \"order_by\": \"nearest\"}, "
    "\"settle\": \"reach\"}. "
    "One call for one known support: {\"support\": {\"id\": \"e:12\"}, \"settle\": \"edge\"}."
)
PARAMS = {
    "support": "Selector of the support that receives the held track. Pass a category from the job instruction. An id is optional and only for a track already reported.",
    "supports": "Optional ordered selectors tried when settle is spread. From the job instruction.",
    "settle": "reach (default), edge, or spread. The release procedure the job instruction names.",
    "placement": "Optional placement. An xy or offset placement becomes the local offset of a reach release. A yaw_rad on a reach release is the release heading. An edge settle keeps its own heading. From the job instruction or a measured point.",
    "at": "Optional map [x, y] tried first by reach and edge. A measured point.",
    "offset": "Optional support-local [dx, dy] offset on the support.",
    "yaw_rad": "Optional world release heading in radians. Mutually exclusive with yaw_deg and face_toward.",
    "yaw_deg": "Optional world release heading in degrees. Mutually exclusive with yaw_rad and face_toward.",
    "face_toward": "Optional selector or {frame: 'map', xy: [x, y]} toward which the object's local feature_axis should point at release.",
    "feature_axis": "Optional local axis of the directional protrusion ('+x', '+y', '-x', '-y') used with face_toward. Omit for '+y'.",
    "feature_axis_deg": "Optional local feature angle in degrees used with face_toward (mutually exclusive with feature_axis).",
    "heading": "keep (default), support_edge, or along_edge. From the job instruction.",
    "constraints": "Optional motion limits. A clearance is sent onward only when this object sets one.",
    "edge_keep": "Optional centre-to-edge minimum in metres. Omit to leave it unset. From the job instruction.",
    "keep_out": "Optional [x, y, radius] circles the chosen spots must miss. Measured sites.",
    "avoid": "Optional [x, y] points to stay away from.",
    "keep_away": "Optional metres to keep from avoid points. Omit for 0.1.",
    "held_roll": "Optional measured roll of the held load, in radians. Pass the measured value.",
    "roll": "Optional release roll in radians.",
    "flip": "Optional boolean: invert the held object before release (mutually exclusive with roll).",
    "held_standing": "Optional boolean: release with a quarter-turn roll when the load is upright.",
    "quarter": "Optional boolean: turn the long axis a quarter turn from the near edge.",
    "allow_floor": "Optional boolean. A spread release may use the floor beside the robot only when this is true.",
    "berth": "Optional list of map [x, y] points a spread release stays away from. From the job instruction.",
    "fallback": "Optional ordered fallback list of {kind, selector, pose}. From the job instruction. Tried after the requested support fails.",
    "plan_only": "Optional boolean. An edge release returns the spot and does not move.",
    "prefer": "Optional [x, y] the edge spots are ordered toward.",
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

async def transport_place_spread(ego, supports, *, avoid=(), keep=0.10, berth=(), roll=None, heading=None,
                                 allow_floor=False):
    """Edge, interior, then an optional floor release. A boxed-in robot stands off and tries again."""
    bodies = [tuple(point[:2]) for point in berth]
    want = heading if heading not in (None, "keep", "support_edge") else ("edge" if heading == "support_edge" else None)
    if heading == "along_edge":
        want = "edge"
    for index in range(3):
        try:
            return await transport_spread_once(
                ego, supports, avoid=avoid, keep=keep, bodies=bodies, roll=roll, want=want,
                allow_floor=False, bail=2 if index < 2 else None,
            )
        except TransportBoxed as exc:
            ego.log(f"spread: {str(exc)[:120]}")
            await transport_spread_escape(ego, index, supports)
        except SkillError as exc:
            ego.log(f"spread: {str(exc)[:120]}")
            break
    try:
        return await transport_spread_once(
            ego, supports, avoid=avoid, keep=keep, bodies=(), roll=roll, want=want,
            allow_floor=allow_floor, bail=None,
        )
    except SkillError as exc:
        ego.log(f"spread: {str(exc)[:120]}")
        await transport_spread_escape(ego, 2, supports)
        return await transport_spread_once(
            ego, supports, avoid=avoid, keep=keep, bodies=(), roll=roll, want=want,
            allow_floor=allow_floor, bail=None,
        )

async def transport_spread_escape(ego, index, supports):
    """Look again, then stand off 0.8 m from a support and look once more."""
    for _ in range(3):
        await ego.sleep(0.5)
        await ego.observe()
    try:
        await ego.explore()
    except SkillError as exc:
        ego.log(f"spread: explore refused: {str(exc)[:100]}")
    summary = await ego.summary()
    me = summary.get("self") or {}
    ordered = [row for row in supports if row.get("position")]
    ordered.sort(key=lambda row: transport_distance(row["position"][:2], (me.get("x", 0.0), me.get("y", 0.0))))
    for support in ordered[:2]:
        try:
            await ego.inspect(support["id"])
        except Exception as exc:  # noqa: BLE001 - a track that was just dropped
            ego.log(f"spread: inspect {support['id']}: {str(exc)[:80]}")
    summary = await ego.summary()
    me = summary.get("self") or {}
    moved = await transport_spread_leave(ego, me, ordered)
    for support in ordered[:2]:
        if moved:
            break
        xy = support["position"][:2]
        base = math.atan2(float(me.get("y", xy[1])) - xy[1], float(me.get("x", xy[0])) - xy[0])
        for off in ((index + 1) * math.pi / 2, -(index + 1) * math.pi / 2, math.pi, 0.0):
            angle = base + off
            x, y = xy[0] + 0.8 * math.cos(angle), xy[1] + 0.8 * math.sin(angle)
            receipt = await ego.predict("navigate", x=x, y=y, yaw=math.atan2(xy[1] - y, xy[0] - x))
            if not receipt.get("withinRiskLimit"):
                continue
            try:
                job = await transport_finish(ego, receipt, 900.0, 3, 900.0)
            except SkillError:
                continue
            if job.get("state") == "succeeded":
                moved = True
                break
    for _ in range(2):
        await ego.sleep(0.5)
        await ego.observe()
    ego.log(f"spread: boxed in; escape {index}: moved={moved}")
    return moved

async def transport_finish(ego, receipt, wait, polls, job_wait):
    """Run a receipt and poll while it is still running."""
    job = await ego.run(receipt, wait_s=wait)
    for _ in range(polls):
        if job.get("state") != "running":
            break
        job = await ego.job(job["id"], job_wait)
    return job

def transport_distance(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])

async def transport_spread_leave(ego, me, supports):
    """Drive out when the robot stands inside a support footprint."""
    point = (float(me.get("x", 0.0)), float(me.get("y", 0.0)))
    for support in supports[:2]:
        if not support.get("position") or not transport_spread_inside(support, point, 0.15):
            continue
        cx, cy = support["position"][:2]
        angle = math.atan2(point[1] - cy, point[0] - cx)
        half = math.hypot(*[value / 2 for value in (support.get("sizeM") or [1.0, 1.0])[:2]])
        for extra in (0.45, 0.7):
            x = cx + (half + extra) * math.cos(angle)
            y = cy + (half + extra) * math.sin(angle)
            receipt = await ego.predict("navigate", x=x, y=y, yaw=math.atan2(cy - y, cx - x))
            ego.log(f"spread: inside {support['id']} footprint; out to {[round(x, 2), round(y, 2)]}")
            if not receipt.get("withinRiskLimit"):
                continue
            try:
                job = await transport_finish(ego, receipt, 900.0, 3, 900.0)
            except SkillError:
                continue
            if job.get("state") == "succeeded":
                return True
    return False

def transport_spread_inside(support, point, margin):
    yaw = math.radians(support.get("yawDeg") or 0.0)
    hx, hy = [value / 2 + margin for value in (support.get("sizeM") or [1.0, 1.0])[:2]]
    dx, dy = point[0] - support["position"][0], point[1] - support["position"][1]
    lx = math.cos(yaw) * dx + math.sin(yaw) * dy
    ly = -math.sin(yaw) * dx + math.cos(yaw) * dy
    return abs(lx) <= hx and abs(ly) <= hy

async def transport_spread_once(ego, supports, *, avoid, keep, bodies, roll, want, allow_floor, bail):
    summary = await ego.summary()
    held = transport_held(summary)
    if not held:
        return make_result("unknown", "The hand is empty, so there is nothing to put down.", held_after=held)
    me = (summary["self"]["x"], summary["self"]["y"])
    obj = next((row for row in summary["objects"] if row["id"] == held), None)
    held_yaw = math.radians((obj or {}).get("yawDeg") or 0.0)
    boxed = 0
    support_ids = {row["id"] for row in supports}
    others = []
    for row in summary["objects"]:
        if row["id"] == held or row["id"] in support_ids or not row.get("position"):
            continue
        size = row.get("sizeM") or row.get("extentM")
        pos = row.get("position")
        broad = size and len(size) >= 3 and min(size[0], size[1]) >= 0.5 and 0.5 <= size[2] <= 1.0 \
            and float(pos[2]) - size[2] / 2 <= 0.1
        if not broad:
            others.append(row["position"][:2])
    for support in supports:
        if not support.get("position"):
            continue
        spots, edge = transport_spread_edge_spots(support, me, list(avoid) + others, keep, bodies)
        yaw = None
        if want == "edge":
            first, second = transport_wrap(edge), transport_wrap(edge + math.pi)
            yaw = first if abs(transport_wrap(first - held_yaw)) <= abs(transport_wrap(second - held_yaw)) else second
        elif isinstance(want, (int, float)):
            yaw = float(want)
        tries = [{"offset": list(off)} for off, _ in spots[:4]] + [{}]
        for extra in tries:
            for heading in ([yaw, None] if yaw is not None else [None]):
                kw = {"on": support["id"], "alignHoles": False, **extra}
                if heading is not None:
                    kw["yaw"] = round(heading, 3)
                if roll is not None:
                    kw["roll"] = float(roll)
                receipt = await ego.predict("place", **kw)
                if not receipt.get("withinRiskLimit"):
                    ego.log(f"spread {held} {kw}: {transport_pick_brief(receipt)}")
                    boxed += 1 if transport_spread_boxed(receipt) else 0
                    if bail and boxed >= bail:
                        raise TransportBoxed(f"spread: {boxed} places for {held} refused with no approach")
                    continue
                spot = (receipt.get("plan") or {}).get("spot")
                if not extra and spot and (any(transport_distance(spot, point) < keep for point in avoid)
                                           or any(transport_distance(spot, body) < keep + 0.10 for body in bodies)):
                    continue
                try:
                    job = await transport_finish(ego, receipt, 900.0, 3, 900.0)
                except SkillError as exc:
                    ego.log(f"spread refused: {str(exc)[:120]}")
                    continue
                now = await ego.summary()
                if not transport_held(now):
                    ego.log(f"spread {held}: {job.get('state')} on {support['id']} {kw}")
                    return {
                        **make_result("complete", "The held track was put down.", held_after=None),
                        "placed": held, "on": support["id"], "params": kw,
                    }
    for support in supports:
        if not support.get("position"):
            continue
        yaw_s = math.radians(support.get("yawDeg") or 0.0)
        hx, hy = [value / 2 - 0.08 for value in (support.get("sizeM") or [1.0, 1.0])[:2]]
        c, sn = math.cos(yaw_s), math.sin(yaw_s)
        cx, cy = support["position"][:2]
        grid = []
        for i in range(-4, 5):
            for j in range(-3, 4):
                px, py = i * hx / 4, j * hy / 3
                world = (cx + c * px - sn * py, cy + sn * px + c * py)
                clear = min((transport_distance(world, point) for point in list(avoid) + others), default=1.0)
                if clear >= keep / 2 and all(transport_distance(world, body) >= keep / 2 + 0.10 for body in bodies):
                    grid.append((-clear, [round(px, 3), round(py, 3)]))
        for _, off in sorted(grid)[:6]:
            kw = {"on": support["id"], "alignHoles": False, "offset": off}
            receipt = await ego.predict("place", **kw)
            if not receipt.get("withinRiskLimit"):
                continue
            try:
                await transport_finish(ego, receipt, 900.0, 3, 900.0)
            except SkillError as exc:
                ego.log(f"spread refused: {str(exc)[:120]}")
                continue
            now = await ego.summary()
            if not transport_held(now):
                return {
                    **make_result("complete", "The held track was put down.", held_after=None),
                    "placed": held, "on": support["id"], "params": kw,
                }
    if not allow_floor:
        raise SkillError("spread: no support spot was accepted")
    summary = await ego.summary()
    me = (summary["self"]["x"], summary["self"]["y"])
    heading = math.radians(summary["self"].get("yawDeg") or 0.0)
    held = transport_held(summary)
    for radius in (0.55, 0.75):
        for angle in (math.pi, math.pi / 2, -math.pi / 2, 0.0):
            point = [round(me[0] + radius * math.cos(heading + angle), 3),
                     round(me[1] + radius * math.sin(heading + angle), 3)]
            receipt = await ego.predict("place", at=point)
            if not receipt.get("withinRiskLimit"):
                continue
            try:
                await transport_finish(ego, receipt, 900.0, 3, 900.0)
            except SkillError:
                continue
            now = await ego.summary()
            if not transport_held(now):
                return {
                    **make_result("complete", "The held track was put down.", held_after=None),
                    "placed": held, "on": "floor", "params": {"at": point},
                }
    raise SkillError("spread: every place was refused")

def transport_pick_brief(receipt):
    return (f"feasible={receipt.get('feasible')} risk={receipt.get('risk')} within={receipt.get('withinRiskLimit')} "
            f"issues={[str(item)[:160] for item in (receipt.get('issues') or [])[:3]]}")

class TransportBoxed(SkillError):
    """Every approach was refused for want of a path."""

def transport_spread_boxed(receipt):
    text = " ".join(str(item) for item in (receipt.get("issues") or []))
    keys = ("no collision-free path to the pre-dock pose", "out of range", "out of reach", "dock pose collides")
    return "no feasible approach" in text and any(key in text for key in keys)

def transport_wrap(angle):
    return math.atan2(math.sin(angle), math.cos(angle))

def transport_held(summary):
    """The held track id, None when the hand is empty, or unknown when the pose is missing."""
    self = summary.get("self")
    if not isinstance(self, dict) or "holding" not in self:
        return "unknown"
    return self.get("holding")

def transport_spread_edge_spots(support, me, keep_pts, keep, bodies=()):
    """Clear points on the strip along the edge nearest the robot, and that edge heading."""
    inset = 0.14
    yaw = math.radians(support.get("yawDeg") or 0.0)
    hx, hy = [value / 2 for value in (support.get("sizeM") or [1.0, 1.0])[:2]]
    cx, cy = support["position"][:2]
    c, s = math.cos(yaw), math.sin(yaw)
    dx, dy = me[0] - cx, me[1] - cy
    lx, ly = c * dx + s * dy, -s * dx + c * dy
    if abs(ly) / max(hy, 1e-3) >= abs(lx) / max(hx, 1e-3):
        edge = yaw
        local = [(-hx + 0.15 + 0.05 * i, math.copysign(hy - inset, ly))
                 for i in range(int((2 * hx - 0.3) / 0.05) + 1)]
    else:
        edge = yaw + math.pi / 2
        local = [(math.copysign(hx - inset, lx), -hy + 0.15 + 0.05 * i)
                 for i in range(int((2 * hy - 0.3) / 0.05) + 1)]
    out = []
    for px, py in local:
        world = (cx + c * px - s * py, cy + s * px + c * py)
        if all(transport_distance(world, point) >= keep for point in keep_pts) and all(
            transport_distance(world, body) >= keep + 0.10 for body in bodies
        ):
            out.append(((round(px, 3), round(py, 3)), world))
    out.sort(key=lambda item: transport_distance(item[1], me))
    return out, edge

async def transport_place_edge(ego, summary, support, *, at=None, keep_out=(), prefer=None, held_roll=0.0,
                               held_standing=False, quarter=False, plan_only=False, edge_keep=0.08,
                               keep_upright=False, clearance=None, time_budget_s=None, started_t=None):
    """Edge-strip release, then the reach release, then a clearance view from the side."""
    held = transport_held(summary)
    if not held and not plan_only:
        return make_result("unknown", "The hand is empty, so there is nothing to put down.", held_after=held)
    me = [summary["self"]["x"], summary["self"]["y"]]
    ref = me
    obj = next((row for row in summary["objects"] if row["id"] == held), None)
    keep = [((float(circle[0]), float(circle[1])), float(circle[2])) for circle in keep_out if len(circle) >= 3]
    spots, edge = transport_edge_spots(support, ref, keep, prefer)
    if plan_only:
        spot = [round(value, 3) for value in spots[0]] if spots else None
        return {**make_result("complete", "The edge spot was planned.", held_after=held or "unknown"),
                "spot": spot, "edgeYaw": round(edge, 3)}
    hsize = (obj or {}).get("sizeM") or [0.16, 0.04, 0.04]
    insets = []
    for value in (0.10, 0.18, min(hsize[0], hsize[1]) / 2 + 0.06, max(hsize[0], hsize[1]) / 2 + 0.05):
        value = round(max(0.10, min(value, 0.22)), 3)
        if value not in insets:
            insets.append(value)
    candidates = []
    for inset in insets:
        if at:
            candidates.append(transport_inward(support, ref, at[:2], inset))
        more, _ = transport_edge_spots(support, ref, keep, prefer, inset)
        candidates += more[:2]
    seen, ordered = set(), []
    for world in candidates:
        key = (round(world[0], 2), round(world[1], 2))
        if key not in seen:
            seen.add(key)
            ordered.append(world)
    held_yaw = math.radians(obj.get("yawDeg") or 0.0) if obj else 0.0
    hs = (obj or {}).get("sizeM") or [1.0, 0.0, 0.0]
    across = 0.0 if hs[0] >= hs[1] else math.pi / 2
    shaft = held_yaw + across
    target = edge + (math.pi / 2 if quarter else 0.0)
    first, second = transport_wrap(target), transport_wrap(target + math.pi)
    shaft_to = first if abs(transport_wrap(first - shaft)) <= abs(transport_wrap(second - shaft)) else second
    yaw = transport_wrap(shaft_to - across)
    if keep_upright:
        flat = {}
    elif abs(float(held_roll)) > 0.3:
        flat = {"roll": 0.06 if held_roll >= 0 else -0.06}
    elif held_standing:
        flat = {"roll": round(math.pi / 2, 3)}
    else:
        flat = {}
    ego.log(f"edge release {held}: {len(ordered)} clear edge spots; yaw {yaw:.2f}")
    placed = None
    for spot in ordered[:3]:
        result = await transport_place_reach(
            ego, await ego.summary(), support,
            at=[round(spot[0], 3), round(spot[1], 3)], yaw=round(yaw, 3),
            edge_keep=edge_keep, roll=flat.get("roll"), keep_out=keep_out,
            clearance=clearance, time_budget_s=time_budget_s, started_t=started_t,
        )
        if result.get("placed"):
            placed = tuple(result["spot"][:2]) if result.get("spot") else spot
            break
    if placed is None:
        near_at = [round(ordered[0][0], 3), round(ordered[0][1], 3)] if ordered else None
        await transport_place_reach(
            ego, await ego.summary(), support, at=near_at, yaw=round(yaw, 3),
            clearance=clearance, time_budget_s=time_budget_s, started_t=started_t,
            edge_keep=edge_keep, roll=flat.get("roll"), avoid=[circle[0] for circle in keep],
            keep_away=0.15, keep_out=keep_out,
        )
        placed = tuple(near_at) if near_at else None
    side = shaft_to + math.pi / 2
    rx, ry = (placed or me)
    if math.cos(side) * (ref[0] - rx) + math.sin(side) * (ref[1] - ry) < 0:
        side += math.pi
    fresh = await ego.summary()
    target_row = next((row for row in fresh["objects"] if row["id"] == held), None)
    if target_row is None:
        target_row = {"id": held, "position": [rx, ry, 0.0]}
        target_row["sizeM"] = [0.1, 0.1, 0.1]
    await transport_view_clearance(ego, fresh, target_row, 0.75, side=side, looks=2)
    await transport_safe(ego, ego.inspect, held)
    await ego.observe()
    now = await ego.summary()
    return {
        **make_result("complete", "The held track was released along the near edge.",
                      held_after=transport_held(now)),
        "parked": held, "spot": [round(float(value), 3) for value in placed] if placed else None,
        "yaw": round(yaw, 3),
    }

def transport_inward(support, ref, point, inset):
    """Move a point in from the edge nearest ref so it sits at least inset inside."""
    yaw = math.radians(support.get("yawDeg") or 0.0)
    hx = (support.get("sizeM") or [1.0, 1.0])[0] / 2
    hy = (support.get("sizeM") or [1.0, 1.0])[1] / 2
    cx, cy = support["position"][:2]
    c, s = math.cos(yaw), math.sin(yaw)
    dx, dy = ref[0] - cx, ref[1] - cy
    lx, ly = c * dx + s * dy, -s * dx + c * dy
    px = c * (point[0] - cx) + s * (point[1] - cy)
    py = -s * (point[0] - cx) + c * (point[1] - cy)
    if abs(ly) / max(hy, 1e-3) >= abs(lx) / max(hx, 1e-3):
        py = max(-(hy - inset), min(hy - inset, py))
    else:
        px = max(-(hx - inset), min(hx - inset, px))
    return (cx + c * px - s * py, cy + s * px + c * py)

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

def transport_fail_store():
    """Per-track refusal counts for the reach-strip release. One process, one store."""
    try:
        store = transport_fail_store.values
    except AttributeError:
        transport_fail_store.values = store = {}
    return store

def transport_local_offset(support, point, places=3):
    """Support-local offset of a map point, rounded like the deployed release."""
    yaw = math.radians(support.get("yawDeg") or 0.0)
    dx = point[0] - support["position"][0]
    dy = point[1] - support["position"][1]
    return [round(math.cos(yaw) * dx + math.sin(yaw) * dy, places),
            round(-math.sin(yaw) * dx + math.cos(yaw) * dy, places)]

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

async def transport_safe(ego, method, *args):
    """Call an advisory ego method. Infrastructure failures still propagate."""
    try:
        return await method(*args)
    except SkillError:
        raise
    except Exception as exc:  # noqa: BLE001 - a vanished track is reported, not fatal
        if "InfraError" in repr(type(exc)):
            raise
        return {"error": str(exc)[:200]}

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

async def transport_sleep(ego, seconds, advisory=True):
    """Let world time pass. An advisory wait that times out is not a skill failure."""
    if not advisory:
        await ego.sleep(seconds)
        return
    try:
        await ego.sleep(seconds)
    except Exception as exc:  # noqa: BLE001 - advisory wait
        ego.log(f"sleep {seconds} s cut short: {str(exc)[:100]}")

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

def transport_edge_spots(support, ref, keep, prefer, inset=None):
    """Clear spots on the strip along the edge nearest ref, and that edge direction."""
    inset = 0.10 if inset is None else inset
    yaw = math.radians(support.get("yawDeg") or 0.0)
    hx = (support.get("sizeM") or [1.0, 1.0])[0] / 2
    hy = (support.get("sizeM") or [1.0, 1.0])[1] / 2
    cx, cy = support["position"][:2]
    c, s = math.cos(yaw), math.sin(yaw)
    dx, dy = ref[0] - cx, ref[1] - cy
    lx, ly = c * dx + s * dy, -s * dx + c * dy
    out = []
    if abs(ly) / max(hy, 1e-3) >= abs(lx) / max(hx, 1e-3):
        edge = yaw
        fixed = math.copysign(hy - inset, ly)
        count = int((2 * hx - 0.3) / 0.04)
        local = [(-hx + 0.15 + 0.04 * i, fixed) for i in range(count + 1)]
    else:
        edge = yaw + math.pi / 2
        fixed = math.copysign(hx - inset, lx)
        count = int((2 * hy - 0.3) / 0.04)
        local = [(fixed, -hy + 0.15 + 0.04 * i) for i in range(count + 1)]
    for px, py in local:
        world = (cx + c * px - s * py, cy + s * px + c * py)
        if all(transport_distance(world, circle[0]) >= circle[1] for circle in keep):
            out.append(world)
    out.sort(key=lambda world: transport_distance(world, prefer) if prefer else transport_distance(world, ref))
    return out, edge

def transport_selector(value, path):
    return validate_selector(transport_load_object(value, path), path)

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

def transport_selector_list(value, path):
    if isinstance(value, str):
        value = transport_load_object(value, path)
    if not isinstance(value, list) or not value:
        raise SkillError(f"{path}: expected a non-empty list")
    return [transport_selector(item, f"{path}[{index}]") for index, item in enumerate(value)]

def transport_place_fields():
    return (
        "support", "supports", "settle", "placement", "at", "offset", "yaw_rad", "yaw_deg",
        "face_toward", "feature_axis", "feature_axis_deg", "heading",
        "constraints", "edge_keep", "keep_out", "avoid", "keep_away", "held_roll", "roll", "flip",
        "held_standing", "quarter", "allow_floor", "berth", "fallback", "plan_only", "prefer",
    )

def transport_point_list(value, path):
    if not isinstance(value, list):
        raise SkillError(f"{path}: expected a list of [x, y]")
    if len(value) == 2 and all(_finite_number(item) for item in value):
        return [_parameter_xy(value, path)]
    return [_parameter_xy(item, f"{path}[{index}]") for index, item in enumerate(value)]

def transport_circles(value, path):
    if not isinstance(value, list):
        raise SkillError(f"{path}: expected a list of [x, y, radius]")
    circles = []
    for index, item in enumerate(value):
        if not isinstance(item, list) or len(item) != 3:
            raise SkillError(f"{path}[{index}]: expected [x, y, radius]")
        circles.append([_parameter_number(part, f"{path}[{index}][{pos}]") for pos, part in enumerate(item)])
    return circles

def transport_optional_number(data, key, path):
    if key not in data or data[key] is None:
        return None
    return _parameter_number(data[key], f"{path}.{key}")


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



async def transport_observe(ego, advisory=True):
    """Take a fresh look. An advisory look that times out is skipped."""
    if not advisory:
        await ego.observe()
        return
    try:
        await ego.observe()
    except Exception as exc:  # noqa: BLE001 - the state is refreshed by keyframes anyway
        ego.log(f"observe skipped: {str(exc)[:100]}")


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

async def run(ego, params):
    return await transport_place_run(ego, params)
