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
                  "affordance", "role", "color", "min_confidence", "on_evidence", "order_by", "of"),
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
    attrs = ("category", "on", "near", "exclude", "affordance", "role", "color", "min_confidence", "on_evidence")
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
        "clearance", "square", "edge_keep", "look_first",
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
        item["placement"] = validate_pose(raw["placement"], f"{path}.placement")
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
            found = (transport_rematch(summary["objects"], obj["id"], hint, exclude=phantoms)
                     or transport_rematch(summary["objects"], obj["id"], hint, far=obj["id"] not in phantoms,
                                          exclude=phantoms))
            if found is None and obj["id"] in phantoms:
                anchor = support["id"] if source is None else source
                looked = next((row for row in summary["objects"] if row["id"] == anchor), support)
                await transport_view_approach(ego, summary, looked, 1.0)
                summary = await ego.summary()
                found = transport_rematch(summary["objects"], obj["id"], hint, exclude=phantoms)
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
                    found = (transport_rematch(summary["objects"], obj["id"], hint, exclude=phantoms)
                             or transport_rematch(summary["objects"], obj["id"], hint, far=True, exclude=phantoms))
            if found is None:
                return make_result(
                    "unknown", "The track is not in the latest snapshot.",
                    held_after=transport_held(summary), remaining=["locate the track"],
                )
            obj = found
            hint["position"] = obj.get("position")
            held, obj, why = await transport_pick_tracked(ego, obj, hint, attempt, phantoms)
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
        job, support, receipt = await transport_place_given(
            ego, support, on_hint, spot, offset, clearance, square, edge_keep, hint, retain, retain_support,
        )
        if job is None and alternates:
            for alt_id in alternates:
                alt = next((row for row in (await ego.summary())["objects"] if row["id"] == alt_id), None)
                if alt is None:
                    continue
                ego.log(f"transfer: {support['id']} has no room; trying {alt_id}")
                job, alt, receipt = await transport_place_given(
                    ego, alt, transport_describe(alt), None, None, clearance,
                )
                if job is not None:
                    support, on_hint = alt, dict(transport_describe(alt) or {})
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
        ok, landed, support = await transport_verify(
            ego, held, hint, support, on_hint, where, relation, advisory=False,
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
    if transport_held(summary) is not None and source:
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
    """Face a track from the current approach ray. Same search as the deployed close look."""
    distance = 1.0 if distance is None else float(distance)
    size = obj.get("extentM") or obj.get("sizeM") or [0.0, 0.0]
    if size and min(size[:2]) >= 0.4:
        distance = max(distance, 0.55 + min(size[:2]) / 2)
    me = summary["self"]
    tx, ty = obj["position"][:2]
    base = math.atan2(me["y"] - ty, me["x"] - tx)
    headings = (0.0, 0.5, -0.5, 1.0, -1.0, 1.6, -1.6, 2.4, -2.4)
    if absolute and side is not None:
        base = float(side)
        offsets = headings
    else:
        offsets = headings if side is None else (float(side),) + headings
    last = None
    for scale in (1.0, 1.25):
        for off in offsets:
            ang = base + off
            x, y = tx + scale * distance * math.cos(ang), ty + scale * distance * math.sin(ang)
            receipt = await ego.predict("navigate", x=x, y=y, yaw=math.atan2(ty - y, tx - x))
            last = receipt
            if not receipt.get("withinRiskLimit"):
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
    issues = (last or {}).get("issues", [])[:2]
    ego.log(f"view: no reachable viewpoint of {obj['id']}: {issues}")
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
                                hint=None, retain=None, retain_support=None):
    """Predict and run a place. A wrist-turn refusal retries a half turn squared to the support."""
    receipt = None
    yaws = []
    if square:
        base = await transport_held_yaw(ego)
        if base is not None:
            yaws = transport_squared(support, base)[:2]
    looks = 0
    tries = 0
    limit = 6
    half_tried = False
    pinned = False
    nest_looks = ((None, None), (None, 0.8), (0.8, -0.8), (0.75, 1.3), (0.75, -1.3))
    while tries < limit:
        tries += 1
        summary = await ego.summary()
        objects, held = summary["objects"], transport_held(summary)
        support = (transport_rematch(objects, support["id"], on_hint, held=held)
                   or transport_rematch(objects, support["id"], on_hint, held=held, far=True)
                   or transport_rematch(objects, support["id"], on_hint, held=held, loose=True) or support)
        if retain_support and transport_footprint(support) < 0.55:
            await transport_retain(ego, support, retain_support)
        extra = {}
        if spot is not None:
            extra["offset"] = transport_local_offset(support, spot, 4)
        elif offset is not None:
            extra["offset"] = [float(offset[0]), float(offset[1])]
        if clearance is not None:
            extra["clearance"] = float(clearance)
        if edge_keep is not None:
            extra["edgeKeep"] = max(0.03, float(edge_keep))
        if tries == limit:
            extra.pop("offset", None)
        if yaws:
            extra["yaw"] = round(yaws.pop(0), 4)
        receipt = await ego.predict("place", on=support["id"], **extra)
        if receipt.get("withinRiskLimit"):
            try:
                job = await transport_finish(ego, receipt, 600.0, 6, 300.0)
            except SkillError as exc:
                ego.log(f"place: receipt refused ({str(exc)[:100]})")
                continue
            ego.log(f"place on {support['id']} {extra}: {job.get('state')} {str(job.get('message'))[:120]}")
            return job, support, receipt
        ego.log(f"place on {support['id']} {extra}: {transport_short(receipt)}")
        issues = " ".join(str(item) for item in receipt.get("issues") or [])
        if "wrist turn" in issues and not yaws and not half_tried:
            half_tried = True
            base = await transport_held_yaw(ego)
            if base is not None:
                yaws = transport_squared(support, base + math.pi)[:3]
                continue
        if "no free spot" in issues and "offset" not in extra:
            break
        if "open it first" in issues:
            break
        if "does not nest inside" in issues and not pinned and retain:
            pinned = True
            summary = await ego.summary()
            held_row = next((row for row in summary["objects"] if row["id"] == transport_held(summary)), None)
            if await transport_retain(ego, held_row, retain):
                continue
        if yaws:
            continue
        nest = "of clearance with" in issues or "too large to nest" in issues
        if nest:
            limit = 9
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

async def transport_pick_tracked(ego, obj, hint, attempt, exclude=()):
    """Grasp used by a transfer. A fresh first try does not look. The run waits 600 s."""
    stale = (obj.get("uncertaintyM") or 0.0) > 0.02 or (obj.get("lastSeenAgoS") or 0.0) > 30.0
    if attempt > 1 or stale:
        summary = await ego.summary()
        await transport_view_approach(ego, summary, obj, 0.9, None if attempt < 3 else 1.0)
        summary = await ego.summary()
        obj = transport_rematch(summary["objects"], obj["id"], hint, exclude=exclude) or obj
    receipt, obj = await transport_predict_pick(ego, obj, hint, exclude)
    tries = 0
    emptied = False
    while not receipt.get("withinRiskLimit") and tries < 3:
        inner = transport_held_contents(receipt, obj["id"])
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
            receipt, obj = await transport_predict_pick(ego, obj, hint, exclude)
            continue
        tries += 1
        ego.log(f"pick {obj['id']}: {transport_short(receipt)}; looking closer")
        summary = await ego.summary()
        await transport_view_approach(
            ego, summary, obj, 0.9 if tries < 3 else 0.75, [None, 0.8, -0.8][tries - 1],
        )
        summary = await ego.summary()
        obj = transport_rematch(summary["objects"], obj["id"], hint, exclude=exclude) or obj
        receipt, obj = await transport_predict_pick(ego, obj, hint, exclude)
    if not receipt.get("withinRiskLimit"):
        return None, obj, transport_short(receipt)
    try:
        job = await transport_finish(ego, receipt, 600.0, 6, 300.0)
    except SkillError as exc:
        return None, obj, f"receipt refused: {str(exc)[:120]}"
    summary = await ego.summary()
    held = transport_held(summary)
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

async def transport_verify(ego, held_id, hint, support, on_hint, where, relation, advisory=False):
    obj = None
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
        refreshed = dict(hint or {})
        if where is not None:
            refreshed["position"] = [where[0], where[1], 0.0]
        obj = transport_rematch(objects, held_id, refreshed)
        if obj is None and hint:
            obj = transport_rematch(objects, held_id, hint)
        evidence = (obj or {}).get("placementEvidence") or {}
        if transport_rests(obj, support, relation) and (clear or evidence.get("status") == "observed"):
            return True, obj, support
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
            picked = await transport_pick_direct(ego, summary, obj, attempts=1, home=home)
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
    if transport_held(summary) is not None:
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

async def transport_pick_direct(ego, summary, obj, attempts=3, support=None, home=None):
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
    last = None
    for attempt in range(max(1, int(attempts))):
        receipt = await ego.predict("pick", target=obj["id"])
        if not receipt.get("withinRiskLimit"):
            ego.log(f"pick {obj['id']} try {attempt}: {transport_pick_brief(receipt)}")
            last = receipt
            fresh = await ego.summary()
            await transport_view_clearance(ego, fresh, obj, 0.85, looks=2)
            fresh = await ego.summary()
            obj = next((row for row in fresh["objects"] if row["id"] == obj["id"]), None)
            if obj is None:
                return make_result(
                    "unknown", "The selected track was not seen after looking.",
                    remaining=["locate the selected track"], held_after=transport_held(fresh),
                )
            receipt = await ego.predict("pick", target=obj["id"])
            if not receipt.get("withinRiskLimit"):
                ego.log(f"pick {obj['id']} after look: {transport_pick_brief(receipt)}")
                last = receipt
                continue
        try:
            job = await transport_finish(ego, receipt, 1200.0, 3, 1200.0)
        except SkillError as exc:
            ego.log(f"pick {obj['id']}: receipt refused: {str(exc)[:120]}")
            continue
        summary = await ego.summary()
        held = transport_held(summary)
        ego.log(f"pick {obj['id']}: {job.get('state')} {str(job.get('message'))[:140]} holding={held}")
        if held == obj["id"]:
            return make_result(
                "complete", "The selected track is held.",
                held_after=held, facts=[make_fact(
                    "The grasp closed on the selected track.", "observed",
                    {"method": "ego.summary", "id": held, "t": summary.get("t")},
                )],
            )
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
    return make_result(
        "blocked", f"The grasp was not accepted: {transport_pick_brief(last or {})}",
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

async def transport_place_reach(ego, summary, support, *, at=None, yaw=None, edge_keep=None, roll=None,
                                avoid=(), keep_away=0.1, keep_out=(), use_edge_yaw=False, clearance=None,
                                time_budget_s=None, started_t=None, predict_limit=None):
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
    obj = next((row for row in summary["objects"] if row["id"] == held), None)
    if use_edge_yaw and obj is not None:
        yaw = transport_edge_yaw(support, me, math.radians(obj.get("yawDeg") or 0.0))
    fails = transport_fail_store().get(held, 0)
    if fails >= 3 and (at or yaw is not None):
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
        tries += ([(off, yaw)] if yaw is not None else []) + [(off, None)]
    reach = transport_reach_spots(support, me, blocked, at)
    if reach:
        start = (fails * 4) % len(reach)
        picked = (reach[start:] + reach[:start])[:4]
        ego.log(f"reach {held}: {len(reach)} reachable spots on {support['id']}; trying "
                f"{[[round(world[0], 3), round(world[1], 3)] for world in picked]}")
        tries += [(transport_local_offset(support, world), yaw) for world in picked]
        if yaw is not None:
            tries.append((transport_local_offset(support, picked[0]), None))
    free_from = len(tries)
    tries += ([(None, yaw)] if yaw is not None else []) + [(None, None)]
    if len(tries) > 9:
        raise SkillError("reach release built more than 9 place tries")
    predicts = 0
    for index, (off, heading) in enumerate(tries):
        if predict_limit is not None and predicts >= predict_limit:
            break
        if time_budget_s is not None:
            clock = await ego.summary()
            issue = transport_budget_issue(started_t, clock.get("t"), time_budget_s)
            if issue:
                return make_result("unknown", issue, held_after=transport_held(clock))
        extra = transport_place_kwargs(off, heading, edge_keep, roll)
        receipt = await ego.predict("place", on=support["id"], **extra)
        predicts += 1
        if not receipt.get("withinRiskLimit"):
            ego.log(f"set down {held} {extra}: {transport_pick_brief(receipt)}")
            continue
        spot = (receipt.get("plan") or {}).get("spot")
        if spot_excluded(spot):
            ego.log(f"set down {held}: spot {spot} is inside a caller exclusion zone; trying the next option")
            continue
        if index >= free_from:
            ego.log(f"reach {held}: no spot on the reachable strip was accepted; using the host free spot {spot}")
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
    if (avoid or keep_out) and (predict_limit is None or predicts < predict_limit):
        if time_budget_s is not None:
            clock = await ego.summary()
            issue = transport_budget_issue(started_t, clock.get("t"), time_budget_s)
            if issue:
                return make_result("unknown", issue, held_after=transport_held(clock))
        receipt = await ego.predict("place", on=support["id"])
        spot = (receipt.get("plan") or {}).get("spot")
        if receipt.get("withinRiskLimit") and not spot_excluded(spot):
            await transport_finish(ego, receipt, 1200.0, 3, 1200.0)
            now = await ego.summary()
            if not transport_held(now):
                transport_fail_store().pop(held, None)
                return {
                    **make_result("complete", "The held track was put down.", held_after=None),
                    "placed": held, "on": support["id"], "params": {},
                }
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

def transport_place_kwargs(offset, yaw, edge_keep, roll, align=False):
    extra = {}
    if offset is not None:
        extra["offset"] = offset
        if edge_keep is not None:
            extra["edgeKeep"] = edge_keep
    if yaw is not None:
        extra["yaw"] = round(yaw, 3)
    if roll is not None:
        extra["roll"] = float(roll)
    if align:
        extra["alignHoles"] = False
    return extra

def transport_edge_yaw(support, me, held_yaw):
    """Heading of the support edge nearest the robot, the direction closest to held_yaw."""
    yaw = math.radians(support.get("yawDeg") or 0.0)
    sx, sy = (support.get("sizeM") or [1.0, 1.0])[:2]
    dx, dy = me[0] - support["position"][0], me[1] - support["position"][1]
    lx = math.cos(yaw) * dx + math.sin(yaw) * dy
    ly = -math.sin(yaw) * dx + math.cos(yaw) * dy
    edge = yaw if abs(ly) / max(sy / 2, 1e-3) >= abs(lx) / max(sx / 2, 1e-3) else yaw + math.pi / 2
    first, second = transport_wrap(edge), transport_wrap(edge + math.pi)
    if abs(transport_wrap(first - held_yaw)) <= abs(transport_wrap(second - held_yaw)):
        return first
    return second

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
    """Face a track while preferring viewpoints outside remembered large support boxes."""
    distance = 0.9 if distance is None else float(distance)
    looks = 2 if looks is None else int(looks)
    me = summary["self"]
    tx, ty = obj["position"][:2]
    base = math.atan2(me["y"] - ty, me["x"] - tx)
    if side is not None:
        base = float(side)
    boxes = [box for box in transport_remember_boxes(summary["objects"]) if box[0] != obj["id"]]
    for extra in extra_ids:
        if extra == obj["id"] or any(box[0] == extra for box in boxes):
            continue
        row = next((item for item in summary["objects"] if item["id"] == extra), None)
        size = (row or {}).get("sizeM") or (row or {}).get("extentM")
        pos = (row or {}).get("position")
        if row and size and pos and len(size) >= 2:
            boxes.append((row["id"], float(pos[0]), float(pos[1]), math.radians(float(row.get("yawDeg") or 0.0)),
                          size[0] / 2, size[1] / 2))
    headings = (0.0, 0.45, -0.45, 0.9, -0.9, 1.4, -1.4)
    spots = []
    for scale in (1.0, 1.3, 1.6):
        for off in headings:
            ang = base + off
            spots.append((tx + scale * distance * math.cos(ang), ty + scale * distance * math.sin(ang)))
    clear = [spot for spot in spots if transport_clear_of(boxes, *spot, margin)]
    if boxes and len(clear) < len(spots):
        ego.log(f"view: {len(spots) - len(clear)} of {len(spots)} viewpoints of {obj['id']} within "
                f"{margin} m of a support box; trying the clear ones first")
    if not clear and boxes:
        clear = [max(spots, key=lambda spot: min(transport_gap(box, *spot) for box in boxes))]
    for x, y in clear:
        receipt = await ego.predict("navigate", x=x, y=y, yaw=math.atan2(ty - y, tx - x))
        if not receipt.get("withinRiskLimit"):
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
    ego.log(f"view: no reachable viewpoint of {obj['id']}")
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

def transport_remember_boxes(objects):
    """Keep, per track id, the largest box seen (a split track shrinks the box it is left with)."""
    store = transport_box_store()
    for box in transport_support_boxes(objects):
        old = store.get(box[0])
        if old is None or box[4] * box[5] >= old[4] * old[5]:
            store[box[0]] = box
    return list(store.values())

def transport_support_boxes(objects):
    """Large floor-standing boxes: horizontal size at least 0.5 m, height 0.5-1.0 m, bottom near the floor."""
    boxes = []
    for obj in objects:
        size = obj.get("sizeM") or obj.get("extentM")
        pos = obj.get("position")
        if not size or not pos or len(size) < 3:
            continue
        broad = min(size[0], size[1]) >= 0.5 and 0.5 <= size[2] <= 1.0 and float(pos[2]) - size[2] / 2 <= 0.1
        if broad:
            boxes.append((obj["id"], float(pos[0]), float(pos[1]), math.radians(float(obj.get("yawDeg") or 0.0)),
                          size[0] / 2, size[1] / 2))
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
    for look in range(3):
        summary = await ego.summary()
        support = transport_rematch(summary["objects"], support["id"], on_hint) or \
            next((row for row in summary["objects"] if row["id"] == support["id"]), None)
        if support is None:
            return None, None
        held_row = next((row for row in summary["objects"] if row["id"] == transport_held(summary)), None)
        held_half = max(transport_size(held_row)[:2]) / 2 if held_row else 0.08
        want = transport_facing_yaw(support, me)
        best = None
        for index, off in enumerate(transport_front_candidates(support, me, held_half) + [None]):
            extra = {"offset": off} if off is not None else {}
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
            stale = (obj.get("uncertaintyM") or 0.0) > 0.02 or (obj.get("lastSeenAgoS") or 0.0) > 30.0
            if look_first == "always" or attempt > 1 or (look_first == "auto" and stale):
                await transport_view_approach(ego, summary, obj, 0.9)
                summary = await ego.summary()
                obj = transport_rematch(summary["objects"], obj["id"], hint) or obj
            last = obj
            job, obj, receipt = await transport_execute(ego, "pick", "target", obj, hint, None, 0.9)
            last = obj
            summary = await ego.summary()
            held_id = transport_held(summary)
            if held_id is None:
                history.append({"attempt": attempt, "pick": obj["id"]})
                continue
        job, support = await transport_place_free(ego, support, on_hint, offset)
        verify_hint = hint
        if not verify_hint:
            held_row = next((row for row in summary["objects"] if row.get("id") == held_id), None)
            verify_hint = transport_describe(held_row) or {}
        ok, placed, support = await transport_verify(
            ego, held_id, verify_hint, support, on_hint, None, relation, advisory=True,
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
    if transport_held(summary) is not None:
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
    job = None
    receipt = None
    for off in offsets[:3]:
        extra = {"offset": off} if off is not None else {}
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
    pose = item.get("placement")
    if not pose:
        return item
    if pose["mode"] == "offset":
        item["offset"] = list(pose["offset"])
    elif pose["mode"] == "xy":
        item["spot"] = list(pose["xy"])
    elif pose["mode"] == "centre":
        item["offset"] = [0.0, 0.0]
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
                           prelude=False, omit_held=False, also=()):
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
        for sel in search_needed(snapshot):
            _matched, sup = snap_one(snapshot, sel)
            if sup is not None and sup["candidates"]:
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

    async def go(x, y, yaw):
        for dx, dy in ((0.0, 0.0), (0.4, 0.0), (-0.4, 0.0), (0.0, 0.4), (0.0, -0.4)):
            receipt = await ego.predict("navigate", x=x + dx, y=y + dy, yaw=yaw)
            if not receipt.get("withinRiskLimit"):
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
                if not receipt.get("withinRiskLimit"):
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
        for x, y in stops(summary, [(me["x"], me["y"])])[:4]:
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
            if "on" not in sel:
                continue
            _matched, sup = snap_one(summary, sel)
            if sup is None:
                continue
            for cand in sup["candidates"]:
                if cand.get("id") not in viewed and cand.get("position"):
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


async def run(ego, params):
    return await transport_transfer_run(ego, params)
