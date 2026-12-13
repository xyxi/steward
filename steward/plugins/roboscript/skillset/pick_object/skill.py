"""Transport skill. Shared helpers are inlined from skill_src."""
import json
import math

from steward_roboscript.skills.api import SkillError

NAME = "pick_object"
LAYER = "skill"
DESCRIPTION = (
    "Grasp every selected track in one call, putting back a different track the hand already holds. "
    "Use transfer_object when the job also names where the track goes. No prior locate call is needed. "
    "One call for every requested track: {\"object\": [{\"category\": [\"vessel\"], "
    "\"order_by\": \"nearest\"}, {\"category\": [\"bin\"], \"order_by\": \"nearest\"}]}. "
    "One call for a single track: {\"object\": {\"category\": [\"vessel\"], \"order_by\": \"nearest\"}}."
)
PARAMS = {
    "object": "Selector, or a list of selectors in caller order. Pass a category from the job instruction. An id is optional and only for a track already reported. A plain string containing ':' is an id; any other plain string is one category. A returned remaining list can be passed back here.",
    "protected": "Optional selectors that must not be grasped. A match is refused before any grasp. From the job instruction.",
    "attempts": "Optional grasp tries. Omit for 3.",
    "support": "Optional selector of where to put a held track that is not the selection. The held track's reported support, or the job instruction.",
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

async def transport_pick_run(ego, params):
    data = parameter_fields(params if isinstance(params, dict) else {}, "params", optional=transport_pick_fields())
    if "object" not in data:
        raise SkillError("params: missing object")
    raw_items = data["object"]
    if isinstance(raw_items, str):
        loaded = transport_load_object(raw_items, "params.object")
        raw_items = loaded if isinstance(loaded, list) else [loaded]
    elif not isinstance(raw_items, list):
        raw_items = [raw_items]
    if not raw_items:
        raise SkillError("params.object: expected a selector or a non-empty list")
    selectors = [transport_selector(item, f"params.object[{index}]") for index, item in enumerate(raw_items)]
    protected = []
    if "protected" in data and data["protected"] is not None:
        protected = transport_selector_list(data["protected"] if not isinstance(data["protected"], str) else data["protected"],
                                            "params.protected")
    attempts = transport_attempts(data.get("attempts"), "params.attempts", 3)
    support_selector = transport_selector(data["support"], "params.support") if data.get("support") else None
    done = False
    for index, selector in enumerate(selectors):
        summary = await ego.summary()
        summary, obj, missing = await transport_bind_id(ego, summary, selector)
        if missing is not None:
            return transport_finish_list(missing, selectors, index, done, raw=True)
        if any(obj["id"] in {row["id"] for row in resolve_selector(summary, guard)["candidates"]} for guard in protected):
            blocked = make_result(
                "blocked", "The selected track is protected.",
                held_after=transport_held(summary), remaining=["choose an unprotected track"],
            )
            return transport_finish_list(blocked, selectors, index, done, raw=True)
        support = None
        if support_selector is not None:
            summary, support, _ = await transport_bind_id(ego, summary, support_selector)
        elif obj.get("on"):
            support = next((row for row in summary["objects"] if row["id"] == obj["on"]), None)
        home = [float(obj["position"][0]), float(obj["position"][1])] if obj.get("position") else None
        result = await transport_pick_direct(ego, summary, obj, attempts, support, home)
        if result.get("status") != "complete":
            return transport_finish_list(result, selectors, index, done, raw=True)
        done = True
    summary = await ego.summary()
    return make_result(
        "complete", noted("complete", "The selected tracks are held."), held_after=transport_held(summary),
    )

def transport_held(summary):
    """The held track id, None when the hand is empty, or unknown when the pose is missing."""
    self = summary.get("self")
    if not isinstance(self, dict) or "holding" not in self:
        return "unknown"
    return self.get("holding")

def transport_finish_list(result, items, index, done, *, raw=False):
    if raw:
        pending = [dict(item) for item in items[index:]]
    else:
        pending = transport_pending(items, index)
    held = result.get("held_after")
    if done:
        status, message = "partial", result.get("message") or "The list stopped early."
    else:
        status, message = result.get("status") or "blocked", result.get("message") or "The item was not completed."
    return make_result(
        status, noted(status, message, result.get("candidates") or ()),
        candidates=result.get("candidates") or [], remaining=pending, held_after=held,
    )

def transport_dump(value):
    """Serialize one pending item so it can be passed back as a parameter."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

def transport_pending(items, start):
    pending = []
    for item in items[start:]:
        raw = {key: item[key] for key in transport_item_fields() if key in item}
        pending.append(raw)
    return pending

def transport_item_fields():
    return tuple(name for name in transport_transfer_fields() if name != "transfers")

def transport_transfer_fields():
    return (
        "transfers", "object", "destination", "source", "relation", "placement", "fit", "attempts", "constraints",
        "fallback", "retain", "retain_support", "hint", "on_hint", "exclude", "alternates", "spot", "offset",
        "clearance", "square", "edge_keep", "look_first",
    )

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

def transport_local_offset(support, point, places=3):
    """Support-local offset of a map point, rounded like the deployed release."""
    yaw = math.radians(support.get("yawDeg") or 0.0)
    dx = point[0] - support["position"][0]
    dy = point[1] - support["position"][1]
    return [round(math.cos(yaw) * dx + math.sin(yaw) * dy, places),
            round(-math.sin(yaw) * dx + math.cos(yaw) * dy, places)]

async def transport_finish(ego, receipt, wait, polls, job_wait):
    """Run a receipt and poll while it is still running."""
    job = await ego.run(receipt, wait_s=wait)
    for _ in range(polls):
        if job.get("state") != "running":
            break
        job = await ego.job(job["id"], job_wait)
    return job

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

def transport_wrap(angle):
    return math.atan2(math.sin(angle), math.cos(angle))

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

def transport_pick_fields():
    return ("object", "protected", "attempts", "support")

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


async def run(ego, params):
    return await transport_pick_run(ego, params)
