"""Caller-supplied part mating and re-orientation."""
import json
import math
import re

from steward_roboscript.skills.api import SkillError

NAME = "orient_for_access"
LAYER = "skill"
DESCRIPTION = (
    "One call turns or shifts the selected workpiece so the requested face can be reached. "
    "No prior locate call is needed. "
    "One workpiece: {\"workpiece\": {\"category\": \"housing\"}, \"support\": {\"category\": \"bench\"}, "
    "\"target\": {\"posture\": \"turn\"}}. "
    "An edge placement: {\"workpiece\": {\"category\": \"housing\"}, \"support\": {\"category\": \"bench\"}, "
    "\"target\": {\"posture\": \"edge\", \"inset_m\": 0.03}}."
)
PARAMS = {
    "workpiece": "Required in practice as a selector. The category comes from the job instruction or a perception field.",
    "support": "Optional selector for the surface under the workpiece.",
    "target": "Required object. posture is turn or edge. Optional site_prefix and inset_m come from the job or a declared manual.",
    "placement": "Optional pose. The caller gives the placement.",
    "protected": "Optional list of ids that stay with the workpiece.",
    "attempts": "Optional positive integer. When omitted, the historical count is used.",
    "manual": "Optional declared manual envelope or reference. The payload carries the survey label, the site prefix, and the marker appearance.",
    "documents": "Optional list of declared document envelopes used to resolve a manual reference.",
    "constraints": "Optional motion limits.",
    "ordered": "Optional boolean. When true, several workpiece matches do not return candidates.",
}

_LABELS = {}

BOXED_IN = ('no collision-free path to the pre-dock pose', 'out of range', 'out of reach')
LOOK_N = 2
LEVEL_DEG = 3.0
STAY_DEG = 3.0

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

async def _finish(ego, receipt, wait=2400.0):
    job = await ego.run(receipt, wait_s=wait)
    n = 0
    while job.get("state") == "running" and n < 4:
        job = await ego.job(job["id"], wait)
        n += 1
    return job

def _brief(r):
    return (f"feasible={r.get('feasible')} risk={r.get('risk')} within={r.get('withinRiskLimit')} "
            f"issues={[str(i)[:220] for i in (r.get('issues') or [])[:3]]}")

def _words(name):
    return set(str(name or "").lower().replace("_", " ").replace("-", " ").split())

def _wrap(a):
    return math.atan2(math.sin(a), math.cos(a))

def _xy(o):
    return o["position"][:2]

def _d(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])

def _labels(key):  # orientation
    if key not in _LABELS or _LABELS[key] is None:
        return ""
    return _LABELS[key]

def _bind_labels(updates):  # orientation
    if not isinstance(updates, dict):
        return
    for key, value in updates.items():
        if value is not None:
            _LABELS[key] = value

def _label_score(obj, cat):  # orientation
    if isinstance(cat, (list, tuple)):
        best = 0.0
        for item in cat:
            score = _label_score(obj, item)
            if score > best:
                best = score
        return best
    label = obj.get("category") if isinstance(obj, dict) else None
    if label == cat or (label and _words(label) and _words(cat) and (
            _words(label) <= _words(cat) or _words(cat) <= _words(label))):
        return 1.0
    cats = obj.get("categories") or {} if isinstance(obj, dict) else {}
    scores = [float(cats.get(cat, 0.0))]
    for key, value in cats.items():
        if _words(key) and (_words(key) <= _words(cat) or _words(cat) <= _words(key)):
            scores.append(float(value))
    return max(scores)

class _NoMatch(Exception):
    """A selector matched nothing after one survey."""


def _ambiguous_message(rows):
    parts = []
    for row in rows:
        if isinstance(row, dict) and "x" in row:
            parts.append(f"{row.get('id')} x={row.get('x')}")
        elif isinstance(row, dict):
            parts.append(str(row.get("id")))
        else:
            parts.append(str(row))
    return "Candidates differ by map x: " + ", ".join(parts) + "."


def _ambiguous_label(summary, label, params):  # orientation
    if not isinstance(params, dict) or params.get("ordered"):
        return None
    workpiece = params.get("workpiece")
    if isinstance(workpiece, dict) and workpiece.get("id"):
        return None
    if not isinstance(summary, dict) or label is None or label == "":
        return None
    rows = []
    for obj in summary.get("objects") or []:
        if isinstance(obj, dict) and _label_score(obj, label) >= 0.5:
            position = obj.get("position") or []
            row = {"id": obj.get("id"), "category": obj.get("category")}
            if len(position) >= 1:
                row["x"] = position[0]
            rows.append(row)
    if len(rows) <= 1:
        return None
    return {"ambiguous": rows}


def _release_params(summary, *, avoid=None, keep=None, farFrom=None, yaw=None, roll=None):
    """Arguments for place_held that keep the spread release."""
    summary = summary if isinstance(summary, dict) else {}
    params = {"settle": "spread", "allow_floor": True}
    objects = [item for item in (summary.get("objects") or []) if isinstance(item, dict)]
    me = summary.get("self") or {}
    origin = (float(me.get("x") or 0.0), float(me.get("y") or 0.0))
    held_id = me.get("holding")
    label = _labels("support")
    tables = [item for item in objects if item.get("position") and label and _label_score(item, label) >= 0.5]
    tables.sort(key=lambda item: _d(item["position"][:2], origin))
    if farFrom and len(tables) > 1:
        point = list(farFrom)[:2]
        work = min(tables, key=lambda item: _d(item["position"][:2], point))
        tables = [item for item in tables if item.get("id") != work.get("id")] + [work]
    if tables:
        params["supports"] = [{"id": item["id"]} for item in tables]
    elif label:
        params["support"] = {"category": label, "order_by": "nearest"}
    else:
        params["support"] = {"order_by": "nearest"}
    if avoid:
        params["avoid"] = [list(point)[:2] for point in avoid]
    if keep is not None:
        params["keep_away"] = float(keep)
    held = next((item for item in objects if item.get("id") == held_id), None)
    tool = _labels("tool")
    if yaw is None and roll is None and held is not None and tool and _label_score(held, tool) >= 0.5:
        yaw = "edge"
        roll = 0.06
    if roll is not None:
        params["roll"] = float(roll)
    if yaw == "edge":
        params["heading"] = "along_edge"
    marks = _labels("berth")
    if isinstance(marks, str):
        marks = [marks] if marks else []
    if not isinstance(marks, (list, tuple)):
        marks = []
    points = []
    for item in objects:
        if not item.get("position") or item.get("id") == held_id:
            continue
        if marks and _label_score(item, list(marks)) >= 0.5:
            points.append([float(item["position"][0]), float(item["position"][1])])
    if points:
        params["berth"] = points
    return params


async def _release_held(ego, avoid=None, keep=None, farFrom=None, yaw=None, roll=None):
    summary = await ego.summary()
    params = _release_params(summary, avoid=avoid, keep=keep, farFrom=farFrom, yaw=yaw, roll=roll)
    held = (summary.get("self") or {}).get("holding") if isinstance(summary, dict) else None
    result = await ego.call("place_held", **params)
    if held and isinstance(result, dict) and result.get("status") in ("unknown", "ambiguous", "blocked", "partial"):
        raise SkillError(str(result.get("message") or "the held track was not put down"))
    return result

def _halt(result):  # orientation
    if not isinstance(result, dict) or "ambiguous" not in result:
        return False
    for key in ("placed", "state", "driven", "level", "complete"):
        if key in result:
            return False
    return True

async def _put_back(ego, body_id):  # orientation
    s = await ego.summary()
    held = (s.get('self') or {}).get('holding')
    if not held:
        return None
    me = (s['self']['x'], s['self']['y'])
    tables = sorted((o for o in s['objects'] if _label_score(o, _labels('support')) >= 0.5 and o.get('position')), key=lambda t: math.hypot(t['position'][0] - me[0], t['position'][1] - me[1]))
    for t in tables:
        for off in (None, [0.0, 0.0], [0.15, 0.0], [-0.15, 0.0], [0.0, 0.12], [0.0, -0.12], [0.25, 0.1], [-0.25, 0.1], [0.3, -0.1], [-0.3, -0.1]):
            kw = {'on': t['id'], 'alignHoles': False, **({'offset': off} if off else {})}
            if held == body_id:
                kw['assemblyBody'] = body_id
            r = await ego.predict('place', **kw)
            if off is None or r.get('withinRiskLimit'):
                ego.log(f'put back {held} {kw}: {_brief(r)}')
            if r.get('withinRiskLimit'):
                job = await _finish(ego, r)
                if job.get('state') == 'succeeded':
                    return t['id']
    return False

async def _clear_room(ego, body_id, limit=4):  # orientation
    s = await ego.summary()
    body = next((o for o in s['objects'] if o['id'] == body_id), None)
    if body is None or not body.get('position'):
        return []
    bxy = body['position'][:2]
    near = sorted((o for o in s['objects'] if o.get('position') and (_label_score(o, _labels('fastener')) >= 0.5 or _label_score(o, _labels('tool')) >= 0.5) and (0.15 <= math.hypot(o['position'][0] - bxy[0], o['position'][1] - bxy[1]) <= 0.4)), key=lambda o: math.hypot(o['position'][0] - bxy[0], o['position'][1] - bxy[1]))
    moved = []
    for o in near[:limit]:
        r = await ego.predict('pick', target=o['id'])
        if not r.get('withinRiskLimit') or float(r.get('risk') or 0.0) > 0.1:
            continue
        job = await _finish(ego, r)
        if job.get('state') != 'succeeded':
            continue
        try:
            await _release_held(ego, farFrom=list(bxy), keep=0.12, **{'yaw': 'edge', 'roll': 0.06} if _label_score(o, _labels('tool')) >= 0.5 else {})
            moved.append(o['id'])
        except SkillError as exc:
            ego.log(f'clear room: {str(exc)[:160]}')
    ego.log(f'cleared from beside {body_id}: {moved}')
    return moved

def _loose_ids(*texts):  # orientation
    out = []
    for t in texts:
        for grp in re.findall('looseOnBody=\\[([^\\]]*)\\]', str(t or '')):
            out += [i for i in re.findall('e:\\d+', grp) if i not in out]
    return out

def _up_ids(kit):  # orientation
    return sorted((str(h['id']) for h in kit.get('holes', []) if h.get('facing') == 'up'))

def _again(loose, cleared, body_id):  # orientation
    back = [i for i in loose if i in cleared]
    if back:
        raise SkillError(f'turn_over: {back} listed loose on {body_id} again after being set down (Ego/World mismatch); not retrying the flip')

async def _redrive(ego, body_id, body_cat, sid, done):  # orientation
    if sid in done:
        return False
    done.add(sid)
    try:
        h = await ego.screw_holes(sid)
        roll = h.get('tipRollDeg') if h.get('tipSource') == 'observed' else None
        holes = (await ego.screw_holes(body_id)).get('holes') or []
    except Exception:
        return False
    s = await ego.summary()
    o = next((x for x in s['objects'] if x['id'] == sid and x.get('position')), None)
    if o is None or roll is None or abs(float(roll)) > 15:
        return False
    near = sorted(((math.hypot(o['position'][0] - x['worldP'][0], o['position'][1] - x['worldP'][1]), str(x['id'])) for x in holes if x.get('worldP') and x.get('facing') == 'up'))
    if not near or near[0][0] > 0.02:
        return False
    try:
        d = await _drive_fastener(ego, body=body_cat, hole=near[0][1], fastener_id=sid, bodyId=body_id)
    except SkillError as exc:
        ego.log(f're-drive {sid}: {str(exc)[:160]}')
        return False
    # generality: allow G2 - copied drive record field holding one receipt
    row = (d.get('screws') or [{}])[0]
    ego.log(f"re-drove loose-listed {sid} at {near[0][1]}: welded={row.get('welded')}")
    return row.get('welded') is True

async def _stand_off(ego, xy, ang, dist=0.55):  # orientation
    x, y = (xy[0] + dist * math.cos(ang), xy[1] + dist * math.sin(ang))
    r = await ego.predict('navigate', x=x, y=y, yaw=math.atan2(xy[1] - y, xy[0] - x))
    if not r.get('withinRiskLimit'):
        return False
    try:
        job = await _finish(ego, r, 600.0)
    except SkillError:
        return False
    if job.get('state') != 'succeeded':
        return False
    await ego.observe()
    return True

def _boxed_in_turn(text):  # orientation
    text = str(text)
    return 'no feasible approach' in text and any((k in text for k in BOXED_IN))

async def _look_around_turn(ego, xy, dist=0.9):  # orientation
    s = await ego.summary()
    me = s.get('self') or {}
    base = math.atan2(float(me.get('y', xy[1])) - xy[1], float(me.get('x', xy[0])) - xy[0])
    n = 0
    for off in (0.0, math.pi / 2, math.pi, -math.pi / 2):
        if await _stand_off(ego, xy, base + off, dist):
            n += 1
    for _ in range(2):
        await ego.sleep(0.5)
        await ego.observe()
    return n

async def _clear_on_body(ego, body_id, ids=(), keep=(), body_cat=None, done=None):  # orientation
    ids = list(dict.fromkeys(ids))
    if not ids:
        return []
    await ego.observe()
    s = await ego.summary()
    body = next((o for o in s['objects'] if o['id'] == body_id), None)
    if body is None or not body.get('position'):
        return []
    bxy = body['position'][:2]
    cands = []
    for o in s['objects']:
        if o['id'] == body_id or not o.get('position') or o['id'] not in ids:
            continue
        cands.append((0 if _label_score(o, _labels('fastener')) >= 0.5 else 1, o))
    moved = []
    for _, o in sorted(cands, key=lambda c: (c[0], -c[1]['position'][2])):
        if body_cat and done is not None and (_label_score(o, _labels('fastener')) >= 0.5) and await _redrive(ego, body_id, body_cat, o['id'], done):
            continue
        r = await ego.predict('pick', target=o['id'], clearOff=True)
        if not r.get('withinRiskLimit'):
            r = await ego.predict('pick', target=o['id'])
        if not r.get('withinRiskLimit') and 'no feasible approach' in ' '.join((str(i) for i in r.get('issues') or [])):
            for a in range(8):
                if await _stand_off(ego, o['position'][:2], a * math.pi / 4):
                    r = await ego.predict('pick', target=o['id'], clearOff=True)
                    if not r.get('withinRiskLimit'):
                        r = await ego.predict('pick', target=o['id'])
                    if r.get('withinRiskLimit'):
                        ego.log(f"clear {o['id']}: reachable after moving round (side {a})")
                        break
        if not r.get('withinRiskLimit'):
            ego.log(f"clear {o['id']} off {body_id}: {_brief(r)}")
            continue
        job = await _finish(ego, r)
        if 'CARRIED_BODY_FIX' in str(job.get('message')) + str(job.get('failure')):
            ego.log(f"clear {o['id']}: fastened to {body_id} ({str(job.get('message'))[:120]}); not clearing it")
            continue
        s = await ego.summary()
        held = (s.get('self') or {}).get('holding')
        if held == body_id:
            await _put_back(ego, body_id)
            continue
        if held and held != o['id']:
            ego.log(f"clear {o['id']}: holding {held} instead; putting it back")
            await _put_back(ego, held)
            await ego.observe()
            continue
        if job.get('state') == 'succeeded' and held:
            try:
                await _release_held(ego, farFrom=list(bxy), keep=0.12)
                moved.append(o['id'])
            except SkillError as exc:
                ego.log(f"clear {o['id']}: no place to put it down ({str(exc)[:120]}); setting it back on {body_id}")
                r = await ego.predict('place', on=body_id, alignHoles=False)
                if r.get('withinRiskLimit'):
                    await _finish(ego, r)
    ego.log(f"cleared off {body_id} before the flip: {moved} (candidates {[c[1]['id'] for c in cands]})")
    if moved:
        for _ in range(2):
            await ego.sleep(0.5)
            await ego.observe()
        s = await ego.summary()
        body = next((o for o in s['objects'] if o['id'] == body_id and o.get('position')), body)
        bz = float(body['position'][2]) if len(body.get('position') or []) > 2 else 0.0
        still = [o['id'] for o in s['objects'] if o['id'] in moved and o.get('position') and (math.hypot(o['position'][0] - bxy[0], o['position'][1] - bxy[1]) <= 0.13) and (float(o['position'][2]) > bz - 0.005)]
        if still:
            ego.log(f'set-down parts still read on {body_id}: {still}')
            raise SkillError(f'turn_over: {still} still on {body_id} after being set down; not flipping into a sure refusal')
    return moved

async def _turn_over(ego, params):  # orientation
    body_cat = str(params.get('body') or _labels('workpiece'))
    attempts = int(params.get('attempts') or 3)
    keep = [str(i) for i in params.get('fastened') or []]
    kind = _labels('survey')
    last = None
    s = await ego.summary()
    _hit = _ambiguous_label(s, body_cat, params)
    if _hit is not None:
        return _hit
    if (s.get('self') or {}).get('holding'):
        try:
            await _release_held(ego, keep=0.15)
        except SkillError as exc:
            ego.log(f'flip: could not empty the hand ({str(exc)[:160]}); trying the flip anyway')
    kit = await _survey_kit(ego, kind=kind, view=True)
    await _clear_on_body(ego, kit['body'], keep=keep)
    redone = set()
    cleared = set()
    tries = []
    looks = 0
    for attempt in range(attempts + LOOK_N):
        if attempt - looks >= attempts:
            break
        kit = await _survey_kit(ego, kind=kind, view=True, lastBody=kit['body'], near=(kit.get('bodyPosition') or [])[:2] or None)
        before = _up_ids(kit)
        r = await ego.predict('flip_assembly', body=kit['body'], turnOver=True)
        ego.log(f"flip_assembly {kit['body']}: {_brief(r)}")
        if not r.get('withinRiskLimit') and looks < LOOK_N and _boxed_in_turn(' '.join((str(i) for i in r.get('issues') or []))):
            looks += 1
            n = await _look_around_turn(ego, (kit.get('bodyPosition') or [0.0, 0.0])[:2])
            tries.append(f'boxed in (refused): look-around {looks}, {n} views')
            ego.log(tries[-1])
            continue
        if not r.get('withinRiskLimit'):
            last = _brief(r)
            tries.append(f'refused: {last[:160]}')
            loose = _loose_ids(*(r.get('issues') or []))
            _again(loose, cleared, kit['body'])
            if loose:
                cleared.update(await _clear_on_body(ego, kit['body'], loose, keep, body_cat, redone))
            continue
        try:
            job = await _finish(ego, r)
        except SkillError as exc:
            last = str(exc)[:300]
            tries.append(f'error: {last[:160]}')
            back = await _put_back(ego, kit['body'])
            if back is False:
                raise SkillError(f'turn_over: turn-over failed ({last}) and the assembly is still held')
            loose = _loose_ids(last)
            _again(loose, cleared, kit['body'])
            if loose:
                cleared.update(await _clear_on_body(ego, kit['body'], loose, keep, body_cat, redone))
            continue
        pc = job.get('postcondition') or {}
        text = f"{job.get('message')} {pc.get('failure')}"
        tries.append(f"{job.get('state')}: {str(job.get('message'))[:160]}")
        if job.get('state') != 'succeeded':
            back = await _put_back(ego, kit['body'])
            ego.log(f'after the failed turn-over: put back -> {back}')
            if back is False:
                raise SkillError(f"turn_over: turn-over failed ({str(job.get('message'))[:200]}) and the assembly is still held")
            if 'free spot' in text:
                await _clear_room(ego, kit['body'])
        loose = _loose_ids(text)
        _again(loose, cleared, kit['body'])
        if loose:
            cleared.update(await _clear_on_body(ego, kit['body'], loose, keep, body_cat, redone))
        if job.get('state') != 'succeeded' and looks < LOOK_N and _boxed_in_turn(text):
            looks += 1
            n = await _look_around_turn(ego, (kit.get('bodyPosition') or [0.0, 0.0])[:2])
            tries.append(f'boxed in (pick): look-around {looks}, {n} views')
            ego.log(tries[-1])
            last = {'state': job.get('state'), 'message': str(job.get('message'))[:200], 'tries': tries}
            continue
        turn = pc.get('observedTurnDeg', job.get('observedTurnDeg'))
        ego.log(f"flip job {job.get('state')}: {str(job.get('message'))[:200]} failure={str(pc.get('failure'))[:200]} observedTurnDeg={turn}")
        after = await _survey_kit(ego, kind=kind, view=True, lastBody=kit['body'], near=(kit.get('bodyPosition') or [])[:2] or None)
        now = _up_ids(after)
        out = {'body': after['body'], 'state': job.get('state'), 'before': before, 'upHoles': now, 'upGroups': after.get('upGroups'), 'holesFaceUp': after.get('holesFaceUp'), 'observedTurnDeg': turn, 'message': str(job.get('message'))[:200], 'failure': str(pc.get('failure'))[:300] if pc.get('failure') else None, 'tries': tries}
        ok = job.get('state') == 'succeeded'
        turned = ok and (turn is not None and float(turn) >= 150 or (turn is None and bool(now) and (now != before)))
        if turned:
            return out
        ego.log(f'flip not confirmed (up holes {before} -> {now}, observedTurnDeg {turn}); clearing and retrying')
        await _clear_on_body(ego, after['body'], keep=keep)
        last = out
    raise SkillError(f'turn_over: {body_cat} not turned over: {last} tries={tries}')

def _colour_matches(colour, swatch):
    """True when one reported colour passes every test on one declared swatch."""
    if not isinstance(colour, (list, tuple)) or len(colour) < 3 or not isinstance(swatch, dict):
        return False
    channels = []
    for value in list(colour)[:3]:
        try:
            channels.append(float(value))
        except (TypeError, ValueError):
            return False
    tests = swatch.get("tests") or []
    if not isinstance(tests, list) or not tests:
        return False
    peak = max(channels)
    floor = swatch.get("floor")
    if floor is not None:
        try:
            peak = max(peak, float(floor))
        except (TypeError, ValueError):
            return False
    for test in tests:
        if not isinstance(test, dict):
            return False
        index = test.get("index")
        if isinstance(index, bool) or not isinstance(index, int) or index < 0 or index >= len(channels):
            return False
        left = channels[index]
        against = test.get("against")
        if against == "peak":
            right = peak
        elif against == "channel":
            other = test.get("other")
            if isinstance(other, bool) or not isinstance(other, int) or other < 0 or other >= len(channels):
                return False
            right = channels[other]
        elif against == "min":
            first = test.get("a")
            second = test.get("b")
            if isinstance(first, bool) or not isinstance(first, int) or first < 0 or first >= len(channels):
                return False
            if isinstance(second, bool) or not isinstance(second, int) or second < 0 or second >= len(channels):
                return False
            right = min(channels[first], channels[second])
        else:
            return False
        try:
            scale = float(test.get("scale"))
        except (TypeError, ValueError):
            return False
        threshold = scale * right
        op = test.get("op")
        if op == "gt":
            passed = left > threshold
        elif op == "lt":
            passed = left < threshold
        elif op == "ge":
            passed = left >= threshold
        elif op == "le":
            passed = left <= threshold
        else:
            return False
        if not passed:
            return False
    return True


def _swatch_named(swatches, name):
    """The declared swatch with this name, or None when the document has none."""
    if not name or not isinstance(swatches, list):
        return None
    for swatch in swatches:
        if isinstance(swatch, dict) and swatch.get("name") == name:
            return swatch
    return None


def _edge_level_measured(result):
    """True when an edge posture is level and the hole-to-body gap is inside the stay band."""
    if not isinstance(result, dict) or result.get("level") is not True:
        return False
    gap = result.get("holesToBodyM")
    if isinstance(gap, bool) or not isinstance(gap, (int, float)):
        return False
    return gap <= 0.03


def _marker_keep(x):  # orientation
    offset = _LABELS.get("marker_offset_m")
    band = _LABELS.get("marker_band_m")
    if offset is None or band is None or offset == "" or band == "":
        return True
    try:
        return abs(float(x) - float(offset)) > float(band)
    except (TypeError, ValueError):
        return True


def _marker_need():  # orientation
    minimum = _LABELS.get("marker_min_cells")
    if minimum in (None, ""):
        return 1
    try:
        need = int(minimum)
    except (TypeError, ValueError):
        return 1
    return need if need > 0 else 1


async def _tail_heading(ego, body):  # orientation
    try:
        res = await ego.inspect(body['id'], 48)
    except Exception as exc:
        ego.log(f'tail: inspect failed {str(exc)[:80]}')
        return None
    rows, px = (res.get('rows') or [], int(res.get('px') or 0))
    sx = float((res.get('sizeM') or [0.18])[0])
    swatch = _swatch_named(_LABELS.get("swatches"), _labels("marker"))
    xs = []
    for row in rows:
        for j, c in enumerate(row):
            if c is None or swatch is None or not _colour_matches(c, swatch):
                continue
            x = (j + 0.5) / max(px, 1) * sx - sx / 2
            if _marker_keep(x):
                xs.append(x)
    yaw = math.radians(float(res.get('yawDeg') or 0.0))
    if len(xs) < _marker_need():
        ego.log(f'tail: {len(xs)} fin cells; unknown')
        return None
    tail = yaw if sum(xs) / len(xs) > 0 else yaw + math.pi
    ego.log(f'tail: {len(xs)} fin cells, mean x {sum(xs) / len(xs):.3f} -> tail heading {math.degrees(tail):.0f} deg')
    return _wrap(tail)

def _edge_prefix():  # orientation
    return _labels('access_group') or _labels('prefix_b') or _labels('site_prefix') or ''

async def _holes_vs_body(ego, body_id):  # orientation
    for _ in range(2):
        await ego.sleep(0.5)
        await ego.observe()
    s = await ego.summary()
    body = next((o for o in s['objects'] if o['id'] == body_id), None)
    try:
        h = await ego.screw_holes(body_id)
    except Exception:
        return None
    prefix = _edge_prefix()
    if not prefix:
        return None
    pts = [x['worldP'] for x in h.get('holes') or [] if str(x.get('id', '')).startswith(prefix) and x.get('worldP')]
    if body is None or not pts:
        return None
    c = [sum((p[0] for p in pts)) / len(pts), sum((p[1] for p in pts)) / len(pts)]
    gap = round(_d(c, _xy(body)), 4)
    ego.log(f'gear-hole centre {[round(v, 4) for v in c]} vs workpiece at {[round(v, 4) for v in _xy(body)]}: {gap} m')
    return gap

async def _tilt(ego, body_id):  # orientation
    for _ in range(2):
        await ego.sleep(0.5)
        await ego.observe()
    try:
        h = await ego.screw_holes(body_id)
    except Exception:
        return None
    prefix = _edge_prefix()
    if not prefix:
        return None
    marked = [x for x in h.get('holes') or [] if str(x.get('id', '')).startswith(prefix)]
    ups = [abs(float(x['upDot'])) for x in marked if x.get('upDot') is not None]
    face = [x.get('facing') for x in marked]
    ego.log(f"gear holes facing {face} upDot {ups} tiltSource={h.get('tiltSource')} tiltDeg={h.get('tiltDeg')}")
    if not ups:
        return None
    if any((f != 'up' for f in face)):
        ego.log('gear holes not reported facing up (the Ego frame may not follow the turn); tilt unknown')
        return None
    return round(math.degrees(math.acos(min(1.0, min(ups)))), 2)

def _edges(support, me, inset):  # orientation
    yaw = math.radians(support.get('yawDeg') or 0.0)
    hx, hy = [v / 2 for v in (support.get('sizeM') or [1.0, 1.0])[:2]]
    cx, cy = _xy(support)
    c, s = (math.cos(yaw), math.sin(yaw))
    dx, dy = (me[0] - cx, me[1] - cy)
    lx, ly = (c * dx + s * dy, -s * dx + c * dy)
    edges = []
    for sign in (1.0, -1.0):
        along = sorted((-hx + 0.15 + 0.06 * i for i in range(int((2 * hx - 0.3) / 0.06) + 1)), key=lambda v: abs(v - lx))
        edges.append((abs(ly - sign * hy), [([round(a, 4), round(sign * (hy - inset), 4)], yaw + sign * math.pi / 2) for a in along]))
        along = sorted((-hy + 0.15 + 0.06 * i for i in range(int((2 * hy - 0.3) / 0.06) + 1)), key=lambda v: abs(v - ly))
        edges.append((abs(lx - sign * hx), [([round(sign * (hx - inset), 4), round(a, 4)], yaw + (0.0 if sign > 0 else math.pi)) for a in along]))
    out = []
    for _, spots in sorted(edges, key=lambda e: e[0]):
        out += [(off, _wrap(h)) for off, h in spots[:5]]
    return out

async def _replace_at_edge(ego, body_id, support, tail_out_yaw, inset):  # orientation
    s = await ego.summary()
    me = (s['self']['x'], s['self']['y'])
    body = next((o for o in s['objects'] if o['id'] == body_id), None)
    home = None
    if body is not None:
        ty = math.radians(support.get('yawDeg') or 0.0)
        dx, dy = (body['position'][0] - support['position'][0], body['position'][1] - support['position'][1])
        home = [round(math.cos(ty) * dx + math.sin(ty) * dy, 4), round(-math.sin(ty) * dx + math.cos(ty) * dy, 4)]
    r = None
    if body is not None:
        yaw_b = math.radians(body.get('yawDeg') or 0.0)
        tail = (math.cos(yaw_b + tail_out_yaw), math.sin(yaw_b + tail_out_yaw))
        bxy = _xy(body)
        for k in range(3):
            if k:
                a = math.atan2(-tail[1], -tail[0]) + (0.0, 0.4, -0.4)[k - 1] * (1 if k == 1 else 1)
                x, y = (bxy[0] + 0.7 * math.cos(a), bxy[1] + 0.7 * math.sin(a))
                nav = await ego.predict('navigate', x=x, y=y, yaw=math.atan2(bxy[1] - y, bxy[0] - x))
                if nav.get('withinRiskLimit'):
                    try:
                        await _finish(ego, nav, 600.0)
                    except SkillError:
                        pass
                    await ego.observe()
            cand = await ego.predict('pick', target=body_id, assemblyGrip=True)
            if not cand.get('withinRiskLimit'):
                cand = await ego.predict('pick', target=body_id)
            grip = (cand.get('plan') or {}).get('gripSpot')
            side = None if not grip else (grip[0] - bxy[0]) * tail[0] + (grip[1] - bxy[1]) * tail[1]
            ego.log(f'pick workpiece group (try {k}): grip {grip} along-tail {(None if side is None else round(side, 3))} {_brief(cand)}')
            if cand.get('withinRiskLimit') and (side is None or side <= 0.01):
                r = cand
                break
            if r is None and cand.get('withinRiskLimit'):
                r = cand if k == 2 else None
    if r is None:
        r = await ego.predict('pick', target=body_id, assemblyGrip=True)
    if not r.get('withinRiskLimit'):
        return None
    s = await ego.summary()
    me = (s['self']['x'], s['self']['y'])
    job = await _finish(ego, r)
    if job.get('state') != 'succeeded':
        return None
    tried = 0
    for off, out in _edges(support, me, inset + 0.013):
        yaw = _wrap(out - tail_out_yaw)
        kw = {'on': support['id'], 'alignHoles': False, 'assemblyBody': body_id, 'offset': off, 'yaw': round(yaw, 4), 'edgeKeep': inset}
        r = await ego.predict('place', **kw)
        tried += 1
        if not r.get('withinRiskLimit') or 'free spot' in ' '.join((str(i) for i in r.get('issues') or [])):
            if tried <= 3 or tried % 5 == 0:
                ego.log(f'edge place {kw}: {_brief(r)}')
            continue
        ego.log(f"edge place {kw}: spot={(r.get('plan') or {}).get('spot')} {_brief(r)}")
        job = await _finish(ego, r)
        ego.log(f"edge place job {job.get('state')}: {str(job.get('message'))[:160]}")
        return job
    for kw in ({'on': support['id'], 'alignHoles': False, 'assemblyBody': body_id, **({'offset': home} if home else {})}, {'on': support['id'], 'alignHoles': False, 'assemblyBody': body_id}):
        r = await ego.predict('place', **kw)
        ego.log(f'fallback place {kw}: {_brief(r)}')
        if r.get('withinRiskLimit'):
            await _finish(ego, r)
            return None
    await _release_held(ego)
    return None

async def _clear_driver(ego, body):  # orientation
    s = await ego.summary()
    bxy = _xy(body)
    near = [o for o in s['objects'] if _label_score(o, _labels('tool')) >= 0.5 and o.get('position') and (_d(_xy(o), bxy) <= 0.35) and (o['id'] != (s.get('self') or {}).get('holding'))]
    if not near and (not (s.get('self') or {}).get('holding')):
        return None
    try:
        if near:
            await _take_tool(ego, near=list(_xy(near[0])))
        await _release_held(ego, farFrom=list(bxy), yaw='edge', roll=0.06, keep=0.15)
        return True
    except SkillError as exc:
        ego.log(f'could not clear the tool: {str(exc)[:200]}')
        return False

async def _present_edge(ego, params):  # orientation
    inset = float(params.get('inset') or 0.03)
    kit = await _survey_kit(ego, kind=_labels('survey'), view=True)
    s = await ego.summary()
    _hit = _ambiguous_label(s, _labels('workpiece'), params)
    if _hit is not None:
        return _hit
    body = next((o for o in s['objects'] if o['id'] == kit['body']), None)
    # generality: allow G2 - copied census field holding the support id
    support = next((o for o in s['objects'] if o['id'] == kit.get('table')), None)
    if body is None or support is None:
        raise SkillError('present_edge: no workpiece or support in the Ego state')
    tail = await _tail_heading(ego, body)
    yaw0 = math.radians(body.get('yawDeg') or 0.0)
    tail_rel = 0.0 if tail is None else 0.0 if math.cos(tail - yaw0) >= 0 else math.pi
    cleared = await _clear_driver(ego, body)
    ego.log(f'tool cleared off the work support: {cleared}')
    r = await _turn_over(ego, {'body': _labels('workpiece'), 'fastened': list(params.get('fastened') or [])})
    if _halt(r):
        return r
    ego.log(f'flip: {r}')
    kit = await _survey_kit(ego, kind=_labels('survey'), view=True)
    s = await ego.summary()
    body = next((o for o in s['objects'] if o['id'] == kit['body']), None) or body
    yaw1 = math.radians(body.get('yawDeg') or 0.0)
    if tail is not None:
        tail_rel = 0.0 if math.cos(tail - yaw1) >= 0 else math.pi
    tilt = await _tilt(ego, body['id'])
    ego.log(f'belly-up after flip: tilt {tilt} deg')
    best = (tilt, yaw1)
    if tilt is not None and tilt <= STAY_DEG:
        gap = await _holes_vs_body(ego, body['id'])
        out = {'body': body['id'], 'gearHoleTiltDeg': tilt, 'level': tilt <= LEVEL_DEG, 'moved': False, 'yawDeg': round(math.degrees(yaw1), 1), 'holesToBodyM': gap}
        ego.log(f'present_edge: tilt small enough, left where the turn-over put it: {out}')
        if gap is not None and gap > 0.03:
            raise SkillError(f'present_edge: the gear holes read {gap:.3f} m from the observed workpiece after the move (stale hole record); not safe to mount the gear: {out}')
        return out
    for k in range(2):
        rel = tail_rel if k == 0 else _wrap(tail_rel + math.pi)
        job = await _replace_at_edge(ego, body['id'], support, rel, inset)
        await _survey_kit(ego, kind=_labels('survey'), view=True)
        s = await ego.summary()
        body = next((o for o in s['objects'] if _label_score(o, _labels('workpiece')) >= 0.5 and o['id'] == body['id']), body)
        tilt = await _tilt(ego, body['id'])
        ego.log(f"at the edge (try {k}): tilt {tilt} deg, job {(None if job is None else job.get('state'))}")
        if tilt is not None and (best[0] is None or tilt < best[0]):
            best = (tilt, math.radians(body.get('yawDeg') or 0.0))
        if tilt is None or tilt <= LEVEL_DEG or job is None:
            break
    gap = await _holes_vs_body(ego, body['id'])
    out = {'body': body['id'], 'gearHoleTiltDeg': tilt, 'level': tilt is not None and tilt <= LEVEL_DEG, 'yawDeg': round(math.degrees(best[1]), 1), 'holesToBodyM': gap}
    if gap is not None and gap > 0.03:
        ego.log(f'present_edge: {out}')
        raise SkillError(f'present_edge: the gear holes read {gap:.3f} m from the observed workpiece after the move (stale hole record); not safe to mount the gear: {out}')
    ego.log(f'present_edge: {out}')
    return out

def _category_text(selector, default=""):
    if not isinstance(selector, dict):
        return default
    category = selector.get("category") or []
    if isinstance(category, str) and category:
        return category
    if isinstance(category, list) and category:
        return category[0]
    return default



_CALLER = {}


def _remember_caller(params):  # orientation
    _CALLER.clear()
    if not isinstance(params, dict):
        return
    for key in ("workpiece", "support", "tool", "fastener", "part", "manual", "documents"):
        if params.get(key) is not None:
            _CALLER[key] = params[key]


def _caller_selector(key):  # orientation
    stored = _CALLER.get(key)
    if isinstance(stored, dict):
        return dict(stored)
    text = _labels(key)
    if text:
        return {"category": text}
    return None


def _support_id(objects, body):  # orientation
    label = _labels("support")
    supports = [item for item in objects if isinstance(item, dict) and _label_score(item, label) >= 0.5]
    if not supports:
        return None
    if isinstance(body, dict) and body.get("on"):
        for item in supports:
            if item.get("id") == body.get("on"):
                return item.get("id")
    origin = None
    if isinstance(body, dict) and body.get("position") and len(body["position"]) >= 2:
        origin = body["position"][:2]
    if origin is None:
        return supports[0].get("id")
    nearest = supports[0]
    best = None
    for item in supports:
        point = item.get("position") or []
        if len(point) < 2:
            continue
        gap = _d(origin, point[:2])
        if best is None or gap < best:
            best = gap
            nearest = item
    return nearest.get("id")


def _false_view(view):  # orientation
    return view is False or view == "false" or view == 0


def _site_group(site_id):  # orientation
    """Hole-id prefix, the group a turn matches. Trailing digits are the index."""
    return str(site_id or "").rstrip("0123456789").rstrip("_")


async def _marker_record(ego, body_id):  # orientation
    """Host mating record. A missing tip is read once more; holesFaceUp stays the host flag."""
    if not body_id:
        return None
    try:
        record = await ego.screw_holes(body_id)
    except Exception:
        return None
    if not isinstance(record, dict):
        return None
    if record.get("tipSource") != "observed" and record.get("holes"):
        try:
            await ego.observe()
            again = await ego.screw_holes(body_id)
            if isinstance(again, dict):
                record = again
        except Exception:
            pass
    return record


def _rows_from_record(record):  # orientation
    holes = []
    up_groups = []
    for item in record.get("holes") or []:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        raw = item.get("worldP") or item.get("p") or []
        point = [float(value) for value in list(raw)[:3]]
        facing = item.get("facing")
        group = _site_group(item.get("id"))
        if facing == "up" and group and group not in up_groups:
            up_groups.append(group)
        holes.append({
            "id": item.get("id"),
            "facing": facing,
            "group": group or None,
            "p": list(point),
            "worldP": list(point),
            "point": list(point),
        })
    return holes, up_groups


async def _as_kit(ego, report):  # orientation
    summary = await ego.summary()
    objects = summary.get("objects") or [] if isinstance(summary, dict) else []
    body_id = report.get("workpiece")
    body = next((item for item in objects if isinstance(item, dict) and item.get("id") == body_id), None)
    position = []
    if isinstance(body, dict) and body.get("position"):
        position = list(body["position"])
    height = position[2] if len(position) > 2 else 0.0
    record = await _marker_record(ego, body_id)
    tip = None
    if isinstance(record, dict) and record.get("holes"):
        holes, up_groups = _rows_from_record(record)
        # Host flag: the tip was seen and at least one hole faces up. A side pose has the other holes facing down.
        holes_up = bool(record.get("holesFaceUp"))
        tip = record.get("tipSource")
    else:
        holes = []
        facings = []
        up_groups = []
        for site in report.get("sites") or []:
            if not isinstance(site, dict):
                continue
            raw = site.get("xy") or site.get("point") or []
            point = [float(value) for value in list(raw)[:3]]
            if len(point) == 2:
                point.append(float(height))
            facing = site.get("facing")
            if facing:
                facings.append(facing)
            group = site.get("group") or _site_group(site.get("id"))
            if facing == "up" and group and group not in up_groups:
                up_groups.append(group)
            holes.append({
                "id": site.get("id"),
                "facing": facing,
                "group": group or None,
                "p": list(point),
                "worldP": list(point),
                "point": list(point),
            })
        holes_up = bool(facings) and any(item == "up" for item in facings) and all(item != "side" for item in facings)
    part_ids = report.get("parts") or []
    parts = []
    if part_ids and all(isinstance(item, str) for item in part_ids):
        by_id = {item.get("id"): item for item in objects if isinstance(item, dict)}
        for part_id in part_ids:
            found = by_id.get(part_id)
            if found is not None:
                parts.append(dict(found))
    elif isinstance(part_ids, list):
        parts = [item for item in part_ids if isinstance(item, dict)]
    return {
        "body": body_id,
        "bodyPosition": position,
        "holes": holes,
        "parts": parts,
        "holesFaceUp": holes_up,
        "tipSource": tip,
        "upGroups": up_groups,
        "table": _support_id(objects, body),  # generality: allow G2 - copied census field holding the support id
    }


async def _survey_scene(ego, selector):  # orientation
    query = dict(selector) if isinstance(selector, dict) else {}
    await ego.call("locate_object", selector=query, explore="auto", count="all")


async def _survey_kit(ego, *, kind=None, view=True, lastBody=None, near=None, _retry=True, **_extra):  # orientation
    del kind, _extra
    if lastBody:
        workpiece = {"id": lastBody}
    else:
        workpiece = _caller_selector("workpiece") or {}
    if near and "id" not in workpiece:
        xy = [float(value) for value in list(near)[:2]]
        workpiece = dict(workpiece)
        workpiece["order_by"] = "nearest"
        workpiece["of"] = {"frame": "map", "xy": xy}
    params = {
        "workpiece": workpiece,
        "refresh": "false" if _false_view(view) else "approach",
        "explore": "never",
    }
    part = _caller_selector("part")
    if part:
        params["parts"] = part
    tool = _caller_selector("tool")
    if tool:
        params["tool"] = tool
    manual = _CALLER.get("manual")
    documents = _CALLER.get("documents")
    if isinstance(manual, dict):
        params["document"] = manual
    if isinstance(documents, list) and documents:
        params["documents"] = documents
    report = await ego.call("inspect_interfaces", **params)
    if isinstance(report, dict) and report.get("body"):
        return report
    if isinstance(report, dict) and "sites" in report and "workpiece" in report:
        return await _as_kit(ego, report)
    if isinstance(report, dict) and report.get("status") == "ambiguous":
        raise SkillError(str(report.get("message") or "no workpiece"))
    if _retry:
        await _survey_scene(ego, workpiece)
        return await _survey_kit(ego, view=view, lastBody=lastBody, near=near, _retry=False)
    message = report.get("message") if isinstance(report, dict) else None
    raise _NoMatch(str(message or "no matching workpiece"))


def _as_drive(report, hole, fastener_id):  # orientation
    if not isinstance(report, dict) or "screws" in report:  # generality: allow G2 - copied drive record field holding one receipt
        return report
    status = report.get("status")
    contract = status in ("complete", "partial", "ambiguous", "blocked", "unknown")
    if "commanded" not in report and "measured" not in report and not contract:
        return report
    commanded = report.get("commanded") or []
    measured = report.get("measured") or []
    row = {}
    for item in measured:
        if isinstance(item, dict) and (hole is None or item.get("id") == hole):
            row = item
            break
    issued = (hole in commanded) if hole is not None else bool(commanded)
    engaged = bool(row.get("engaged"))
    receipt = {
        "hole": hole,
        "fastener": fastener_id,
        "driven": bool(issued or row.get("occupied")),
        "welded": engaged,
        "how": "driven" if issued else None,
        "error": None if issued or engaged else report.get("message"),
        "verified": engaged,
    }
    copied = dict(report)
    copied["screws"] = [receipt]  # generality: allow G2 - copied drive record field holding one receipt
    return copied


async def _drive_fastener(ego, *, body=None, hole=None, fastener_id=None, bodyId=None, exclude=None, depth=None, maxPresses=None, **_extra):  # orientation
    del exclude, _extra
    if fastener_id:
        chosen = {"id": str(fastener_id)}
    else:
        chosen = _caller_selector("fastener") or {}
    item = {"fastener": chosen, "site": hole if isinstance(hole, str) else str(hole or "")}
    tool = _caller_selector("tool")
    if tool:
        item["tool"] = tool
    if bodyId:
        workpiece = {"id": bodyId}
    else:
        workpiece = _caller_selector("workpiece") or ({"category": body} if body else {})
    # One aimed press is not a weld. The member drive allows a second press.
    # A caller that names maxPresses uses that count.
    presses = int(maxPresses) if maxPresses is not None else 2
    params = {
        "items": [item],
        "workpiece": workpiece,
        "operation": "drive",
        "drive_style": "aimed",
        "assign": "given",
        "attempts": presses,
        "max_presses": presses,
    }
    if depth is not None:
        params["depth_m"] = float(depth)
    labels = {}
    fastener_label = _labels("fastener")
    tool_label = _labels("tool")
    workpiece_label = _labels("workpiece") or (body if isinstance(body, str) else "")
    if fastener_label:
        labels["fastener"] = fastener_label
    if tool_label:
        labels["tool"] = tool_label
    if workpiece_label:
        labels["workpiece"] = workpiece_label
    if labels:
        # Without the fastener label the joint search matches no track and returns before any motion.
        params["labels"] = labels
    support = _caller_selector("support")
    if support:
        params["support"] = support
    stored_fastener = _caller_selector("fastener")
    if stored_fastener:
        params["fastener"] = stored_fastener
    if tool:
        params["tool"] = tool
    manual = _CALLER.get("manual")
    documents = _CALLER.get("documents")
    if isinstance(manual, dict):
        params["document"] = manual
    if isinstance(documents, list) and documents:
        params["documents"] = documents
    report = await ego.call("fasten_joint", **params)
    return _as_drive(report, hole, fastener_id)


async def _take_tool(ego, *, near=None, **_extra):  # orientation
    del _extra
    params = {"tool": _caller_selector("tool") or {}, "grip": "square"}
    if near is not None:
        params["near"] = [float(value) for value in list(near)[:2]]
    workpiece = _caller_selector("workpiece")
    if workpiece:
        params["workpiece"] = workpiece
    support = _caller_selector("support")
    if support:
        params["support"] = support
    stored_fastener = _caller_selector("fastener")
    if stored_fastener:
        params["parts"] = stored_fastener
    return await ego.call("grasp_tool", **params)

def _bind_scene(params):
    _LABELS.clear()
    payload = {}
    manual = params.get("manual")
    if isinstance(manual, dict) and isinstance(manual.get("payload"), dict):
        payload = manual["payload"]
    updates = {}
    for key, value in payload.items():
        if value is not None:
            updates[key] = value
    for key in ("workpiece", "support", "tool", "fastener"):
        label = _category_text(params.get(key))
        if label:
            updates[key] = label
    target = params.get("target") or {}
    if target.get("site_prefix"):
        updates["site_prefix"] = target["site_prefix"]
    _bind_labels(updates)
    _remember_caller(params)


def _check_target(value, path):
    target = parameter_fields(value, path, required=("posture",), optional=("site_prefix", "inset_m"))
    _parameter_choice(target["posture"], f"{path}.posture", ("turn", "edge"))
    if "site_prefix" in target:
        target["site_prefix"] = _parameter_text(target["site_prefix"], f"{path}.site_prefix")
    if "inset_m" in target:
        target["inset_m"] = _parameter_number(target["inset_m"], f"{path}.inset_m", minimum=0)
    return target


def _check_common(params):
    if not isinstance(params, dict):
        raise SkillError("params: expected an object")
    checked = dict(params)
    for key in ("workpiece", "support", "tool", "fastener"):
        if params.get(key) is not None:
            checked[key] = validate_selector(params[key], key)
    if "target" not in params or params["target"] is None:
        raise SkillError("target: expected an object")
    checked["target"] = _check_target(params["target"], "target")
    if params.get("documents") is not None:
        if not isinstance(params["documents"], list):
            raise SkillError("documents: expected a list")
        checked["documents"] = [validate_document(item, f"documents[{i}]") for i, item in enumerate(params["documents"])]
    if params.get("manual") is not None:
        checked["manual"] = resolve_document(params["manual"], checked.get("documents") or (), kind="manual", path="manual")
    if params.get("constraints") is not None:
        checked["constraints"] = validate_constraints(params["constraints"])
    if params.get("placement") is not None:
        checked["placement"] = validate_pose(params["placement"], "placement")
    if "ordered" in params and type(params["ordered"]) is not bool:
        raise SkillError("ordered: expected a boolean")
    if params.get("protected") is not None:
        checked["protected"] = _parameter_strings(params["protected"], "protected")
    if params.get("attempts") is not None:
        if type(params["attempts"]) is not int or params["attempts"] < 1:
            raise SkillError("attempts: expected an integer of at least 1")
    return checked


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
    params = _check_common(params)
    _bind_scene(params)
    merged = dict(params)
    label = _category_text(params.get("workpiece")) or _labels("workpiece")
    if label:
        merged["body"] = label
    if params.get("protected") is not None:
        merged["fastened"] = list(params["protected"])
    target = params["target"]
    if "inset_m" in target:
        merged["inset"] = target["inset_m"]
    retry = [target]
    try:
        if target["posture"] == "edge":
            result = await _present_edge(ego, merged)
        else:
            result = await _turn_over(ego, merged)
    except _NoMatch:
        return make_result("unknown", "No matching track after one survey.", remaining=retry)
    except SkillError as exc:
        return make_result("partial", str(exc), remaining=retry)
    if _halt(result):
        rows = list(result.get("ambiguous") or [])
        return make_result(
            "ambiguous", _ambiguous_message(rows),
            candidates=rows, remaining=retry,
        )
    posture = target["posture"]
    measured = _edge_level_measured(result) if posture == "edge" else (
        isinstance(result, dict) and result.get("state") == "succeeded"
    )
    facts = _posture_facts(result, posture)
    if not measured:
        return make_result(
            "partial", "The requested posture was not measured.",
            facts=facts, remaining=retry,
        )
    return make_result("complete", "The requested posture is in place.", facts=facts, remaining=[])


def _posture_facts(result, posture):
    """Evidence that the requested access was or was not measured."""
    if not isinstance(result, dict):
        return [make_fact("the requested posture was not measured", "observed", {"method": "orient_for_access"})]
    if posture == "edge":
        gap = result.get("holesToBodyM")
        claim = f"edge level is {result.get('level') is True}"
        if isinstance(gap, (int, float)) and not isinstance(gap, bool):
            claim += f" and the hole gap is {gap} m"
        return [make_fact(claim, "observed", {"method": "orient_for_access"})]
    return [make_fact(f"turn state is {result.get('state')}", "observed", {"method": "orient_for_access"})]
