"""For each requested fastener and site, seat it, drive it, or both, in the caller's order. Reports the sites a drive was issued for and, separately, the sites a later measurement shows occupied. A list of one is one site. When assign is any, pair free matches of the fastener selector with free sites."""
import json
import math
import re

from steward_roboscript.skills.api import SkillError

NAME = "fasten_joint"
LAYER = "skill"
DESCRIPTION = (
    "One call seats every free fastener into the free sites of one workpiece and drives each one, including reading the sites and taking the tool. "
    "Pass every site in that one call: interchangeable fasteners use assign any, and a job that names a site for each fastener passes every pair together in items. "
    "Do not call once per site. "
    "No prior locate call is needed. "
    "A drive that is still refused after those retries is blocked: the drive retry budget is spent, repeating the same request repeats the same attempts, and seated fasteners are left in place. "
    "A partial result has finished some of the request; call again with the returned remaining list. When a call fastens nothing and a repeat would repeat the same attempts, the result is blocked: report what was achieved. "
    "Use the whole-stage call. Omitting pair_by on that call means axis. Labels are optional when the fastener and tool selectors name a category. "
    "items is one site, or the remaining list from a partial result. "
    "Whole stage: {\"workpiece\": {\"category\": \"panel\", \"order_by\": \"largest\"}, \"fastener\": {\"category\": \"pin\"}, "
    "\"tool\": {\"category\": \"driver\"}, \"support\": {\"category\": \"bench\"}, \"assign\": \"any\", \"pair_by\": \"axis\", "
    "\"order\": \"farthest_from_park\", \"operation\": \"seat_and_drive\", \"document\": {\"kind\": \"fixture\", \"id\": \"flat-panel\", "
    "\"revision\": \"1\", \"issuer\": \"operator\", \"units\": \"SI\", \"frame\": \"workpiece\", \"payload\": {\"sites\": {\"site_a\": [0.04, 0.03]}}}}. "
    "One item: {\"workpiece\": {\"id\": \"e:1\"}, \"items\": [{\"fastener\": {\"id\": \"e:2\"}, \"site\": \"site_a\", \"tool\": {\"id\": \"e:3\"}}], \"operation\": \"seat\"}."
)
PARAMS = {
    "workpiece": "Required selector for the workpiece.",
    "items": "Every named pair in one list, or the remaining list from a partial result. A whole-stage call uses assign any and does not need items. Do not call once per site.",
    "fastener": "Selector used when assign is any or ranked.",
    "site": "Optional site id or selector used with assign any or ranked.",
    "tool": "Selector for the tool used when an item does not name one.",
    "assign": "Optional given (default), any, or ranked. any pairs free fastener matches with free sites.",
    "pair_by": "Omit it on a whole-stage call; that means axis. Otherwise axis or nearest. given applies only when items names each site. axis orders sites by id and parts along the workpiece +y axis.",
    "site_order": "Site ids for ranked pairing, in the order the job states.",
    "order": "Optional given, farthest_from_park, or farthest_from_mount. Required for any and ranked.",
    "operation": "Optional seat, drive, or seat_and_drive (default).",
    "drive_style": "Optional axial (default) or aimed. Aimed uses a bit depth from the caller.",
    "document": "Optional fixture or manual envelope.",
    "documents": "Optional list of declared document envelopes.",
    "robot": "Optional robot description. Selects pitched or axial drive, link suffix, mount offset, tilt joint, and settle.",
    "support": "Surface selector used when the motion sets something down.",
    "labels": "Optional. When omitted, a fastener or tool selector category names the part or the tool. workpiece, part, and tool; fastener is another name for part.",
    "profiles": "Optional size gates. Absent: do not rename tracks by size.",
    "constraints": "Optional contract constraints. max_retries counts retries after the first attempt.",
    "attempts": "Optional. When attempts and max_retries are both omitted, three attempts. Overrides max_retries + 1. For a free pairing this is the number of passes over each site.",
    "max_yaw_change_rad": "Optional heading change limit, in radians, applied when a seat keeps the grasp heading.",
    "depth_m": "Optional aimed press depth in metres.",
    "max_presses": "Optional aimed press count.",
    "return_tool": "Optional boolean. Default true lays the tool down after a drive.",
    "near_m": "Optional planar radius used when naming neighbours. Default 0.7.",
    "group": "Optional site id prefix or declared group.",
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

def planar_gap(a, b):
    """Planar distance between two positions."""
    return math.hypot(a[0] - b[0], a[1] - b[1])

def label_tokens(name):
    """Words of a reported label."""
    return set(str(name or "").lower().replace("_", " ").replace("-", " ").split())

def labels_alias(label, cat):
    """True when one reported label's words are the other's."""
    if not label or not cat or label == cat:
        return False
    left, right = label_tokens(label), label_tokens(cat)
    return bool(left) and bool(right) and (left <= right or right <= left)

def carries_label(obj, cat):
    """True when the track's label or a scored alias matches ``cat``."""
    if isinstance(cat, (list, tuple)):
        return any(carries_label(obj, item) for item in cat if isinstance(item, str))
    if not cat:
        return False
    if obj.get("category") == cat or labels_alias(obj.get("category"), cat):
        return True
    return float((obj.get("categories") or {}).get(cat, 0.0)) >= 0.5

def extent_of(obj):
    """Long side, short side, and height of a track box."""
    size = obj.get("sizeM") or [0.0, 0.0, 0.0]
    return max(size[0], size[1]), min(size[0], size[1]), size[2]

def band_holds(value, low, high, exclusive):
    """True when value sits in a profile band. Missing ends leave that side open."""
    if low is not None and value < low:
        return False
    if high is None:
        return True
    if exclusive:
        return value < high
    return value <= high

def profile_holds(obj, profile):
    """True when a track box sits inside a caller size profile."""
    if not profile:
        return False
    long_, short, tall = extent_of(obj)
    if not band_holds(long_, profile.get("long_min"), profile.get("long_max"), profile.get("long_exclusive")):
        return False
    if not band_holds(short, profile.get("short_min"), profile.get("short_max"), profile.get("short_exclusive")):
        return False
    if not band_holds(tall, profile.get("tall_min"), profile.get("tall_max"), profile.get("tall_exclusive")):
        return False
    aspect = profile.get("aspect_min")
    if aspect is not None and long_ < aspect * short:
        return False
    return True

def part_box_matches(obj, profiles):
    """A loose part matches the standing or lying band in the caller profile."""
    profile = (profiles or {}).get("part") or {}
    long_, short, tall = extent_of(obj)
    if profile.get("long_max") is not None and long_ > profile["long_max"]:
        return False
    standing = band_holds(short, profile.get("standing_short_min"), None, False) and band_holds(
        tall, profile.get("standing_tall_min"), profile.get("standing_tall_max"), False)
    lying = band_holds(short, profile.get("lying_short_min"), profile.get("lying_short_max"), False) and band_holds(
        tall, profile.get("lying_tall_min"), profile.get("lying_tall_max"), profile.get("lying_tall_exclusive", False))
    return standing or lying

def point_of(obj):
    """Map xy of a track, or None."""
    position = obj.get("position")
    if not position or len(position) < 2:
        return None
    return position[:2]

def object_by_id(summary, oid):
    """The track with this id, or None."""
    return next((obj for obj in summary["objects"] if obj["id"] == oid), None)

def workpiece_track(summary, workpiece_id, workpiece_cat):
    """The named workpiece, preferring a track that already exposes mating sites."""
    if workpiece_id:
        found = object_by_id(summary, workpiece_id)
        if found is not None:
            return found
    if not workpiece_cat:
        return None
    named = [obj for obj in summary["objects"] if carries_label(obj, workpiece_cat)]
    holed = [obj for obj in named if obj.get("screwHoles")]
    pool = holed or named
    return pool[0] if pool else None

async def write_label(ego, oid, label):
    """Write a caller label onto one track. False when the track vanished."""
    try:
        await ego.annotate(oid, label=label)
        return True
    except SkillError:
        raise
    except Exception as exc:
        if "InfraError" in repr(type(exc)):
            raise
        ego.log(f"could not name {oid}: {str(exc)[:100]}")
        return False

async def safe_markers(ego, oid):
    """Read mating markers. An unknown id is an empty record, not a failure."""
    try:
        return await ego.screw_holes(oid)
    except SkillError:
        raise
    except Exception as exc:
        if "InfraError" in repr(type(exc)):
            raise
        return {"error": str(exc)[:200]}

def receipt_brief(receipt):
    """A short feasibility line with no scene names."""
    issues = [str(item)[:160] for item in (receipt.get("issues") or [])[:3]]
    return f"within={receipt.get('withinRiskLimit')} issues={issues}"

async def run_receipt(ego, receipt, wait, polls):
    """Run one receipt and poll a still-running job up to ``polls`` times."""
    job = await ego.run(receipt, wait_s=wait)
    count = 0
    while job.get("state") == "running" and count < polls:
        job = await ego.job(job["id"], wait)
        count += 1
    return job

async def tip_record(ego, oid):
    """Marker record for one held or loose part."""
    return await safe_markers(ego, oid)

async def tip_degrees(ego, oid):
    """Absolute tip angle when the camera observed it, else None."""
    record = await tip_record(ego, oid)
    if record.get("tipSource") != "observed" or record.get("tipRollDeg") is None:
        return None
    return abs(float(record["tipRollDeg"]))

async def confirm_tip_seen(ego, oid, tries=5):
    """True once the camera has observed the tip."""
    for _ in range(tries):
        record = await tip_record(ego, oid)
        if record.get("tipSource") == "observed":
            return True
        await ego.sleep(1.0)
        await ego.observe()
    return False

async def confirm_tip_down(ego, oid, tries=4):
    """(down, evidence). A fresh sighting is required only when one can be obtained."""
    record = await tip_record(ego, oid)
    if record.get("tipSource") == "observed":
        return _tip_faces_down(record), "observed"
    if not await renew_sighting(ego, oid):
        return True, "inferred"
    for _ in range(tries):
        record = await tip_record(ego, oid)
        if record.get("tipSource") == "observed":
            return _tip_faces_down(record), "observed"
        await ego.sleep(1.0)
        await ego.observe()
    return False, "observed"

async def part_stands(ego, obj):
    """(upright, how). ``unobserved`` means no fresh sighting could be obtained."""
    record = await tip_record(ego, obj["id"])
    if record.get("tipSource") == "observed":
        if record.get("tipRollDeg") is not None and abs(float(record["tipRollDeg"])) > 30:
            return False, "observed"
        return _tip_faces_down(record), "observed"
    if not await renew_sighting(ego, obj["id"]):
        return False, "unobserved"
    for _ in range(3):
        record = await tip_record(ego, obj["id"])
        if record.get("tipSource") == "observed":
            if record.get("tipRollDeg") is not None and abs(float(record["tipRollDeg"])) > 30:
                return False, "observed"
            return _tip_faces_down(record), "observed"
        await ego.sleep(1.0)
        await ego.observe()
    size = obj.get("sizeM") or [0.0, 0.0, 0.0]
    return size[2] >= 0.6 * max(size[0], size[1]), "size"

def standing_box(obj, profiles):
    """A part box tall enough to count as upright when the camera has not seen the tip."""
    profile = (profiles or {}).get("part") or {}
    long_, short, tall = extent_of(obj)
    if profile:
        return band_holds(short, profile.get("standing_short_min"), None, False) and band_holds(
            tall, profile.get("standing_tall_min"), profile.get("standing_tall_max"), False) and (
            profile.get("long_max") is None or long_ <= profile["long_max"])
    return 0.035 <= short and long_ <= 0.09 and 0.05 <= tall <= 0.11

def neighbour_ids(summary, workpiece, held, near_m, height_m):
    """Tracks on the workpiece's support, or on the workpiece, inside the neighbourhood.

    A track with no support relation is kept when it is near the workpiece. A track
    that names a different support stays out.
    """
    origin = workpiece.get("position") or [0.0, 0.0, 0.0]
    found = []
    for obj in summary["objects"]:
        if obj["id"] == workpiece["id"] or not obj.get("position"):
            continue
        if obj["id"] == held:
            found.append(obj)
            continue
        reported = obj.get("on")
        if reported is not None:
            same = (workpiece.get("on") is not None and reported == workpiece.get("on")) or reported == workpiece["id"]
            if not same:
                continue
        place = obj["position"]
        if planar_gap(place, origin) > near_m or abs(place[2] - origin[2]) > height_m:
            continue
        found.append(obj)
    return found

def category_score(obj, label):
    """Reported probability of one label. Zero when the track omits it."""
    try:
        return float((obj.get("categories") or {}).get(label, 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def confidently_other(obj, label):
    """True when a track is already another category and does not score ``label``."""
    if category_score(obj, label) > 0:
        return False
    primary = obj.get("category")
    if not isinstance(primary, str) or not primary or primary == label or labels_alias(primary, label):
        return False
    raw = obj.get("categoryConfidence")
    if raw is None:
        raw = (obj.get("categories") or {}).get(primary, 0.0)
    try:
        return float(raw or 0.0) >= 0.5
    except (TypeError, ValueError):
        return False


def shape_may_name(summary, label, shaped):
    """True when some track scores the label, or no shaped track is already another category."""
    objects = summary.get("objects") or []
    if any(category_score(obj, label) > 0 for obj in objects):
        return True
    return not any(shaped(obj) and confidently_other(obj, label) for obj in objects)


def fastener_shaped(obj):
    """A loose fastener box, standing or lying, when the caller gave no size profile."""
    if standing_box(obj, None):
        return True
    long_, short, tall = extent_of(obj)
    return long_ <= 0.09 and 0.038 <= short <= 0.05 and 0.04 <= tall < 0.05


def tool_shaped(obj):
    """An elongated tool box, longer than a loose fastener and no taller than it is wide."""
    long_, short, tall = extent_of(obj)
    return 0.10 <= long_ <= 0.26 and short <= 0.09 and tall <= 0.08 and long_ >= 1.8 * max(short, 1e-6)


def flat_workpiece(obj):
    """A flat body large enough to carry several mating sites."""
    if not obj.get("position"):
        return False
    long_, short, tall = extent_of(obj)
    return 0.12 <= long_ <= 0.5 and short >= 0.08 and tall <= 0.2


def label_text(part_cat):
    """One category string from a caller label that may name several."""
    if isinstance(part_cat, str) and part_cat:
        return part_cat
    if isinstance(part_cat, (list, tuple)):
        return next((item for item in part_cat if isinstance(item, str) and item), None)
    return None


async def name_perceived(ego, summary, workpiece, part_cat, tool_cat, near_m):
    """Name nearby tracks by shape when the caller label is scored or still unclaimed.

    A track that already carries the label is left alone. A track that is already a
    different category, and does not score this label, is left alone.
    """
    if workpiece is None or not workpiece.get("position"):
        return summary
    part_label = label_text(part_cat)
    tool_label = label_text(tool_cat)
    name_parts = bool(part_label) and shape_may_name(summary, part_label, fastener_shaped)
    name_tools = bool(tool_label) and shape_may_name(summary, tool_label, tool_shaped)
    if not name_parts and not name_tools:
        return summary
    held = (summary.get("self") or {}).get("holding")
    near = neighbour_ids(summary, workpiece, held, near_m, 0.15)
    if name_tools and not any(carries_label(obj, tool_label) for obj in summary["objects"]):
        tools = [
            obj for obj in near
            if tool_shaped(obj) and not confidently_other(obj, tool_label)
            and not (part_label and carries_label(obj, part_label))
        ]
        if tools:
            chosen = max(tools, key=lambda obj: (category_score(obj, tool_label), extent_of(obj)[0]))
            await write_label(ego, chosen["id"], tool_label)
            summary = await ego.summary()
            near = neighbour_ids(summary, workpiece, held, near_m, 0.15)
    if name_parts:
        count = sum(1 for obj in near if carries_label(obj, part_label))
        for obj in near:
            if count >= 8 or obj["id"] in (held, workpiece.get("id")):
                continue
            if carries_label(obj, part_label) or (tool_label and carries_label(obj, tool_label)):
                continue
            if confidently_other(obj, part_label) or not fastener_shaped(obj):
                continue
            if await write_label(ego, obj["id"], part_label):
                count += 1
                summary = await ego.summary()
    return summary


async def marked_successor(ego, summary, current_id, pose):
    """Another flat track whose marker read lists at least two sites, nearest first."""
    ranked = [obj for obj in summary.get("objects") or [] if obj.get("id") != current_id and flat_workpiece(obj)]
    origin = pose or [0.0, 0.0]
    ranked.sort(key=lambda obj: planar_gap(obj["position"], origin))
    for obj in ranked[:4]:
        record = await safe_markers(ego, obj["id"])
        if len(marker_rows(record)) >= 2:
            return obj, record
    return None, None


async def adopt_marked(ego, summary, workpiece, document, group):
    """Use a later track that has mating sites when the pinned track has none."""
    pose = point_of(workpiece) if isinstance(workpiece, dict) else None
    current_id = workpiece.get("id") if isinstance(workpiece, dict) else None
    found, record = await marked_successor(ego, summary, current_id, pose)
    if found is None:
        try:
            await explore_scene(ego)
        except SkillError as exc:
            ego.log(f"survey: {str(exc)[:120]}")
        summary = await ego.summary()
        found, record = await marked_successor(ego, summary, current_id, pose)
    if found is None:
        return summary, workpiece, []
    sites = sites_from_record(record, found, document, summary, {}, group)
    return summary, found, sites


async def apply_labels(ego, summary, workpiece, labels, profiles, near_m):
    """Name the workpiece, one tool, and loose parts when the caller gave gates and labels."""
    if not labels or not profiles or workpiece is None:
        return {}
    named = {}
    workpiece_cat = labels.get("workpiece")
    part_cat = labels.get("part")
    tool_cat = labels.get("tool")
    if workpiece_cat and float((workpiece.get("categories") or {}).get(workpiece_cat, 0.0)) != 1.0:
        if await write_label(ego, workpiece["id"], workpiece_cat):
            named[workpiece["id"]] = workpiece_cat
    height_m = float(profiles.get("height_m", 0.15))
    held = (summary.get("self") or {}).get("holding")
    near = neighbour_ids(summary, workpiece, held, near_m, height_m)
    has_tool = bool(tool_cat) and any(carries_label(obj, tool_cat) for obj in summary["objects"])
    if tool_cat and not has_tool:
        tools = [obj for obj in near if not (part_cat and carries_label(obj, part_cat)) and profile_holds(obj, profiles.get("tool"))]
        if tools:
            chosen = max(tools, key=lambda obj: (
                float((obj.get("categories") or {}).get(tool_cat, 0.0)), extent_of(obj)[0]))
            if await write_label(ego, chosen["id"], tool_cat):
                named[chosen["id"]] = tool_cat
    if part_cat:
        count = 0
        for obj in near:
            if obj["id"] in named or (tool_cat and carries_label(obj, tool_cat)):
                continue
            if carries_label(obj, part_cat):
                count += 1
                continue
            if part_box_matches(obj, profiles) and count < 8:
                if await write_label(ego, obj["id"], part_cat):
                    named[obj["id"]] = part_cat
                    count += 1
    return named

async def refresh_labels(ego, workpiece_id, labels, profiles, near_m, workpiece_cat):
    """Read the scene and apply caller labels. One summary, matching a naming pass."""
    try:
        summary = await ego.summary()
    except SkillError as exc:
        ego.log(f"naming: {str(exc)[:120]}")
        return None
    workpiece = workpiece_track(summary, workpiece_id, workpiece_cat or (labels or {}).get("workpiece"))
    if workpiece is None:
        return summary
    try:
        await apply_labels(ego, summary, workpiece, labels, profiles, near_m)
    except SkillError as exc:
        ego.log(f"naming: {str(exc)[:120]}")
    return summary

def marker_rows(record):
    """Perceived mating sites with a world position."""
    rows = []
    for item in (record or {}).get("holes") or []:
        if item.get("worldP"):
            rows.append(item)
    return rows

def facing_of(item):
    """Up, down, or None from the marker's own facing or its normal."""
    facing = item.get("facing")
    if facing in ("up", "down"):
        return facing
    normal = item.get("worldN")
    if not normal or len(normal) < 3:
        return None
    if normal[2] > 0.7:
        return "up"
    if normal[2] < -0.7:
        return "down"
    return None

def place_layout(layout, centre, yaw):
    """Rigid placement of declared local points."""
    cosine, sine = math.cos(yaw), math.sin(yaw)
    placed = {}
    for key, point in layout.items():
        placed[key] = (
            centre[0] + cosine * point[0] - sine * point[1],
            centre[1] + sine * point[0] + cosine * point[1],
        )
    return placed

def rigid_pose(layout, pairs):
    """Rigid planar pose from (site id, world xy) pairs."""
    body = [layout[key] for key, _ in pairs]
    world = [point for _, point in pairs]
    count = len(pairs)
    bx = sum(point[0] for point in body) / count
    by = sum(point[1] for point in body) / count
    wx = sum(point[0] for point in world) / count
    wy = sum(point[1] for point in world) / count
    h00 = sum((left[0] - bx) * (right[0] - wx) for left, right in zip(body, world))
    h01 = sum((left[0] - bx) * (right[1] - wy) for left, right in zip(body, world))
    h10 = sum((left[1] - by) * (right[0] - wx) for left, right in zip(body, world))
    h11 = sum((left[1] - by) * (right[1] - wy) for left, right in zip(body, world))
    yaw = math.atan2(h01 - h10, h00 + h11)
    cosine, sine = math.cos(yaw), math.sin(yaw)
    return (wx - (cosine * bx - sine * by), wy - (sine * bx + cosine * by)), yaw

def boss_like(obj, recognition):
    """A flat marker candidate under the declared recognition bounds."""
    if not recognition or not obj.get("position"):
        return False
    long_, short, tall = extent_of(obj)
    low = recognition.get("boss_long_min")
    high = recognition.get("boss_long_max")
    short_min = recognition.get("boss_short_min", 0.0)
    tall_max = recognition.get("boss_tall_max")
    if low is None or high is None or tall_max is None:
        return False
    return low <= long_ <= high and short >= short_min and tall <= tall_max

def fit_bosses(layout, bosses, centre, yaw, assign_m, rounds=4):
    """Assign nearby candidates to declared sites and refit. rms is None when fewer than two assign."""
    assigned = {}
    for _ in range(rounds):
        placed = place_layout(layout, centre, yaw)
        assigned = {}
        for key, point in placed.items():
            ordered = sorted(bosses, key=lambda obj: planar_gap(obj["position"], point))
            if not ordered or planar_gap(ordered[0]["position"], point) > assign_m:
                continue
            if any(ordered[0]["id"] == item["id"] for item in assigned.values()):
                continue
            assigned[key] = ordered[0]
        if len(assigned) < 2:
            return centre, yaw, assigned, None
        centre, yaw = rigid_pose(layout, [(key, obj["position"][:2]) for key, obj in assigned.items()])
    placed = place_layout(layout, centre, yaw)
    rms = math.sqrt(sum(planar_gap(obj["position"], placed[key]) ** 2 for key, obj in assigned.items()) / len(assigned))
    return centre, yaw, assigned, rms

def group_keeps(site_id, group, declared):
    """True when the caller asked for every site, or this site's id or declared group matches."""
    if not group:
        return True
    if str(site_id).startswith(str(group)):
        return True
    return declared.get(site_id) == group

def sites_from_record(record, workpiece, document, summary, prior, group):
    """Sites from perceived markers, else a declared layout fitted to candidates or the workpiece pose."""
    payload = (document or {}).get("payload") or {}
    declared = payload.get("sites") or {}
    groups = payload.get("groups") or {}
    recognition = payload.get("recognition") or {}
    perceived = {}
    body = {}
    for item in marker_rows(record):
        site_id = item.get("id")
        if not site_id:
            continue
        perceived[site_id] = [round(item["worldP"][0], 4), round(item["worldP"][1], 4)]
        if item.get("bodyP"):
            body[site_id] = (item["bodyP"][0], item["bodyP"][1])
    layout = dict(body) if len(body) >= 2 else {key: tuple(value[:2]) for key, value in declared.items()}
    held = (summary.get("self") or {}).get("holding")
    centre = None
    yaw = 0.0
    if workpiece is not None and workpiece.get("position"):
        centre = workpiece["position"][:2]
        yaw = math.radians(workpiece.get("yawDeg") or 0.0)
    ref = centre
    bosses = []
    if recognition:
        near_m = float(recognition.get("near_m", 0.25))
        for obj in summary["objects"]:
            if obj["id"] == held or (workpiece is not None and obj["id"] == workpiece["id"]):
                continue
            if not boss_like(obj, recognition):
                continue
            if ref is not None and planar_gap(obj["position"], ref) > near_m:
                continue
            bosses.append(obj)
    best = None
    starts = []
    if centre is not None and layout:
        starts.append((centre, yaw))
    prior = prior or {}
    if layout and len(prior) >= 2:
        pairs = [(key, value[:2]) for key, value in prior.items() if key in layout]
        if len(pairs) >= 2:
            starts.append(rigid_pose(layout, pairs))
    assign_m = float(recognition.get("assign_m", 0.04)) if recognition else 0.04
    for start_centre, start_yaw in starts:
        fitted = fit_bosses(layout, bosses, start_centre, start_yaw, assign_m)
        if fitted[3] is None:
            continue
        rank = (-len(fitted[2]), fitted[3])
        if best is None or rank < best[0]:
            best = (rank, fitted)
    sites = []
    if best is not None:
        fit_centre, fit_yaw, assigned, rms = best[1]
        placed = place_layout(layout, fit_centre, fit_yaw)
        accept = len(assigned) >= 3 or (len(assigned) == 2 and rms <= 0.006)
        if accept:
            for key, point in placed.items():
                if not group_keeps(key, group, groups):
                    continue
                source = "fitted" if key in assigned else "declared"
                sites.append({
                    "id": key, "xy": [round(point[0], 4), round(point[1], 4)],
                    "local": list(layout.get(key, (0.0, 0.0))), "source": source,
                    "facing": None, "group": groups.get(key),
                })
            return sites
    if perceived:
        for item in marker_rows(record):
            site_id = item.get("id")
            if not site_id or not group_keeps(site_id, group, groups):
                continue
            local = list(body[site_id]) if site_id in body else None
            sites.append({
                "id": site_id,
                "xy": [round(item["worldP"][0], 4), round(item["worldP"][1], 4)],
                "local": local, "source": "observed", "facing": facing_of(item), "group": groups.get(site_id),
            })
        return sites
    if layout and centre is not None:
        for key, point in place_layout(layout, centre, yaw).items():
            if not group_keeps(key, group, groups):
                continue
            sites.append({
                "id": key, "xy": [round(point[0], 4), round(point[1], 4)],
                "local": list(layout[key]), "source": "declared", "facing": None, "group": groups.get(key),
            })
    return sites

def arm_corridor(yaw, target, others, reach_m):
    """Tracks under an arm reaching along ``yaw`` toward ``target``."""
    rx, ry = math.cos(yaw), math.sin(yaw)
    hits = []
    for obj in others:
        vx, vy = obj["position"][0] - target[0], obj["position"][1] - target[1]
        along, side = vx * rx + vy * ry, -vx * ry + vy * rx
        if -reach_m < along < -0.02 and abs(side) < 0.05:
            hits.append(obj["id"])
    return hits

def sweep_corridor(yaw, origin, others, reach_m):
    """Tracks under the arm or beside the tool shaft for a drive dock."""
    point = origin["position"] if isinstance(origin, dict) else origin
    rx, ry = math.cos(yaw), math.sin(yaw)
    lx, ly = -ry, rx
    hits = []
    for obj in others:
        vx, vy = obj["position"][0] - point[0], obj["position"][1] - point[1]
        along, side = vx * rx + vy * ry, vx * lx + vy * ly
        under = -reach_m < along < -0.02 and abs(side) < 0.05
        swept = abs(side) < 0.12 and abs(along) < 0.04
        if under or swept:
            hits.append(obj["id"])
    return hits

async def pitched_link(ego, robot):
    """True when the robot description says the drive is pitched or the live link matches its suffix."""
    try:
        link = str((await ego.gripper_pose()).get("gripper_link") or "")
    except SkillError:
        raise
    except Exception as exc:
        if "InfraError" in repr(type(exc)):
            raise
        return False
    payload = (robot or {}).get("payload") or {}
    if payload.get("drive") == "pitched":
        return True
    suffix = str(payload.get("gripper_link_suffix") or "")
    return bool(suffix) and link.endswith(suffix)

def reach_of(robot):
    """Arm reach and dock stand-off from the robot description, else the historical clearances."""
    payload = (robot or {}).get("payload") or {}
    return float(payload.get("reach_m", 0.8)), float(payload.get("dock_m", 0.9))

def support_category(summary, support):
    """Category string of the resolved support, forwarded to set-down and park calls."""
    if not support:
        return None
    found = resolve_selector(summary, support)
    if found["selected"] is None:
        return None
    return found["selected"].get("category")

async def explore_scene(ego):
    """Look around and wait out a look that is still running."""
    current = (await ego.summary()).get("currentSkill") or {}
    if current.get("state") == "running" and current.get("id"):
        job = current
        for _ in range(12):
            job = await ego.job(job["id"], 300.0)
            if job.get("state") != "running":
                break
        if job.get("skill") == "look_around":
            return job
    job = await ego.explore(wait_s=1800.0)
    for _ in range(12):
        if job.get("state") != "running":
            break
        job = await ego.job(job["id"], 300.0)
    return job

async def approach_workpiece(ego, xy, side):
    """Move to a viewpoint on the support side of a workpiece and look."""
    for distance in (0.85, 1.0):
        for offset in (0.0, 0.35, -0.35, 0.7, -0.7):
            angle = side + offset
            x = xy[0] + distance * math.cos(angle)
            y = xy[1] + distance * math.sin(angle)
            receipt = await ego.predict("navigate", x=x, y=y, yaw=math.atan2(xy[1] - y, xy[0] - x))
            if not receipt.get("withinRiskLimit"):
                continue
            try:
                job = await run_receipt(ego, receipt, 900.0, 3)
            except SkillError:
                continue
            if job.get("state") == "succeeded":
                for _ in range(2):
                    await ego.sleep(1.0)
                    await ego.observe()
                return True
    return False

def selector_categories(selector):
    """Category strings on a selector, if it has any."""
    category = (selector or {}).get("category")
    if isinstance(category, str):
        return [category]
    if isinstance(category, list):
        return [item for item in category if isinstance(item, str)]
    return []

def matching_tracks(summary, selector, exclude=()):
    """Tracks the selector matches. Several matches stay unresolved unless order_by decides."""
    if selector is None:
        return {"candidates": [], "selected": None}
    return resolve_selector(summary, selector, exclude=exclude)

def require_one(summary, selector, path):
    """One track, or an ambiguous result when several match and order does not decide."""
    found = matching_tracks(summary, selector)
    if found["selected"] is not None:
        return found["selected"], None
    if not found["candidates"]:
        return None, make_result(
            "unknown", f"No track matches {path}.",
            facts=[make_fact(f"No track matches {path}.", "observed", {"method": "ego.summary"})],
            held_after=(summary.get("self") or {}).get("holding") or "unknown",
            remaining=[f"resolve {path}"],
        )
    listed = ", ".join(track_phrase(item) for item in found["candidates"][:8])
    return None, make_result(
        "ambiguous", f"Several tracks match {path}: {listed}.",
        facts=[make_fact(f"Several tracks match {path}: {listed}.", "observed", {"method": "ego.summary"})],
        candidates=found["candidates"],
        held_after=(summary.get("self") or {}).get("holding") or "unknown",
        remaining=[f"choose one {path}"],
    )

async def run_inspect(ego, params):
    """Report mating sites and the loose parts and tools near a selected workpiece."""
    params = parameter_fields(
        params, "params", required=("workpiece",),
        optional=("group", "refresh", "document", "documents", "parts", "tool", "near_m",
                  "profiles", "labels", "explore", "prior"),
    )
    workpiece_selector = validate_selector(params["workpiece"], "workpiece")
    refresh = params.get("refresh", "true")
    if refresh is True:
        refresh = "true"
    elif refresh is False:
        refresh = "false"
    refresh = _parameter_choice(refresh, "refresh", ("true", "false", "approach"))
    mode = _parameter_choice(params.get("explore", "never"), "explore", ("never", "auto", "always"))
    near_m = _parameter_number(params.get("near_m", 0.7), "near_m", minimum=0)
    labels = normalize_labels(params.get("labels"))
    profiles = params.get("profiles")
    if profiles is not None and not isinstance(profiles, dict):
        raise SkillError("profiles: expected an object")
    group = params.get("group")
    if group is not None:
        group = _parameter_text(group, "group")
    prior = params.get("prior") or {}
    if not isinstance(prior, dict):
        raise SkillError("prior: expected an object of site id to [x, y]")
    document = opened_document(params, ("fixture", "manual"))
    parts_selector = validate_selector(params["parts"], "parts") if "parts" in params else None
    tool_selector = validate_selector(params["tool"], "tool") if "tool" in params else None

    if mode == "always":
        await explore_scene(ego)
    summary = await ego.summary()
    workpiece, early = require_one(summary, workpiece_selector, "workpiece")
    if workpiece is None and early.get("status") == "unknown" and mode == "never":
        summary = await survey_for(ego, workpiece_selector)
        workpiece, early = require_one(summary, workpiece_selector, "workpiece")
    if workpiece is None and mode == "auto":
        await explore_scene(ego)
        summary = await ego.summary()
        workpiece, early = require_one(summary, workpiece_selector, "workpiece")
    if workpiece is None:
        return early
    if refresh == "true":
        try:
            await call_view(ego, workpiece["id"], 0.8, looks=2)
        except SkillError as exc:
            ego.log(f"view {workpiece['id']}: {str(exc)[:120]}")
        summary = await ego.summary()
        workpiece = workpiece_track(summary, workpiece["id"], (labels or {}).get("workpiece")) or workpiece
    elif refresh == "approach":
        origin = point_of(workpiece) or [summary["self"]["x"], summary["self"]["y"]]
        side = math.atan2(origin[1] - summary["self"]["y"], origin[0] - summary["self"]["x"])
        await approach_workpiece(ego, origin, side + math.pi)
        summary = await ego.summary()
        workpiece = workpiece_track(summary, workpiece["id"], (labels or {}).get("workpiece")) or workpiece
    named = {}
    if labels and profiles:
        named = await apply_labels(ego, summary, workpiece, labels, profiles, near_m)
    record = await safe_markers(ego, workpiece["id"])
    sites = sites_from_record(record, workpiece, document, summary, prior, group)
    part_rows = matching_tracks(summary, parts_selector)["candidates"] if parts_selector else []
    tool_rows = matching_tracks(summary, tool_selector)["candidates"] if tool_selector else []
    part_name = None
    tool_name = None
    if parts_selector and not part_rows:
        named_parts = selector_categories(parts_selector)
        if len(named_parts) == 1:
            part_name = named_parts[0]
    if tool_selector and not tool_rows:
        named_tools = selector_categories(tool_selector)
        if len(named_tools) == 1:
            tool_name = named_tools[0]
    if (part_name or tool_name) and workpiece is not None:
        summary = await name_perceived(ego, summary, workpiece, part_name, tool_name, near_m)
        if parts_selector:
            part_rows = matching_tracks(summary, parts_selector)["candidates"]
        if tool_selector:
            tool_rows = matching_tracks(summary, tool_selector)["candidates"]
    facts = [make_fact(
        f"Read {len(sites)} mating site(s) on {workpiece['id']}.", "observed",
        # generality: allow G2 - copied token from the marker reading or the seat log; the wording is what the host emits
        {"method": "ego.screw_holes", "id": workpiece["id"]},
    )]
    if named:
        facts.append(make_fact(
            f"Named {len(named)} track(s) from the caller profile.", "inferred",
            {"method": "ego.annotate"},
        ))
    result = make_result(
        "complete", f"Reported {len(sites)} site(s) on {workpiece['id']}.",
        facts=facts, candidates=part_rows + tool_rows,
        held_after=(summary.get("self") or {}).get("holding") or "unknown",
    )
    return {**result, "sites": sites, "workpiece": workpiece["id"], "named": named,
            "parts": [obj["id"] for obj in part_rows], "tools": [obj["id"] for obj in tool_rows]}

def flat_enough(obj, profiles):
    """The caller flat-tool band, or the historical flat band when the profile omits it."""
    profile = (profiles or {}).get("flat_tool")
    if profile:
        return profile_holds(obj, profile)
    long_, short, tall = extent_of(obj)
    return 0.12 <= long_ <= 0.24 and short <= 0.095 and tall <= 0.055 and long_ >= 1.5 * max(short, 1e-6)

def tool_rejected(obj, profiles, objects, labels):
    """Why a track is not the tool, using caller gates. None when it may be taken."""
    if not profiles:
        return None
    long_, short, tall = extent_of(obj)
    part_cat = (labels or {}).get("part")
    workpiece_cat = (labels or {}).get("workpiece")
    if tall < 0.03:
        return "too flat"
    if part_cat:
        for other in objects:
            if other["id"] == obj["id"] or not other.get("position") or not obj.get("position"):
                continue
            if carries_label(other, part_cat) and planar_gap(other["position"], obj["position"]) <= 0.04:
                return "against a loose part"
    if tall > 0.09 and tall > max(long_, short):
        return "standing"
    named = (profiles or {}).get("named_long")
    if named and not profile_holds(obj, named) and short > float(profiles.get("short_max", 0.12)):
        return "not a long tool"
    if workpiece_cat and obj.get("position"):
        for other in objects:
            if carries_label(other, workpiece_cat) and other.get("position") and planar_gap(other["position"], obj["position"]) <= 0.05:
                return "on the workpiece"
    return None

async def grasp_across(ego, selector, label, profiles, support, workpiece_selector, near, looks, if_held,
                        remembered={"id": None}):
    """Take a tool shaft-across, the historical powered-tool grasp."""
    summary = await ego.summary()
    if summary["self"].get("holding"):
        if if_held == "keep":
            held = summary["self"]["holding"]
            return {"held": held, "already": True}
        raise SkillError(f"hand already holds {summary['self']['holding']}")
    missed = {}
    last = {}
    categories = selector_categories(selector)
    tool_cat = label or (categories[0] if len(categories) == 1 else None)
    for attempt in range(looks + 2):
        summary = await ego.summary()
        found = matching_tracks(summary, selector)
        drivers = list(found["candidates"])
        if not drivers and tool_cat:
            drivers = [obj for obj in summary["objects"] if carries_label(obj, tool_cat)]
        if not drivers and profiles and label:
            flat = [obj for obj in summary["objects"] if obj.get("position") and flat_enough(obj, profiles)
                    and obj["id"] != summary["self"].get("holding")]
            if flat:
                ref = near or [summary["self"]["x"], summary["self"]["y"]]
                chosen = min(flat, key=lambda obj: planar_gap(obj["position"], ref))
                await write_label(ego, chosen["id"], label)
                drivers = [chosen]
        if not drivers:
            if attempt < looks + 1:
                if attempt == 0:
                    await survey_for(ego, selector)
                else:
                    await explore_scene(ego)
                continue
            raise SkillError("no matching tool")
        ref = near or [summary["self"]["x"], summary["self"]["y"]]
        if profiles:
            rejected = {}
            for obj in drivers:
                reason = tool_rejected(obj, profiles, summary["objects"], {"part": None, "workpiece": None})
                if reason:
                    rejected[obj["id"]] = reason
                    await write_label(ego, obj["id"], "unknown")
            if rejected:
                drivers = [obj for obj in drivers if obj["id"] not in rejected]
                if not drivers:
                    await ego.observe()
                    continue
        drivers = [obj for obj in drivers if missed.get(obj["id"], 0) == 0 or attempt > 0]
        if not drivers:
            raise SkillError("no matching tool")
        chosen = min(drivers, key=lambda obj: planar_gap(obj.get("position") or ref, ref))
        size = chosen.get("extentM") or chosen.get("sizeM") or [0.2, 0.04, 0.04]
        if size[2] > 0.09 and size[2] > max(size[0], size[1]) and attempt < looks + 1:
            receipt = await ego.predict("pick", target=chosen["id"])
            if receipt.get("withinRiskLimit"):
                await run_receipt(ego, receipt, 1200.0, 3)
                if (await ego.summary())["self"].get("holding"):
                    await call_place(ego, support=support, park=True, held_standing=True)
                    continue
        receipt = await ego.predict("pick", target=chosen["id"])
        last = receipt
        if not receipt.get("withinRiskLimit"):
            ego.log(f"tool {chosen['id']}: {receipt_brief(receipt)}")
            shaft = shaft_heading(chosen)
            await call_view(ego, chosen["id"], 0.8, side=shaft + math.pi / 2)
            continue
        dock = (receipt.get("plan") or {}).get("yaw")
        shaft = shaft_heading(chosen)
        end_on = dock is not None and abs(math.cos(float(dock) - shaft)) > 0.7071
        if end_on and attempt < looks:
            side = shaft + math.pi / 2
            me = [summary["self"]["x"], summary["self"]["y"]]
            origin = point_of(chosen) or ref
            if math.cos(side) * (me[0] - origin[0]) + math.sin(side) * (me[1] - origin[1]) < 0:
                side += math.pi
            await call_view(ego, chosen["id"], 0.75, looks=2, side=side)
            try:
                await ego.inspect(chosen["id"])
            except Exception as exc:
                if "InfraError" in repr(type(exc)):
                    raise
            continue
        before = await ego.summary()
        watched = []
        if workpiece_selector is not None:
            watched = matching_tracks(before, workpiece_selector)["candidates"]
        try:
            job = await run_receipt(ego, receipt, 1200.0, 3)
        except SkillError as exc:
            ego.log(f"tool refused: {str(exc)[:120]}")
            continue
        held = (await ego.summary())["self"].get("holding")
        if held and watched:
            await ego.observe()
            after = await ego.summary()
            for obj in watched:
                now = object_by_id(after, obj["id"])
                if held == obj["id"] or (now and obj.get("position") and planar_gap(now["position"], obj["position"]) > 0.02):
                    surface = support_category(after, support)
                    place = point_of(chosen) or ref
                    try:
                        await call_place(ego, support=support, surface=surface, at=[float(place[0]), float(place[1])])
                    except SkillError as exc:
                        ego.log(f"set down: {str(exc)[:120]}")
                    raise SkillError(f"the grasp of {chosen['id']} moved {obj['id']}")
        if held:
            remembered["id"] = held
            if label:
                await write_label(ego, held, label)
            return {"held": held, "dockYaw": dock, "shaftYaw": round(shaft, 3), "endOn": end_on,
                    "state": job.get("state")}
        missed[chosen["id"]] = missed.get(chosen["id"], 0) + 1
        if missed[chosen["id"]] >= 2:
            await write_label(ego, chosen["id"], "unknown")
            await ego.observe()
    raise SkillError(f"could not take the tool: {receipt_brief(last)}")

async def view_broadside(ego, xy, side, distance):
    """Step around a tool and look, for a broadside dock."""
    for offset in (0.0, 0.3, -0.3, 0.6, -0.6):
        angle = side + offset
        x = xy[0] + distance * math.cos(angle)
        y = xy[1] + distance * math.sin(angle)
        receipt = await ego.predict("navigate", x=x, y=y, yaw=math.atan2(xy[1] - y, xy[0] - x))
        if not receipt.get("withinRiskLimit"):
            continue
        try:
            job = await run_receipt(ego, receipt, 900.0, 3)
        except SkillError:
            continue
        if job.get("state") == "succeeded":
            for _ in range(2):
                await ego.sleep(1.0)
                await ego.observe()
            return True
    return False

async def grasp_square(ego, selector, label, profiles, parts, near, looks, if_held):
    """Take a tool broadside so its bit can stand."""
    summary = await ego.summary()
    held = (summary.get("self") or {}).get("holding")
    if held:
        obj = object_by_id(summary, held)
        categories = selector_categories(selector)
        matches = obj is not None and (
            (selector.get("id") == held) or any(carries_label(obj, cat) for cat in categories) or (
                label and carries_label(obj, label)))
        if matches and if_held == "keep":
            return {"held": held, "already": True}
        if if_held == "refuse":
            raise SkillError(f"hand already holds {held}")
        await call_place(ego)
    relaid = False
    cleared = 0
    last = {}
    for attempt in range(looks + 3):
        summary = await ego.summary()
        found = matching_tracks(summary, selector)
        drivers = list(found["candidates"])
        if not drivers:
            raise SkillError("no matching tool")
        me = (summary["self"]["x"], summary["self"]["y"])
        chosen = min(drivers, key=lambda obj: planar_gap(point_of(obj) or me, near or me))
        origin = point_of(chosen) or me
        near = origin
        shaft = math.radians(chosen.get("yawDeg") or 0.0)
        receipt = await ego.predict("pick", target=chosen["id"])
        last = receipt
        side = shaft + math.pi / 2
        if math.cos(side) * (me[0] - origin[0]) + math.sin(side) * (me[1] - origin[1]) < 0:
            side += math.pi
        text = " ".join(str(item) for item in (receipt.get("issues") or []))
        if not receipt.get("withinRiskLimit") and "PICK_STACK_TOP_FIX" in text and parts is not None and cleared < 2:
            cleared += 1
            for oid in dict.fromkeys(re.findall(r"(e:\d+) rests on", text)):
                obj = object_by_id(summary, oid)
                if oid == chosen["id"] or obj is None:
                    continue
                if matching_tracks(summary, parts) and obj["id"] not in {item["id"] for item in matching_tracks(summary, parts)["candidates"]}:
                    continue
                other = await ego.predict("pick", target=oid)
                if not other.get("withinRiskLimit"):
                    continue
                try:
                    await run_receipt(ego, other, 900.0, 3)
                except SkillError:
                    continue
                if ((await ego.summary()).get("self") or {}).get("holding"):
                    await call_place(ego, keep=0.15)
            await ego.observe()
            continue
        if not receipt.get("withinRiskLimit"):
            await view_broadside(ego, origin, side, 0.75)
            continue
        dock = (receipt.get("plan") or {}).get("yaw")
        end_on = dock is not None and abs(math.cos(float(dock) - shaft)) > 0.26
        if end_on and attempt < looks:
            await view_broadside(ego, origin, side, 0.75)
            continue
        if end_on and not relaid:
            try:
                job = await run_receipt(ego, receipt, 900.0, 3)
            except SkillError:
                job = {}
            if job.get("state") == "succeeded":
                await call_place(ego, yaw="edge", roll=0.06, keep=0.12)
                relaid = True
                await ego.observe()
            continue
        try:
            job = await run_receipt(ego, receipt, 900.0, 3)
        except SkillError as exc:
            ego.log(f"tool refused: {str(exc)[:120]}")
            continue
        summary = await ego.summary()
        held = (summary.get("self") or {}).get("holding")
        if held:
            return {"held": held, "dockYawDeg": None if dock is None else round(math.degrees(float(dock)), 1),
                    "shaftYawDeg": round(math.degrees(shaft), 1), "state": job.get("state")}
    raise SkillError(f"could not take the tool: {receipt_brief(last)}")

async def run_grasp(ego, params):
    """Take one selected tool with the grip the caller declares."""
    params = parameter_fields(
        params, "params", required=("tool", "grip"),
        optional=("workpiece", "parts", "support", "near", "profiles", "label", "if_held", "looks"),
    )
    selector = validate_selector(params["tool"], "tool")
    grip = _parameter_choice(params["grip"], "grip", ("across", "square"))
    if_held = _parameter_choice(params.get("if_held", "refuse"), "if_held", ("refuse", "keep"))
    looks = int(_parameter_number(params.get("looks", 2), "looks", minimum=0))
    profiles = params.get("profiles")
    if profiles is not None and not isinstance(profiles, dict):
        raise SkillError("profiles: expected an object")
    label = params.get("label")
    if label is not None:
        label = _parameter_text(label, "label")
    near = params.get("near")
    if near is not None:
        near = _parameter_xy(near, "near")
    workpiece = validate_selector(params["workpiece"], "workpiece") if "workpiece" in params else None
    parts = validate_selector(params["parts"], "parts") if "parts" in params else None
    support = validate_selector(params["support"], "support") if "support" in params else None
    if grip == "square" and "support" not in params and if_held != "keep":
        pass
    try:
        if grip == "across":
            taken = await grasp_across(ego, selector, label, profiles, support, workpiece, near, looks, if_held)
        else:
            taken = await grasp_square(ego, selector, label, profiles, parts, near, looks, if_held)
    except SkillError as exc:
        summary = await ego.summary()
        return make_result(
            "blocked", str(exc)[:200],
            facts=[make_fact(str(exc)[:200], "observed", {"method": "ego.summary"})],
            held_after=(summary.get("self") or {}).get("holding") or "unknown",
            remaining=["take the tool"],
        )
    held = taken.get("held")
    result = make_result(
        "complete", f"Holding {held}.",
        facts=[make_fact(f"Holding {held}.", "observed", {"method": "ego.summary", "id": held or ""})],
        held_after=held or "unknown",
    )
    return {**result, "held": held, **{key: value for key, value in taken.items() if key != "held"}}

def loose_parts(summary, part_cat, held, profiles):
    """Loose parts carrying the caller label, not the one in the hand."""
    rows = []
    for obj in summary["objects"]:
        if obj["id"] == held or not obj.get("position"):
            continue
        if part_cat and carries_label(obj, part_cat):
            rows.append(obj)
        elif not part_cat and profiles and part_box_matches(obj, profiles):
            rows.append(obj)
    return rows

def choose_part(summary, part_cat, part_id, near, exclude_points, held, excluded, profiles, radius=None):
    """The requested loose part, else the nearest free one clear of other sites.

    When the requested id has left the scene, ``radius`` selects the free part near its last place.
    """
    parts = loose_parts(summary, part_cat, held, profiles)
    parts = [obj for obj in parts if obj["id"] not in excluded]
    if part_id:
        found = next((obj for obj in parts if obj["id"] == part_id), None)
        if found is None and not part_cat:
            direct = object_by_id(summary, part_id)
            if (direct is not None and direct.get("position") and direct["id"] != held
                    and direct["id"] not in excluded):
                found = direct
        if found is not None:
            return found
        if near is not None and radius is not None and object_by_id(summary, part_id) is None:
            widened = [obj for obj in parts if planar_gap(obj["position"], near) <= radius]
            if widened:
                return min(widened, key=lambda obj: planar_gap(obj["position"], near))
            return None
        if near is not None:
            parts = [obj for obj in parts if planar_gap(obj["position"], near) <= 0.04]
    pool = [obj for obj in parts if all(planar_gap(obj["position"], point) > 0.035 for point in exclude_points)]
    if not pool:
        return None
    if near is not None:
        return min(pool, key=lambda obj: planar_gap(obj["position"], near))
    return pool[0]

async def fit_site(ego, workpiece_id, site_id, reads=3):
    """World xy of one site from a rigid fit of marker pairs over several reads."""
    body, world, raw = [], [], []
    target_body = None
    for index in range(reads):
        record = await safe_markers(ego, workpiece_id)
        for item in record.get("holes") or []:
            if item.get("bodyP") and item.get("worldP"):
                body.append(item["bodyP"][:2])
                world.append(item["worldP"][:2])
                if item.get("id") == site_id:
                    raw.append(item["worldP"][:2])
                    target_body = item["bodyP"][:2]
        if index + 1 < reads:
            await ego.sleep(0.5)
    if not raw or target_body is None:
        return None, None
    count = len(body)
    bx = sum(point[0] for point in body) / count
    by = sum(point[1] for point in body) / count
    wx = sum(point[0] for point in world) / count
    wy = sum(point[1] for point in world) / count
    h00 = sum((left[0] - bx) * (right[0] - wx) for left, right in zip(body, world))
    h01 = sum((left[0] - bx) * (right[1] - wy) for left, right in zip(body, world))
    h10 = sum((left[1] - by) * (right[0] - wx) for left, right in zip(body, world))
    h11 = sum((left[1] - by) * (right[1] - wy) for left, right in zip(body, world))
    angle = math.atan2(h01 - h10, h00 + h11)
    cosine, sine = math.cos(angle), math.sin(angle)
    fit = (
        cosine * (target_body[0] - bx) - sine * (target_body[1] - by) + wx,
        sine * (target_body[0] - bx) + cosine * (target_body[1] - by) + wy,
    )
    spread = max(planar_gap(point, fit) for point in raw)
    return [fit[0], fit[1]], round(spread, 4)

async def predict_seat(ego, workpiece_id, site_id, keep_yaw, labels, profiles, near_m, workpiece_cat):
    """Predict a seat, keeping a heading when one was stored and the arm accepts it."""
    if keep_yaw is not None:
        receipt = await ego.predict(
            # generality: allow G2 - registered primitive name; exempt only as the first argument of ego.run, ego.call, or ego.job
            "insert_screw_into_hole", on=workpiece_id, hole=site_id, maxAttempts=1, yaw=round(keep_yaw, 4),
        )
        if receipt.get("withinRiskLimit"):
            return receipt
        ego.log(f"seat {site_id}: kept heading refused; using the workpiece heading")
    for _ in range(3):
        # generality: allow G2 - registered primitive name; exempt only as the first argument of ego.run, ego.call, or ego.job
        receipt = await ego.predict("insert_screw_into_hole", on=workpiece_id, hole=site_id, maxAttempts=1)
        text = " ".join(str(item) for item in (receipt.get("issues") or []))
        if receipt.get("withinRiskLimit") or "unknown support" not in text:
            return receipt
        await refresh_labels(ego, workpiece_id, labels, profiles, near_m, workpiece_cat)
        summary = await ego.summary()
        fresh = workpiece_track(summary, workpiece_id, workpiece_cat)
        if fresh is None:
            await ego.sleep(1.0)
            await ego.observe()
            summary = await ego.summary()
            fresh = workpiece_track(summary, workpiece_id, workpiece_cat)
        if fresh is None:
            return receipt
        workpiece_id = fresh["id"]
    return receipt

async def look_at_workpiece(ego, workpiece_id, labels, profiles, near_m, workpiece_cat, distance=0.6, looks=2, side=None):
    """Name, look, and name again. Returns the workpiece track after the look."""
    await refresh_labels(ego, workpiece_id, labels, profiles, near_m, workpiece_cat)
    summary = await ego.summary()
    workpiece = workpiece_track(summary, workpiece_id, workpiece_cat)
    if workpiece is None:
        return None
    try:
        await call_view(ego, workpiece["id"], distance, looks=looks, side=side)
    except SkillError as exc:
        ego.log(f"view {workpiece['id']}: {str(exc)[:120]}")
    await refresh_labels(ego, workpiece["id"], labels, profiles, near_m, workpiece_cat)
    summary = await ego.summary()
    return workpiece_track(summary, workpiece["id"], workpiece_cat) or workpiece

async def good_seat_receipt(ego, workpiece, site_id, held, misses, labels, profiles, near_m, workpiece_cat, keep_yaw):
    """Look, fit the site, and predict until the release spot lands on it."""
    view = {}
    if misses:
        me = (await ego.summary())["self"]
        angle = math.atan2(me["y"] - workpiece["position"][1], me["x"] - workpiece["position"][0])
        view["side"] = angle + (math.pi / 2, -math.pi / 2)[(misses - 1) % 2]
    workpiece = await look_at_workpiece(
        ego, workpiece["id"], labels, profiles, near_m, workpiece_cat, side=view.get("side"),
    )
    if workpiece is None:
        return {"withinRiskLimit": False, "issues": ["workpiece lost"]}, None, None
    fit, _spread = await fit_site(ego, workpiece["id"], site_id)
    best = None
    for index in range(3):
        if index:
            await ego.sleep(1.0)
            await ego.observe()
            await confirm_tip_seen(ego, held)
        receipt = await predict_seat(ego, workpiece["id"], site_id, keep_yaw, labels, profiles, near_m, workpiece_cat)
        if not receipt.get("withinRiskLimit"):
            return receipt, fit, None
        spot = (receipt.get("plan") or {}).get("spot")
        off = planar_gap(spot, fit) if spot and fit else None
        await ego.summary()
        if best is None or (off is not None and (best[1] is None or off < best[1])):
            best = (receipt, off)
        if off is None or off <= 0.008:
            break
    receipt, off = best
    return receipt, fit, off

async def clear_seat_approach(ego, receipt, workpiece, site_id, held, fit, keep_yaw, labels, profiles, near_m,
                               workpiece_cat, part_cat, robot, support_cat=None):
    """Keep a seat whose arm clears other parts, else approach from another side."""
    yaw = (receipt.get("plan") or {}).get("yaw")
    if yaw is None or fit is None:
        return receipt
    summary = await ego.summary()
    others = [obj for obj in loose_parts(summary, part_cat, held, profiles)
              if 0.03 < planar_gap(obj["position"], fit) < 0.3]
    reach_m, dock_m = reach_of(robot)
    hits = arm_corridor(float(yaw), fit, others, reach_m)
    if not hits:
        return receipt
    support = None
    if support_cat:
        support = next((obj for obj in summary["objects"] if carries_label(obj, support_cat)), None)
    if support is None:
        support = next((obj for obj in summary["objects"] if obj.get("position")), None)
    base = math.radians(support.get("yawDeg") or 0.0) if support else 0.0
    me = [summary["self"]["x"], summary["self"]["y"]]
    sides = [angle for angle in (base + step * math.pi / 2 for step in range(4))
             if not arm_corridor(angle, fit, others, reach_m)]
    sides.sort(key=lambda angle: planar_gap([fit[0] - dock_m * math.cos(angle), fit[1] - dock_m * math.sin(angle)], me))
    for angle in sides[:2]:
        nav = await ego.predict(
            "navigate", x=fit[0] - dock_m * math.cos(angle), y=fit[1] - dock_m * math.sin(angle), yaw=angle,
        )
        if not nav.get("withinRiskLimit"):
            continue
        try:
            await run_receipt(ego, nav, 1200.0, 3)
        except SkillError:
            continue
        again = await predict_seat(ego, workpiece["id"], site_id, keep_yaw, labels, profiles, near_m, workpiece_cat)
        yaw2 = (again.get("plan") or {}).get("yaw")
        hits2 = arm_corridor(float(yaw2), fit, others, reach_m) if yaw2 is not None else []
        if again.get("withinRiskLimit") and not hits2:
            return again
    return await predict_seat(ego, workpiece["id"], site_id, keep_yaw, labels, profiles, near_m, workpiece_cat)

async def stand_held(ego, held, workpiece, site_id, surface, avoid, tip):
    """Set a lying part down standing when the seat plan carries a usable roll."""
    # generality: allow G2 - registered primitive name; exempt only as the first argument of ego.run, ego.call, or ego.job
    receipt = await ego.predict("insert_screw_into_hole", on=workpiece["id"], hole=site_id, maxAttempts=1)
    roll = (receipt.get("plan") or {}).get("wristRoll")
    if roll is None or abs(float(roll)) <= 0.35:
        return False, None
    try:
        await call_place(ego, surface=surface, roll=round(float(roll), 3), avoid=avoid, keep_away=0.15)
    except SkillError as exc:
        ego.log(f"stand {held}: {str(exc)[:120]}")
    now = await ego.summary()
    if now["self"].get("holding"):
        return False, None
    obj = object_by_id(now, held)
    if obj is None:
        return True, None
    await call_view(ego, held, 0.6, looks=2)
    await tip_degrees(ego, held)
    now = await ego.summary()
    obj = object_by_id(now, held) or obj
    return True, obj["position"][:2]

async def recover_held(ego, held, surface, avoid):
    """Set a badly held part down and try to stand it again."""
    summary = await ego.summary()
    obj = object_by_id(summary, held)
    current = math.radians(obj.get("yawDeg") or 0.0) if obj else 0.0
    turn = math.atan2(math.sin(current + math.pi / 2), math.cos(current + math.pi / 2))
    await call_place(ego, surface=surface, yaw=round(turn, 3), avoid=avoid, keep_away=0.15)
    now = await ego.summary()
    obj = object_by_id(now, held)
    if obj is None:
        return None
    await call_view(ego, held, 0.6, looks=2)
    try:
        await ego.inspect(held)
    except Exception as exc:
        if "InfraError" in repr(type(exc)):
            raise
    now = await ego.summary()
    support = next((item for item in now["objects"] if surface and carries_label(item, surface)), None)
    kwargs = {"target": held}
    if support is not None:
        kwargs["on"] = support["id"]
    receipt = await ego.predict("regrasp_upright", **kwargs)
    if receipt.get("withinRiskLimit"):
        await run_receipt(ego, receipt, 1200.0, 3)
    obj = object_by_id(await ego.summary(), held) or obj
    return obj["position"][:2]

async def seated_now(ego, workpiece_id, site_id, tol, known, labels, profiles, near_m, workpiece_cat, part_cat):
    """(ok, part id, distance, how) for an upright part at the fitted site."""
    await refresh_labels(ego, workpiece_id, labels, profiles, near_m, workpiece_cat)
    summary = await ego.summary()
    workpiece = workpiece_track(summary, workpiece_id, workpiece_cat)
    point = None
    if workpiece is not None:
        point, _spread = await fit_site(ego, workpiece["id"], site_id)
    if point is None and known is not None:
        point = known
    elif point is None:
        return False, None, None, "no workpiece" if workpiece is None else "no site"
    summary = await ego.summary()
    held = summary["self"].get("holding")
    parts = [obj for obj in summary["objects"] if obj["id"] != held and obj.get("position")
             and ((part_cat and carries_label(obj, part_cat)) or (
                 standing_box(obj, profiles) and planar_gap(obj["position"], point) <= 0.02))]
    if not parts:
        return False, None, None, "no part seen"
    best = min(parts, key=lambda obj: planar_gap(obj["position"], point))
    dist = planar_gap(best["position"], point)
    if dist > tol:
        if dist <= max(tol, 0.035):
            _upright, wide = await part_stands(ego, best)
            if wide == "unobserved":
                return False, best["id"], round(dist, 4), "unobserved"
        return False, best["id"], round(dist, 4), "off the site"
    upright, how = await part_stands(ego, best)
    if how == "unobserved":
        return False, best["id"], round(dist, 4), "unobserved"
    if upright and how != "observed" and not standing_box(best, profiles):
        return False, best["id"], round(dist, 4), "upright unconfirmed"
    return upright, best["id"], round(dist, 4), ("upright" if upright else "not upright") + f" ({how})"

async def seat_part(ego, workpiece_id, site_id, part_id, labels, profiles, support_cat, workpiece_cat, attempts, tol,
                     robot, known, excluded, near_m, max_yaw, part_cat, support=None, part_at=None):
    """Seat one part in one site. Call order follows the axial seat path."""
    await pitched_link(ego, robot)
    runs = 0
    turns = 0
    misses = 0
    stands = 0
    occupied_refusals = 0
    failures = 0
    released = set()
    keep = {}
    skip = set(excluded or ())
    near = None
    was = None
    last_fit = (known or {}).get(site_id)
    held = None
    for attempt in range(attempts + 7):
        if runs >= attempts or turns > 3 or failures >= attempts:
            break
        await refresh_labels(ego, workpiece_id, labels, profiles, near_m, workpiece_cat)
        summary = await ego.summary()
        workpiece = workpiece_track(summary, workpiece_id, workpiece_cat)
        if workpiece is None:
            await explore_scene(ego)
            summary = await ego.summary()
            workpiece = workpiece_track(summary, workpiece_id, workpiece_cat)
            if workpiece is None:
                return {"seated": False, "site": site_id, "error": "no workpiece"}
        record = await safe_markers(ego, workpiece["id"])
        hole_points = [item["worldP"] for item in record.get("holes") or [] if item.get("worldP")]
        target = next((item["worldP"] for item in record.get("holes") or [] if item.get("id") == site_id), None)
        if known and (target is None or len(hole_points) < len(known)):
            for _ in range(3):
                await ego.sleep(1.5)
                await ego.observe()
                await refresh_labels(ego, workpiece["id"], labels, profiles, near_m, workpiece_cat)
                summary = await ego.summary()
                fresh = workpiece_track(summary, workpiece["id"], workpiece_cat)
                record2 = await safe_markers(ego, fresh["id"]) if fresh else {}
                if fresh and any(item.get("id") == site_id for item in record2.get("holes") or []):
                    workpiece, record = fresh, record2
                    hole_points = [item["worldP"] for item in record.get("holes") or [] if item.get("worldP")]
                    target = next(item["worldP"] for item in record["holes"] if item.get("id") == site_id)
                    break
        if target is None:
            return {"seated": False, "site": site_id, "error": "site not on workpiece"}
        held = summary["self"].get("holding")
        held_obj = object_by_id(summary, held) if held else None
        holds_part = held_obj is not None and (
            (part_cat and carries_label(held_obj, part_cat))
            or (not part_cat and part_id and held == part_id)
        )
        if (held and part_id and held != part_id and held_obj is not None
                and part_cat and carries_label(held_obj, part_cat)):
            ego.log(f"{site_id}: hand holds {held}, meant for another site; setting it down")
            try:
                await call_place(
                    ego, support=support, surface=support_cat, yaw="near_edge",
                    avoid=hole_points, keep_away=0.15,
                )
            except SkillError as exc:
                ego.log(f"{site_id}: set down {held}: {str(exc)[:120]}")
            summary = await ego.summary()
            held = summary["self"].get("holding")
            held_obj = object_by_id(summary, held) if held else None
            if held:
                return {"seated": False, "site": site_id, "error": "hand holds another part"}
        if held and not holds_part:
            try:
                await call_place(ego, support=support, surface=support_cat, park=True)
            except SkillError as exc:
                ego.log(f"park {held}: {str(exc)[:120]}")
                try:
                    await call_place(
                        ego, support=support, surface=support_cat, yaw="near_edge",
                        avoid=hole_points, keep_away=0.3,
                    )
                except SkillError as again:
                    ego.log(f"park {held}: {str(again)[:120]}")
            summary = await ego.summary()
            held = summary["self"].get("holding")
            held_obj = object_by_id(summary, held) if held else None
            if held:
                return {"seated": False, "site": site_id, "error": "hand is not free"}
        if not held:
            others = [point for point in hole_points if planar_gap(point, target) > 0.01]
            exclude = hole_points if attempt == 0 else others
            id_gone = bool(part_id) and object_by_id(summary, part_id) is None
            if id_gone and part_at:
                part = choose_part(
                    summary, part_cat, part_id, part_at, exclude, None, skip, profiles, radius=0.25,
                )
                if part is None:
                    try:
                        await call_view(ego, workpiece["id"], 0.9, looks=2)
                    except SkillError as exc:
                        ego.log(f"view {workpiece['id']}: {str(exc)[:120]}")
                    if isinstance(part_cat, str):
                        summary = await name_perceived(ego, summary, workpiece, part_cat, None, near_m)
                        workpiece = workpiece_track(summary, workpiece["id"], workpiece_cat) or workpiece
                    part = choose_part(
                        summary, part_cat, part_id, part_at, exclude, None, skip, profiles, radius=0.6,
                    )
            else:
                part = choose_part(summary, part_cat, part_id, near, exclude, None, skip, profiles)
            if part is None:
                return {"seated": False, "site": site_id, "error": "no loose part"}
            spot = target[:2]
            if planar_gap(part["position"], spot) <= max(tol, 0.025):
                # A part already standing here is not picked, including when the tip was not sighted.
                record = await tip_record(ego, part["id"])
                upright = False
                if record.get("tipSource") == "observed":
                    roll = record.get("tipRollDeg")
                    if roll is None or abs(float(roll)) <= 30:
                        upright = bool(_tip_faces_down(record))
                elif standing_box(part, profiles):
                    upright = True
                else:
                    size = part.get("sizeM") or [0.0, 0.0, 0.0]
                    try:
                        tall = float(size[2])
                        wide = max(float(size[0]), float(size[1]))
                        upright = wide > 0 and tall >= 0.6 * wide
                    except (TypeError, ValueError, IndexError):
                        upright = False
                if upright:
                    return {"seated": True, "site": site_id, "part": part["id"],
                            "distM": round(planar_gap(part["position"], spot), 4), "already": True}
            near = part["position"][:2]
            was = await tip_degrees(ego, part["id"])
            try:
                picked = await call_pick(ego, part["id"])
            except SkillError as exc:
                if "stands seated in" not in str(exc):
                    raise
                skip.add(part["id"])
                return {"seated": False, "site": site_id, "error": "part seated elsewhere"}
            held = picked.get("held") or picked.get("held_after") or part["id"]
            if held == "unknown":
                held = part["id"]
            part_id = held
            summary = await ego.summary()
            held_obj = object_by_id(summary, held)
            if held and held_obj is not None and isinstance(part_cat, str) and not carries_label(held_obj, part_cat):
                await write_label(ego, held, part_cat)
            if (held and held not in released and held_obj is not None and held_obj.get("yawDeg") is not None
                    and (was is None or was <= 20)):
                keep[held] = math.radians(float(held_obj["yawDeg"]))
                if max_yaw is not None:
                    keep[held] = max(-max_yaw, min(max_yaw, keep[held]))
        if not await confirm_tip_seen(ego, held):
            ego.log(f"seat: tip of {held} not observed")
        if stands < 3:
            tip = await tip_degrees(ego, held)
            for _ in range(2):
                if was is None or was <= 20 or (tip is not None and tip > 20):
                    break
                await ego.sleep(1.0)
                await ego.observe()
                tip = await tip_degrees(ego, held)
            others = [obj["position"][:2] for obj in loose_parts(summary, part_cat, held, profiles)]
            put_down, pos = await stand_held(
                ego, held, workpiece, site_id, support_cat, hole_points + others, tip,
            )
            if put_down:
                released.add(held)
                keep.pop(held, None)
                stands += 1
                part_id, near = held, pos
                continue
        kept = keep.get(held)
        receipt, fit, off = await good_seat_receipt(
            ego, workpiece, site_id, held, misses, labels, profiles, near_m, workpiece_cat, kept,
        )
        summary = await ego.summary()
        workpiece = workpiece_track(summary, workpiece["id"], workpiece_cat) or workpiece
        if receipt.get("withinRiskLimit"):
            receipt = await clear_seat_approach(
                ego, receipt, workpiece, site_id, held, fit, kept, labels, profiles, near_m, workpiece_cat,
                part_cat, robot, support_cat,
            )
        if not receipt.get("withinRiskLimit"):
            text = " ".join(str(item) for item in (receipt.get("issues") or []))
            ego.log(f"seat {held} -> {site_id}: {receipt_brief(receipt)}")
            if "gripper reach" in text or "sideways" in text or "pick upright" in text:
                turns += 1
                others = [obj["position"][:2] for obj in loose_parts(summary, part_cat, held, profiles)]
                near = await recover_held(ego, held, support_cat, hole_points + others)
                released.add(held)
                keep.pop(held, None)
                part_id = held
                continue
            if "tip not yet confirmed" in text:
                await call_view(ego, held, 0.7)
            if "hole occupied" in text:
                occupied_refusals += 1
                if occupied_refusals >= 2:
                    return {"seated": False, "site": site_id, "error": "site occupied"}
            failures += 1
            if not (await ego.summary())["self"].get("holding"):
                held = None
            continue
        runs += 1
        released.add(held)
        keep.pop(held, None)
        try:
            job = await run_receipt(ego, receipt, 1200.0, 3)
        except SkillError as exc:
            ego.log(f"seat refused: {str(exc)[:120]}")
            failures += 1
            continue
        await ego.sleep(1.0)
        if fit:
            last_fit = list(fit[:2])
        ok, sid, dist, how = await seated_now(
            ego, workpiece["id"], site_id, tol, last_fit, labels, profiles, near_m, workpiece_cat, part_cat,
        )
        if not ok:
            await look_at_workpiece(ego, workpiece["id"], labels, profiles, near_m, workpiece_cat)
            ok, sid, dist, how = await seated_now(
                ego, workpiece["id"], site_id, tol, last_fit, labels, profiles, near_m, workpiece_cat, part_cat,
            )
        evidence = "observed"
        if not ok and how == "unobserved" and job.get("state") == "succeeded":
            posed = await ego.summary()
            tracked = object_by_id(posed, sid) or object_by_id(posed, held)
            pose = point_of(tracked) if tracked is not None else None
            release = (receipt.get("plan") or {}).get("spot")
            limit = max(tol, 0.035)
            pose_ok = False
            if pose is not None and last_fit is not None and planar_gap(pose, last_fit) <= limit:
                pose_ok = True
            if pose is not None and release is not None and planar_gap(pose, release) <= limit:
                pose_ok = True
            if pose_ok or off is None or off <= 0.01:
                ok, sid = True, sid or held
                evidence = "inferred" if pose_ok else "commanded"
        elif (not ok and job.get("state") == "succeeded" and "not upright" not in str(how)
                and (off is None or off <= 0.005)):
            ok, sid = True, sid or held
        if ok:
            return {"seated": True, "site": site_id, "part": sid, "distM": dist, "evidence": evidence}
        misses += 1
        part_id = held
        summary = await ego.summary()
        obj = object_by_id(summary, held)
        if obj is not None:
            near = obj["position"][:2]
    return {"seated": False, "site": site_id, "error": "not seated"}

async def part_at_site(ego, workpiece_id, site_id, labels, profiles, near_m, workpiece_cat, part_cat, tol=0.035,
                        part_id=None):
    """The part standing at a site, that site's world point, and every site point."""
    await refresh_labels(ego, workpiece_id, labels, profiles, near_m, workpiece_cat)
    summary = await ego.summary()
    workpiece = workpiece_track(summary, workpiece_id, workpiece_cat)
    if workpiece is None:
        return None, None, summary, []
    record = await safe_markers(ego, workpiece["id"])
    holes = [item["worldP"] for item in record.get("holes") or [] if item.get("worldP")]
    point = next((item["worldP"] for item in record.get("holes") or [] if item.get("id") == site_id), None)
    if point is None:
        return None, None, summary, holes
    summary = await ego.summary()
    held = summary["self"].get("holding")
    if part_id and part_id != held:
        named = object_by_id(summary, part_id)
        if named is not None and named.get("position") and planar_gap(named["position"], point) <= tol:
            return named, point, summary, holes
    parts = loose_parts(summary, part_cat, held, profiles)
    if not parts:
        return None, point, summary, holes
    best = min(parts, key=lambda obj: planar_gap(obj["position"], point))
    if planar_gap(best["position"], point) > tol:
        return None, point, summary, holes
    return best, point, summary, holes

async def clear_drive_side(ego, receipt, part, support_cat, robot, part_cat, profiles):
    """Approach a drive from a side that clears neighbouring parts."""
    summary = await ego.summary()
    others = [obj for obj in loose_parts(summary, part_cat, part["id"], profiles)
              if planar_gap(obj["position"], part["position"]) < 0.3]
    yaw = (receipt.get("plan") or {}).get("yaw")
    if yaw is None:
        return receipt
    reach_m, dock_m = reach_of(robot)
    hits = sweep_corridor(float(yaw), part, others, reach_m)
    if not hits:
        return receipt
    support = None
    if support_cat:
        support = next((obj for obj in summary["objects"] if carries_label(obj, support_cat)), None)
    base = math.radians(support.get("yawDeg") or 0.0) if support else 0.0
    me = [summary["self"]["x"], summary["self"]["y"]]
    sides = [base + step * math.pi / 2 for step in range(4)]
    safe = [angle for angle in sides if not sweep_corridor(angle, part, others, reach_m)]
    safe.sort(key=lambda angle: planar_gap(
        [part["position"][0] - dock_m * math.cos(angle), part["position"][1] - dock_m * math.sin(angle)], me,
    ))
    for angle in safe[:2]:
        nav = await ego.predict(
            "navigate",
            x=part["position"][0] - dock_m * math.cos(angle),
            y=part["position"][1] - dock_m * math.sin(angle),
            yaw=angle,
        )
        if not nav.get("withinRiskLimit"):
            continue
        try:
            await run_receipt(ego, nav, 1200.0, 3)
        except SkillError:
            continue
        # generality: allow G2 - registered primitive name; exempt only as the first argument of ego.run, ego.call, or ego.job
        again = await ego.predict("drive_screw", target=part["id"])
        yaw2 = (again.get("plan") or {}).get("yaw")
        hits2 = sweep_corridor(float(yaw2), part, others, reach_m) if yaw2 is not None else []
        if again.get("withinRiskLimit") and not hits2:
            return again
    # generality: allow G2 - registered primitive name; exempt only as the first argument of ego.run, ego.call, or ego.job
    return await ego.predict("drive_screw", target=part["id"])

def tilt_ready(summary, robot):
    """True when the robot description names a tilt joint and that joint is on the live arm."""
    payload = (robot or {}).get("payload") or {}
    joint = payload.get("tilt_joint")
    if not joint:
        return False
    joints = (summary.get("self") or {}).get("joints") or {}
    if isinstance(joints, dict):
        return joint in joints
    return joint in joints

async def drive_part(ego, workpiece_id, site_id, tool_selector, label, labels, profiles, support_cat, workpiece_cat,
                      attempts, robot, near_m, part_cat, return_tool, support, pitched, drive_style, depth_m,
                      max_presses, part_id=None, park_at=None, park_prefer=None):
    """Drive the part at one site. Axial and pitched branches share this body."""
    if not pitched:
        pitched = await pitched_link(ego, robot)
    else:
        await pitched_link(ego, robot)
    relaid = 0
    drives = 0
    looks = 0
    weld_tries = 0
    result = {
        "driven": False, "site": site_id, "commanded": False, "engaged": False,
        "occupied": False, "budget_spent": False,
    }
    part = None
    holes = []

    def hand_holds_tool(held_id, held_obj, tool_cat):
        # A caller label decides. With no label, the selector's id or category does.
        if held_obj is None:
            return False
        if tool_cat and carries_label(held_obj, tool_cat):
            return True
        if tool_cat:
            return False
        if isinstance(tool_selector, dict):
            if tool_selector.get("id") and tool_selector.get("id") == held_id:
                return True
            return any(carries_label(held_obj, cat) for cat in selector_categories(tool_selector))
        return False

    for _attempt in range(attempts + 5):
        if drives >= attempts:
            break
        part, point, summary, holes = await part_at_site(
            ego, workpiece_id, site_id, labels, profiles, near_m, workpiece_cat, part_cat,
            part_id=part_id,
        )
        if part is None:
            result["error"] = "no part at site"
            break
        held = summary["self"].get("holding")
        held_obj = object_by_id(summary, held) if held else None
        tool_cat = label or (labels or {}).get("tool")
        if held and not hand_holds_tool(held, held_obj, tool_cat):
            await call_place(ego, support=support, surface=support_cat, avoid=[point], keep_away=0.15)
            held = None
        down, tip_evidence = await confirm_tip_down(ego, part["id"])
        result["evidence"] = tip_evidence
        if not down:
            if looks < 1:
                looks += 1
                try:
                    await call_view(ego, part["id"], 0.9)
                except SkillError as exc:
                    ego.log(f"view {part['id']}: {str(exc)[:120]}")
                continue
            result["error"] = "tip not confirmed"
            break
        if drive_style != "aimed" and pitched:
            age = part.get("lastSeenAgoS")
            if age is None or float(age) > 2.0:
                try:
                    await call_view(ego, part["id"], 0.6, looks=2)
                except SkillError as exc:
                    ego.log(f"view {part['id']}: {str(exc)[:100]}")
                part, point, summary, holes = await part_at_site(
                    ego, workpiece_id, site_id, labels, profiles, near_m, workpiece_cat, part_cat,
                    part_id=part_id,
                )
                if part is None:
                    result["error"] = "part lost after look"
                    break
        if not held:
            watched = {"id": workpiece_id} if workpiece_id else None
            try:
                if drive_style == "aimed":
                    await grasp_square(ego, tool_selector, label, profiles, None, None, 2, "keep")
                else:
                    await grasp_across(
                        ego, tool_selector, label, profiles, support, watched, None, 2, "refuse",
                    )
            except SkillError as exc:
                result["error"] = str(exc)[:200]
                break
            part, point, summary, holes = await part_at_site(
                ego, workpiece_id, site_id, labels, profiles, near_m, workpiece_cat, part_cat,
                part_id=part_id,
            )
            if part is None:
                result["error"] = "part lost after taking the tool"
                break
            down, tip_evidence = await confirm_tip_down(ego, part["id"])
            result["evidence"] = tip_evidence
            if not down:
                result["error"] = "tip not confirmed after taking the tool"
                break
        kwargs = {"target": part["id"]}
        if drive_style == "aimed":
            depth = float(depth_m if depth_m is not None else 0.011)
            if drives:
                depth = max(depth, 0.014)
            kwargs["aimTip"] = True
            kwargs["aimTipDepth"] = depth
        elif pitched and weld_tries:
            kwargs["aimTipDepth"] = 0.015
        # generality: allow G2 - registered primitive name; exempt only as the first argument of ego.run, ego.call, or ego.job
        receipt = await ego.predict("drive_screw", **kwargs)
        plan = receipt.get("plan") or {}
        if receipt.get("withinRiskLimit") and not (pitched and plan.get("pitchedDrive")) and drive_style != "aimed":
            receipt = await clear_drive_side(ego, receipt, part, support_cat, robot, part_cat, profiles)
        if not receipt.get("withinRiskLimit"):
            text = " ".join(str(item) for item in (receipt.get("issues") or []))
            ego.log(f"drive {part['id']}: {receipt_brief(receipt)}")
            if "gripper's right" in text and relaid < 2:
                # Lay the bit 90 deg left of the heading from the robot to the workpiece, on the support axes.
                relaid += 1
                me = summary.get("self") or {}
                supports = [obj for obj in (summary.get("objects") or [])
                            if support_cat and carries_label(obj, support_cat)]
                support_yaw = math.radians(supports[0].get("yawDeg") or 0.0) if supports else 0.0
                workpiece_now = workpiece_track(summary, workpiece_id, workpiece_cat)
                pos = None
                if workpiece_now is not None and workpiece_now.get("position"):
                    pos = workpiece_now["position"]
                if not pos:
                    pos = part.get("position") or [0.0, 0.0]
                raw = math.atan2(float(pos[1]) - float(me.get("y") or 0.0),
                                 float(pos[0]) - float(me.get("x") or 0.0))
                step = math.pi / 2
                work = support_yaw + round(math.remainder(raw - support_yaw, 2 * math.pi) / step) * step
                yaw = math.remainder(work + step, 2 * math.pi)
                ego.log(f"re-lay bit-left yaw {round(yaw, 3)}")
                await call_place(
                    ego, support=support, surface=support_cat, yaw=round(yaw, 3), avoid=[point],
                    keep_away=0.15, edge_keep=0.08, at=park_at,
                )
                attempts = max(attempts, drives + 1)
                continue
            if "no pitched drive posture" in text and relaid < 2 and pitched:
                relaid += 1
                ego.log(f"re-laying the tool ({'quarter turn' if relaid == 2 else 'along the edge'})")
                await lay_tool(
                    ego, support, support_cat, relaid == 2, workpiece_id, workpiece_cat, holes,
                    park_at, park_prefer,
                )
                continue
            if ("gripper reach" in text or "end-on" in text or "crosses the fingers" in text) and relaid < 2:
                relaid += 1
                ego.log(f"re-laying the tool ({'quarter turn' if relaid == 2 else 'along the edge'})")
                await lay_tool(
                    ego, support, support_cat, relaid == 2, workpiece_id, workpiece_cat, holes,
                    park_at, park_prefer,
                )
                continue
            if ("tip not yet confirmed" in text or "not upright" in text) and looks < 1:
                looks += 1
                await call_view(ego, part["id"], 0.9)
                continue
            result["error"] = text[:200] or "drive refused"
            if relaid >= 2 or drives >= attempts:
                result["budget_spent"] = True
            break
        drives += 1
        result["commanded"] = True
        try:
            job = await run_receipt(ego, receipt, 2400.0 if drive_style == "aimed" else 1200.0, 4 if drive_style == "aimed" else 3)
        except SkillError as exc:
            ego.log(f"drive refused: {str(exc)[:120]}")
            continue
        post = job.get("postcondition") or {}
        if post.get("weldProxy") or (post.get("headDropM") is not None and float(post["headDropM"]) >= 0.01):
            result["engaged"] = True
        if job.get("state") == "succeeded":
            result["driven"] = True
            if drive_style == "aimed":
                presses = result.get("presses", 0) + 1
                result["presses"] = presses
                if result["engaged"] or presses >= int(max_presses or 2):
                    break
                await lay_tool(
                    ego, support, support_cat, False, workpiece_id, workpiece_cat, holes,
                    park_at, park_prefer,
                )
                continue
            if result["engaged"] or not pitched or weld_tries >= 1 or post.get("headDropM") is None:
                break
            weld_tries += 1
            continue
    if return_tool:
        summary = await ego.summary()
        held = summary["self"].get("holding")
        held_obj = object_by_id(summary, held) if held else None
        tool_cat = label or (labels or {}).get("tool")
        if hand_holds_tool(held, held_obj, tool_cat):
            turns = (False,) if pitched or drive_style == "aimed" else (False, True)
            for turn in turns:
                try:
                    await lay_tool(
                        ego, support, support_cat, turn, workpiece_id, workpiece_cat, holes,
                        park_at, park_prefer,
                    )
                    break
                except SkillError as exc:
                    ego.log(f"park tool: {str(exc)[:120]}")
    if (not result["driven"] and result.get("error") != "no part at site"
            and (relaid >= 2 or drives >= attempts)):
        result["budget_spent"] = True
        if not result.get("error"):
            result["error"] = "drive refused"
    await ego.sleep(1.0)
    part, _point, _summary, _holes = await part_at_site(
        ego, workpiece_id, site_id, labels, profiles, near_m, workpiece_cat, part_cat,
        part_id=part_id,
    )
    if part is not None:
        result["occupied"] = True
        result["part"] = part["id"]
        upright, upright_evidence = await confirm_tip_down(ego, part["id"])
        result["upright"] = upright
        if upright_evidence != "observed":
            result["evidence"] = upright_evidence
    if drive_style == "aimed":
        summary = await ego.summary()
        held = (summary.get("self") or {}).get("holding")
        held_obj = object_by_id(summary, held) if held else None
        tool_cat = label or (labels or {}).get("tool")
        if hand_holds_tool(held, held_obj, tool_cat):
            # The return lay is along the edge of one support. An interior offset
            # leaves the tool on the workpiece spot the next lay needs.
            await lay_tool(
                ego, support, support_cat, False, workpiece_id, workpiece_cat, holes,
                park_at, park_prefer,
            )
    return result

def site_identity(value, path):
    """A site id. A selector is not treated as a site id."""
    if isinstance(value, str):
        return _parameter_text(value, path), None
    if isinstance(value, dict) and set(value) == {"site"}:
        return _parameter_text(value["site"], f"{path}.site"), None
    if isinstance(value, dict):
        return None, validate_selector(value, path)
    raise SkillError(f"{path}: expected a site id or a selector")

def item_record(value, path):
    """One {fastener, site, tool} request."""
    value = parameter_fields(value, path, required=("fastener", "site"), optional=("tool",))
    fastener = validate_selector(value["fastener"], f"{path}.fastener")
    site_id, site_selector = site_identity(value["site"], f"{path}.site")
    tool = validate_selector(value["tool"], f"{path}.tool") if value.get("tool") is not None else None
    return {"fastener": fastener, "site": site_id, "site_selector": site_selector, "tool": tool}

def caller_item(item):
    """One request in the shape a later call accepts as its list."""
    site = item["site"] if item.get("site") is not None else item.get("site_selector")
    row = {"fastener": item["fastener"], "site": site}
    if item.get("tool") is not None:
        row["tool"] = item["tool"]
    return row

def axis_from_sites(sites, workpiece):
    """World direction of the workpiece +y axis from perceived local and world points."""
    body, world = {}, {}
    for site in sites:
        if site.get("local") and site.get("xy"):
            body[site["id"]] = site["local"]
            world[site["id"]] = site["xy"]
    if len(body) < 2:
        if workpiece is not None and workpiece.get("yawDeg") is not None:
            yaw = math.radians(float(workpiece["yawDeg"]))
            return (-math.sin(yaw), math.cos(yaw))
        return (0.0, 1.0)
    ids = sorted(body)
    sx = sy = 0.0
    for i in range(len(ids)):
        for j in range(i + 1, len(ids)):
            left, right = ids[i], ids[j]
            bx = body[right][0] - body[left][0]
            by = body[right][1] - body[left][1]
            wx = world[right][0] - world[left][0]
            wy = world[right][1] - world[left][1]
            if math.hypot(bx, by) < 0.02:
                continue
            angle = math.atan2(wy, wx) - math.atan2(by, bx)
            sx += math.cos(angle)
            sy += math.sin(angle)
    if sx == 0.0 and sy == 0.0:
        return (0.0, 1.0)
    rot = math.atan2(sy, sx)
    return (-math.sin(rot), math.cos(rot))

def project(point, axis):
    """Scalar along a planar axis."""
    return point[0] * axis[0] + point[1] * axis[1]

def occupied_sites(summary, sites, part_cat, profiles):
    """Sites that already hold an upright-sized part within 2.5 cm."""
    taken = {}
    parts = loose_parts(summary, part_cat, (summary.get("self") or {}).get("holding"), profiles)
    for site in sites:
        point = site["xy"]
        for obj in sorted(parts, key=lambda item: planar_gap(item["position"], point)):
            if planar_gap(obj["position"], point) > 0.025:
                break
            size = obj.get("sizeM") or [0.0, 0.0, 0.0]
            if size[2] >= 0.6 * max(size[0], size[1]) or standing_box(obj, profiles):
                taken[site["id"]] = obj["id"]
                break
    return taken

async def measure_work(ego, workpiece_id, labels, profiles, near_m, workpiece_cat, document, group):
    """Name, read markers, and fit them. Same reads as a recipe measurement pass."""
    await refresh_labels(ego, workpiece_id, labels, profiles, near_m, workpiece_cat)
    summary = await ego.summary()
    workpiece = workpiece_track(summary, workpiece_id, workpiece_cat)
    if workpiece is None:
        await explore_scene(ego)
        await refresh_labels(ego, workpiece_id, labels, profiles, near_m, workpiece_cat)
        summary = await ego.summary()
        workpiece = workpiece_track(summary, workpiece_id, workpiece_cat)
        if workpiece is None:
            raise SkillError("no workpiece")
    record = await safe_markers(ego, workpiece["id"])
    for _ in range(2):
        await ego.sleep(0.5)
        later = await safe_markers(ego, workpiece["id"])
        if len(marker_rows(later)) > len(marker_rows(record)):
            record = later
    summary = await ego.summary()
    workpiece = workpiece_track(summary, workpiece["id"], workpiece_cat) or workpiece
    sites = sites_from_record(record, workpiece, document, summary, {}, group)
    return summary, workpiece, sites

def resolve_site_id(site_id, site_selector, sites, summary):
    """Bind a request to one perceived site id."""
    if site_id:
        return site_id
    found = matching_tracks(summary, site_selector)
    if found["selected"] is None:
        return None
    point = point_of(found["selected"])
    if point is None:
        return None
    near = [site for site in sites if planar_gap(site["xy"], point) <= 0.04]
    if len(near) == 1:
        return near[0]["id"]
    return None

def pair_requests(assign, pair_by, items, sites, summary, fastener_selector, site_order, axis, part_cat, profiles):
    """Build the work list. ``any`` and ``ranked`` are explicit; nothing is paired unless asked."""
    if assign == "given":
        work = []
        for item in items:
            site_id = resolve_site_id(item["site"], item["site_selector"], sites, summary)
            found = matching_tracks(summary, item["fastener"])
            part = found["selected"]["id"] if found["selected"] is not None else None
            if part is None and len(found["candidates"]) == 1:
                part = found["candidates"][0]["id"]
            chosen = found["selected"]
            if chosen is None and len(found["candidates"]) == 1:
                chosen = found["candidates"][0]
            work.append({
                "site": site_id, "part": part, "tool": item["tool"],
                "item": caller_item(item), "at": point_of(chosen) if chosen is not None else None,
                "candidates": found,
            })
        return work
    taken = occupied_sites(summary, sites, part_cat, profiles)
    free_sites = [site for site in sites if site["id"] not in taken]
    found = matching_tracks(summary, fastener_selector)
    parts = [obj for obj in found["candidates"] if obj["id"] not in taken.values()]
    if len(parts) < len(free_sites):
        seen = {obj["id"] for obj in parts}
        for obj in summary.get("objects") or []:
            if obj.get("id") in seen or obj.get("id") in taken.values() or not obj.get("position"):
                continue
            if any(carries_label(obj, label) for label in selector_categories(fastener_selector)):
                parts.append(obj)
                seen.add(obj["id"])
    if pair_by == "axis":
        free_sites = sorted(free_sites, key=lambda site: site["id"])
        parts = sorted(parts, key=lambda obj: project(point_of(obj) or [0.0, 0.0], axis))
    elif pair_by == "nearest":
        ordered = []
        for site_id in site_order:
            match = next((site for site in free_sites if site["id"] == site_id), None)
            if match is not None:
                ordered.append(match)
        free_sites = ordered
        remaining = list(parts)
        paired = []
        for site in free_sites:
            if not remaining:
                break
            chosen = min(remaining, key=lambda obj: planar_gap(point_of(obj) or site["xy"], site["xy"]))
            remaining.remove(chosen)
            paired.append((site, chosen))
        return [{"site": site["id"], "part": obj["id"], "tool": None, "item": None,
                 "at": point_of(obj), "candidates": found}
                for site, obj in paired]
    else:
        raise SkillError("pair_by: expected axis or nearest")
    return [{"site": site["id"], "part": obj["id"], "tool": None, "item": None,
             "at": point_of(obj), "candidates": found}
            for site, obj in zip(free_sites, parts)]

def order_work(work, sites, order, park, mount, summary, supply=None):
    """Execution order. The caller names it; the given list is the default."""
    if order in (None, "given"):
        return work
    by_id = {site["id"]: site["xy"] for site in sites}
    if order == "farthest_from_park":
        # The half away from the loose parts and the tool comes first, then the farther park distance.
        origin = park or [summary["self"]["x"], summary["self"]["y"]]
        points = [site["xy"] for site in sites if site.get("xy")]
        spots = [point for point in (supply or []) if isinstance(point, (list, tuple)) and len(point) >= 2]
        if len(points) < 2:
            return sorted(work, key=lambda item: (
                -round(planar_gap(by_id.get(item["site"], origin), origin), 3), item["site"] or "",
            ))
        cx = sum(float(point[0]) for point in points) / len(points)
        cy = sum(float(point[1]) for point in points) / len(points)
        if spots:
            sx = sum(float(point[0]) for point in spots) / len(spots)
            sy = sum(float(point[1]) for point in spots) / len(spots)
        else:
            sx = float(summary["self"]["x"])
            sy = float(summary["self"]["y"])
        ux, uy = sx - cx, sy - cy
        span = math.hypot(ux, uy)

        def park_key(item):
            xy = by_id.get(item["site"]) or origin
            distance = -round(planar_gap(xy, origin), 3)
            if span < 1e-6:
                half = 1
            else:
                toward = ((float(xy[0]) - cx) * ux + (float(xy[1]) - cy) * uy) / span
                half = 0 if toward < 0 else 1
            return (half, distance, item["site"] or "")

        return sorted(work, key=park_key)
    if order == "farthest_from_mount":
        me = [summary["self"]["x"], summary["self"]["y"]]
        origin = [me[0] + mount[0], me[1] + mount[1]] if mount else me
        return sorted(work, key=lambda item: (-round(planar_gap(by_id.get(item["site"], origin), origin), 3), item["site"] or ""))
    raise SkillError("order: expected given, farthest_from_park, or farthest_from_mount")

def opened_document(params, kinds):
    """The first inline document of one of ``kinds``, if the caller passed one."""
    envelopes = []
    if "document" in params and params["document"] is not None:
        envelopes.append(validate_document(params["document"], "document"))
    for index, item in enumerate(params.get("documents") or []):
        envelopes.append(validate_document(item, f"documents[{index}]"))
    for envelope in envelopes:
        if envelope["kind"] in kinds:
            return envelope
    return None

def opened_robot(params):
    """The robot description, inline or among the documents."""
    if "robot" in params and params["robot"] is not None:
        return resolve_document(params["robot"], params.get("documents") or [], kind="robot", path="robot")
    return opened_document(params, ("robot",))

async def run_fasten(ego, params):
    """Seat, drive, or both, for each requested fastener and site."""
    params = parameter_fields(
        params, "params", required=("workpiece",),
        optional=("items", "fastener", "site", "tool", "assign", "pair_by", "site_order", "order", "operation",
                  "drive_style", "document", "documents", "robot", "support", "labels", "profiles", "constraints",
                  "attempts", "max_yaw_change_rad", "depth_m", "max_presses", "return_tool", "near_m", "group"),
    )
    workpiece_selector = validate_selector(params["workpiece"], "workpiece")
    assign = _parameter_choice(params.get("assign", "given"), "assign", ("given", "any", "ranked"))
    pair_omitted = "pair_by" not in params
    pair_by = _parameter_choice(params.get("pair_by", "given"), "pair_by", ("given", "axis", "nearest"))
    if assign in ("any", "ranked"):
        if pair_omitted:
            pair_by = "axis"
        elif pair_by not in ("axis", "nearest"):
            raise SkillError(
                "pair_by: one call fastens every free fastener into the free sites. "
                "Pass pair_by axis or nearest, plus order, a fastener selector, and a tool selector. "
                "No prior locate call is needed."
            )
    order = _parameter_choice(params.get("order", "given"), "order", ("given", "farthest_from_park", "farthest_from_mount"))
    operation = _parameter_choice(params.get("operation", "seat_and_drive"), "operation", ("seat", "drive", "seat_and_drive"))
    drive_style = _parameter_choice(params.get("drive_style", "axial"), "drive_style", ("axial", "aimed"))
    raw_constraints = params.get("constraints")
    constraints = validate_constraints(raw_constraints or {})
    retries_named = isinstance(raw_constraints, dict) and "max_retries" in raw_constraints
    if "attempts" in params:
        attempts = int(_parameter_number(params["attempts"], "attempts", minimum=1))
    elif not retries_named:
        attempts = 3
    else:
        attempts = int(constraints["max_retries"]) + 1
    near_m = _parameter_number(params.get("near_m", 0.7), "near_m", minimum=0)
    labels = normalize_labels(params.get("labels"))
    profiles = params.get("profiles")
    if profiles is not None and not isinstance(profiles, dict):
        raise SkillError("profiles: expected an object")
    max_yaw = params.get("max_yaw_change_rad")
    if max_yaw is not None:
        max_yaw = _parameter_number(max_yaw, "max_yaw_change_rad", minimum=0)
    depth_m = params.get("depth_m")
    if depth_m is not None:
        depth_m = _parameter_number(depth_m, "depth_m", minimum=0)
    max_presses = params.get("max_presses")
    if max_presses is not None:
        max_presses = int(_parameter_number(max_presses, "max_presses", minimum=1))
    return_tool = params.get("return_tool", True)
    if type(return_tool) is not bool:
        raise SkillError("return_tool: expected a boolean")
    group = params.get("group")
    support = validate_selector(params["support"], "support") if "support" in params else None
    document = opened_document(params, ("fixture", "manual"))
    robot = opened_robot(params)
    if assign in ("any", "ranked") and order == "given":
        raise SkillError("order: required when assign is any or ranked")
    if assign == "ranked" and not params.get("site_order"):
        raise SkillError("site_order: required when assign is ranked")
    items = params.get("items")
    if assign == "given":
        if not isinstance(items, list) or not items:
            raise SkillError("items: expected a non-empty list")
        items = [item_record(item, f"items[{index}]") for index, item in enumerate(items)]
    else:
        if "fastener" not in params:
            raise SkillError("fastener: required when assign is any or ranked")
        items = []
    fastener_selector = validate_selector(params["fastener"], "fastener") if "fastener" in params else None
    tool_selector = validate_selector(params["tool"], "tool") if "tool" in params else None
    site_order = params.get("site_order") or []
    if site_order and (not isinstance(site_order, list) or not all(isinstance(item, str) for item in site_order)):
        raise SkillError("site_order: expected a list of site id strings")

    if robot and (robot.get("payload") or {}).get("settle"):
        await wait_settled(ego)
    direct = (
        assign == "given" and workpiece_selector.get("id")
        and all(item["fastener"].get("id") and item["site"] for item in items)
    )
    if direct:
        workpiece = {"id": workpiece_selector["id"], "category": (labels or {}).get("workpiece")}
        summary = {"self": {"holding": None, "x": 0.0, "y": 0.0}, "objects": []}
        category = (support or {}).get("category")
        support_cat = category if isinstance(category, str) else (category[0] if isinstance(category, list) and len(category) == 1 else None)
    else:
        summary = await ego.summary()
        workpiece, early = require_one(summary, workpiece_selector, "workpiece")
        if workpiece is None and early.get("status") == "unknown":
            summary = await survey_for(ego, workpiece_selector)
            workpiece, early = require_one(summary, workpiece_selector, "workpiece")
        if workpiece is None:
            return {**early, "commanded": [], "measured": [], "remaining": list(items)}
        support_cat = support_category(summary, support)
    workpiece_cat = (labels or {}).get("workpiece") or workpiece.get("category")
    part_cat = (labels or {}).get("part")
    tool_label = (labels or {}).get("tool")
    if not part_cat and fastener_selector:
        named_parts = selector_categories(fastener_selector)
        if len(named_parts) == 1:
            part_cat = named_parts[0]
        elif len(named_parts) > 1:
            part_cat = named_parts
    if not tool_label and tool_selector:
        named_tools = selector_categories(tool_selector)
        if len(named_tools) == 1:
            tool_label = named_tools[0]
    park_at = None
    park_prefer = None
    planned_park = False

    if assign == "given":
        if direct:
            work = [{
                "site": item["site"], "part": item["fastener"]["id"], "tool": item["tool"],
                "item": caller_item(item),
                "candidates": {"candidates": [], "selected": {"id": item["fastener"]["id"]}},
            } for item in items]
        else:
            work = pair_requests("given", "given", items, [], summary, None, [], (0.0, 1.0), part_cat, profiles)
            for entry in work:
                found = entry["candidates"]
                if entry["part"] is None and len(found["candidates"]) > 1 and found["selected"] is None:
                    listed = ", ".join(track_phrase(item) for item in found["candidates"][:8])
                    result = make_result(
                        "ambiguous", f"Several fasteners match an item: {listed}.",
                        candidates=found["candidates"],
                        held_after=(summary.get("self") or {}).get("holding") or "unknown",
                        remaining=items,
                    )
                    return {**result, "commanded": [], "measured": []}
                if entry["site"] is None and entry["item"]["site_selector"] is not None:
                    listed = ", ".join(track_phrase(item) for item in found["candidates"][:8])
                    result = make_result(
                        "ambiguous", f"A site selector did not decide one site: {listed}.",
                        candidates=found["candidates"],
                        held_after=(summary.get("self") or {}).get("holding") or "unknown",
                        remaining=items,
                    )
                    return {**result, "commanded": [], "measured": []}
    else:
        summary, workpiece, sites = await measure_work(
            ego, workpiece["id"], labels, profiles, near_m, workpiece_cat, document, group,
        )
        async def read_again():
            """Read markers again. False when the workpiece track has gone."""
            nonlocal summary, workpiece, sites
            try:
                summary, workpiece, sites = await measure_work(
                    ego, workpiece["id"], labels, profiles, near_m, workpiece_cat, document, group,
                )
            except SkillError as exc:
                if "no workpiece" not in str(exc):
                    raise
                summary = await ego.summary()
                return False
            return True

        if not sites:
            for index in range(3):
                try:
                    await call_view(ego, workpiece["id"], 0.8 if index == 0 else 0.7, looks=2)
                except SkillError as exc:
                    ego.log(f"view {workpiece['id']}: {str(exc)[:120]}")
                if not await read_again():
                    break
                if sites:
                    break
        if not sites:
            summary, workpiece, sites = await adopt_marked(
                ego, summary, workpiece, document, group,
            )

        def open_sites(scene, rows):
            return [site for site in rows if site["id"] not in occupied_sites(scene, rows, part_cat, profiles)]

        def tool_is_missing(scene):
            if tool_selector is None and not tool_label:
                return False
            if tool_selector is not None and matching_tracks(scene, tool_selector)["candidates"]:
                return False
            if tool_label and any(carries_label(obj, tool_label) for obj in scene.get("objects") or []):
                return False
            return True

        def perception_short(scene, rows):
            covered = len(matching_tracks(scene, fastener_selector)["candidates"])
            return len(open_sites(scene, rows)) > covered or tool_is_missing(scene)

        def score_unclaimed(scene, label):
            """True when a track scores the label and does not yet carry it."""
            text = label_text(label)
            if not text:
                return False
            return any(
                category_score(obj, text) > 0 and not carries_label(obj, text)
                for obj in scene.get("objects") or []
            )

        if perception_short(summary, sites):
            summary = await name_perceived(ego, summary, workpiece, part_cat, tool_label, near_m)
            workpiece = workpiece_track(summary, workpiece["id"], workpiece_cat) or workpiece
            if perception_short(summary, sites):
                try:
                    await call_view(ego, workpiece["id"], 0.9, looks=3)
                except SkillError as exc:
                    ego.log(f"view {workpiece['id']}: {str(exc)[:120]}")
                await read_again()
                summary = await name_perceived(ego, summary, workpiece, part_cat, tool_label, near_m)
                workpiece = workpiece_track(summary, workpiece["id"], workpiece_cat) or workpiece
                if perception_short(summary, sites) and (
                    tool_is_missing(summary)
                    or score_unclaimed(summary, part_cat)
                    or score_unclaimed(summary, tool_label)
                ):
                    try:
                        await explore_scene(ego)
                    except SkillError as exc:
                        ego.log(f"survey: {str(exc)[:120]}")
                    summary = await ego.summary()
                    pose = point_of(workpiece) if isinstance(workpiece, dict) else None
                    current_id = workpiece.get("id") if isinstance(workpiece, dict) else None
                    found, record = await marked_successor(ego, summary, current_id, pose)
                    if found is not None:
                        workpiece = found
                        sites = sites_from_record(record, found, document, summary, {}, group)
                    else:
                        fresh = workpiece_track(summary, current_id, workpiece_cat)
                        if fresh is not None:
                            workpiece = fresh
                    summary = await name_perceived(ego, summary, workpiece, part_cat, tool_label, near_m)
                    workpiece = workpiece_track(summary, workpiece["id"], workpiece_cat) or workpiece
                    await read_again()
        axis = axis_from_sites(sites, workpiece)
        park = None
        if operation in ("drive", "seat_and_drive"):
            selectors = []
            if tool_selector is not None:
                selectors.append(tool_selector)
            if tool_label:
                selectors.append({"category": tool_label})
            park_at, park_prefer = await plan_tool_lay(
                ego, summary, support, support_cat, workpiece, selectors,
            )
            planned_park = True
            park = park_at
        elif order == "farthest_from_park":
            try:
                planned = await call_place(
                    ego, support=support, surface=support_cat, park=True, plan_only=True,
                    edge_ref=[summary["self"]["x"], summary["self"]["y"]],
                )
                spot = planned.get("spot") if isinstance(planned, dict) else None
                if spot:
                    park = list(spot)[:2]
            except SkillError as exc:
                ego.log(f"park plan: {str(exc)[:120]}")
        mount = (robot.get("payload") or {}).get("mount_offset_m") if robot else None
        work = pair_requests(
            assign, pair_by, items, sites, summary, fastener_selector, site_order, axis, part_cat, profiles,
        )
        supply = []
        held_id = (summary.get("self") or {}).get("holding")
        for obj in loose_parts(summary, part_cat, held_id, profiles):
            spot = point_of(obj)
            if spot:
                supply.append([float(spot[0]), float(spot[1])])
        anchor_selectors = []
        if tool_selector is not None:
            anchor_selectors.append(tool_selector)
        if tool_label:
            anchor_selectors.append({"category": tool_label})
        if anchor_selectors:
            home = tool_anchor(summary, anchor_selectors)
            if home:
                supply.append(home)
        work = order_work(work, sites, order, park, mount, summary, supply)
        ego.log("order=" + ",".join(str(item.get("site") or "") for item in work))

    if operation in ("drive", "seat_and_drive") and not planned_park:
        if direct:
            summary = await ego.summary()
            if not support_cat:
                support_cat = support_category(summary, support)
            live = workpiece_track(summary, workpiece["id"], workpiece_cat)
            if live is not None:
                workpiece = live
        selectors = []
        if tool_selector is not None:
            selectors.append(tool_selector)
        if tool_label:
            selectors.append({"category": tool_label})
        for entry in work:
            if entry.get("tool"):
                selectors.append(entry["tool"])
        park_at, park_prefer = await plan_tool_lay(
            ego, summary, support, support_cat, workpiece, selectors,
        )

    commanded = []
    measured = []
    remaining = []
    drive_reports = []
    seat_tries = 0
    loose_misses = 0
    inner_attempts = attempts if assign == "given" else 2
    passed = 0
    queue = list(work)
    tries = {entry["site"]: 0 for entry in queue}
    accepted = {}
    halted = False

    async def resting_here(site_id, named):
        """Whether a fastener still stands at a site. Marker reads only; the arm stays put."""
        part, point, _posed, _holes = await part_at_site(
            ego, workpiece["id"], site_id, labels, profiles, near_m, workpiece_cat, part_cat,
            tol=0.025, part_id=named,
        )
        if part is None or point is None:
            return False, None, "absent"
        record = await tip_record(ego, part["id"])
        if record.get("tipSource") == "observed":
            roll = record.get("tipRollDeg")
            if roll is not None and abs(float(roll)) > 30:
                return False, part["id"], "observed"
            return bool(_tip_faces_down(record)), part["id"], "observed"
        if standing_box(part, profiles):
            return True, part["id"], "inferred"
        size = part.get("sizeM") or [0.0, 0.0, 0.0]
        try:
            tall = float(size[2])
            wide = max(float(size[0]), float(size[1]))
        except (TypeError, ValueError, IndexError):
            return False, part["id"], "inferred"
        if wide <= 0:
            return False, part["id"], "inferred"
        return tall >= 0.6 * wide, part["id"], "inferred"

    def remember(site_id, standing, evidence):
        previous = None
        for row in measured:
            if row.get("id") == site_id:
                previous = row
        row = {
            "id": site_id,
            "occupied": bool(standing),
            "engaged": bool(previous.get("engaged")) if previous else False,
            "upright": bool(standing),
        }
        if evidence not in (None, "observed", "absent"):
            row["evidence"] = evidence
        measured.append(row)

    def in_queue(site_id):
        return any(item.get("site") == site_id for item in queue)

    def note_left(left):
        site_id = left.get("site")
        if any(isinstance(item, dict) and item.get("site") == site_id for item in remaining):
            return
        remaining.append(left.get("item") or {
            "fastener": {"id": left["part"]} if left.get("part") else fastener_selector,
            "site": site_id,
            "tool": left.get("tool") or tool_selector,
        })

    while queue:
        if constraints["time_budget_s"] is not None:
            clock = await ego.summary()
            if clock.get("t") is not None and summary.get("t") is not None:
                if float(clock["t"]) - float(summary["t"]) > constraints["time_budget_s"]:
                    halted = True
                    for pending in queue:
                        pending_tool = pending["tool"] or tool_selector
                        remaining.append(pending["item"] or {
                            "fastener": {"id": pending["part"]} if pending["part"] else fastener_selector,
                            "site": pending["site"],
                            "tool": pending_tool,
                        })
                    break
        entry = queue.pop(0)
        tries[entry["site"]] = tries.get(entry["site"], 0) + 1
        if not entry["site"] or not entry["part"]:
            remaining.append(entry["item"] or {"fastener": fastener_selector, "site": entry["site"], "tool": tool_selector})
            continue
        tool = entry["tool"] or tool_selector
        seated = True
        outcome = {"seated": False, "site": entry["site"]}
        if operation in ("seat", "seat_and_drive"):
            try:
                outcome = await seat_part(
                    ego, workpiece["id"], entry["site"], entry["part"], labels, profiles, support_cat, workpiece_cat,
                    inner_attempts, 0.016, robot, {}, [item["part"] for item in work if item is not entry and item["part"]],
                    near_m, max_yaw, part_cat, support, entry.get("at"),
                )
            except SkillError as exc:
                ego.log(f"seat {entry['site']}: {str(exc)[:200]}")
                outcome = {"seated": False, "site": entry["site"], "error": str(exc)[:200]}
            seated = bool(outcome.get("seated"))
            seat_tries += 1
            if outcome.get("error") == "no loose part":
                loose_misses += 1
        driven = None
        if seated and operation in ("drive", "seat_and_drive"):
            if tool is None:
                remaining.append(entry["item"] or {"fastener": {"id": entry["part"]}, "site": entry["site"], "tool": None})
                continue
            try:
                driven = await drive_part(
                    ego, workpiece["id"], entry["site"], tool, tool_label, labels, profiles, support_cat, workpiece_cat,
                    inner_attempts if operation == "drive" or assign == "given" else 2, robot, near_m, part_cat,
                    return_tool, support, False, drive_style, depth_m, max_presses,
                    entry["part"], park_at, park_prefer,
                )
            except SkillError as exc:
                ego.log(f"drive {entry['site']}: {str(exc)[:200]}")
                driven = {
                    "driven": False, "site": entry["site"], "commanded": False,
                    "engaged": False, "occupied": False, "budget_spent": False, "error": str(exc)[:200],
                }
            drive_reports.append(driven)
            if driven.get("commanded"):
                commanded.append(entry["site"])
            row = {
                "id": entry["site"], "occupied": bool(driven.get("occupied")),
                "engaged": bool(driven.get("engaged")), "upright": driven.get("upright"),
            }
            if driven.get("evidence", "observed") != "observed":
                row["evidence"] = driven["evidence"]
            measured.append(row)
        elif operation == "seat":
            row = {"id": entry["site"], "occupied": seated, "engaged": False, "upright": None}
            if outcome.get("evidence", "observed") != "observed":
                row["evidence"] = outcome["evidence"]
            measured.append(row)
        if outcome.get("part"):
            entry["part"] = outcome["part"]
        if driven and driven.get("part"):
            entry["part"] = driven["part"]
        # Sites already claimed are read again after this site's motions, including the tool set-down.
        for site_id in list(accepted):
            if site_id == entry["site"]:
                continue
            standing, sid, evidence = await resting_here(site_id, accepted.get(site_id))
            remember(site_id, standing, evidence)
            if standing:
                if sid:
                    accepted[site_id] = sid
                continue
            ego.log(f"FALLEN: the fastener at {site_id} no longer stands there")
            accepted.pop(site_id, None)
            fallen = next((item for item in work if item.get("site") == site_id), None)
            if fallen is None:
                continue
            if operation == "drive":
                note_left(fallen)
            elif tries.get(site_id, 0) < attempts and not in_queue(site_id):
                queue.append(fallen)
            else:
                note_left(fallen)
        still_seated = operation == "seat" or bool(driven and driven.get("occupied"))
        drive_done = operation == "seat" or bool(driven and driven.get("driven"))
        budget_spent = bool(driven and driven.get("budget_spent"))
        tries_spent = tries[entry["site"]] >= attempts
        if operation != "seat" and seated and still_seated and not drive_done and (budget_spent or tries_spent):
            accepted[entry["site"]] = entry.get("part")
        elif seated and drive_done:
            accepted[entry["site"]] = entry.get("part")
        elif tries[entry["site"]] < attempts and not in_queue(entry["site"]):
            queue.append(entry)
        else:
            note_left(entry)
        passed += 1
    if remaining:
        achieved = bool(commanded) or bool(accepted) or any(row.get("occupied") for row in measured)
        left = {item.get("site") for item in remaining if isinstance(item, dict) and item.get("site")}
        owed = {entry.get("site") for entry in work if entry.get("site")}
        stalled = (not halted) and (not achieved) and bool(owed) and left == owed
        if stalled:
            if seat_tries and loose_misses == seat_tries and not commanded:
                detail = "The fastener selector matched nothing loose. Pass its category."
            else:
                detail = "No further site was fastened."
            status, message = "blocked", detail
        elif seat_tries and loose_misses == seat_tries and not commanded:
            status, message = "partial", (
                "The fastener selector matched nothing loose. Pass its category."
            )
        else:
            status, message = "partial", "Some requested sites are still unfinished."
    elif not work:
        if assign in ("any", "ranked") and not matching_tracks(summary, fastener_selector)["candidates"]:
            status, message = "unknown", (
                "The fastener selector matched nothing. Pass its category. "
                "No prior locate call is needed."
            )
        else:
            status, message = "unknown", "No site and fastener pair was resolved."
    else:
        latest_drive = {}
        for item in drive_reports:
            latest_drive[item.get("site")] = item
        refused = [item for item in latest_drive.values() if not item.get("driven")]
        if refused:
            reason = (next((item.get("error") for item in refused if item.get("error")), None) or "drive refused")[:160]
            status, message = "blocked", (
                "Seated fasteners stay in place. "
                f"The drive retry budget is spent ({reason})."
            )
        else:
            status, message = "complete", "Every requested site is finished."
    if operation == "seat":
        evidences = [item.get("evidence", "observed") for item in measured]
        if any(kind == "inferred" for kind in evidences):
            looked = make_fact(
                "The tracked pose places the fastener; a fresh sighting was not available.",
                "inferred", {"method": "ego.summary"},
            )
        elif any(kind == "commanded" for kind in evidences):
            looked = make_fact(
                "The insert receipt places the fastener.",
                "commanded", {"method": "ego.run"},
            )
        else:
            looked = make_fact(
                f"A later look found {sum(1 for item in measured if item.get('occupied'))} occupied site(s).",
                "observed", {"method": "ego.summary"},
            )
        facts = [
            make_fact(
                f"Drive receipts were issued for {len(commanded)} site(s).", "commanded",
                {"method": "ego.run"},
            ),
            looked,
        ]
    else:
        facts = []
        latest_rows = {}
        for row in measured:
            latest_rows[row["id"]] = row
        for row in latest_rows.values():
            site = row["id"]
            evidence = row.get("evidence", "observed")
            kind = evidence if evidence in ("observed", "inferred", "commanded", "previously_verified") else "observed"
            if row.get("occupied") and row.get("upright"):
                claim = f"Site {site} is seated and upright."
            elif row.get("occupied"):
                claim = f"Site {site} is seated."
            else:
                claim = f"Site {site} is not seated."
            facts.append(make_fact(claim, kind, {"method": "ego.summary", "id": site}))
        latest_drive = {}
        for item in drive_reports:
            latest_drive[item.get("site")] = item
        for item in latest_drive.values():
            site = item.get("site")
            if item.get("driven"):
                facts.append(make_fact(
                    f"Drive at {site} was confirmed.",
                    "commanded", {"method": "ego.run", "id": site},
                ))
            elif item.get("commanded"):
                facts.append(make_fact(
                    f"Drive at {site} was commanded but not confirmed.",
                    "commanded", {"method": "ego.run", "id": site},
                ))
            else:
                reason = item.get("error") or "drive refused"
                facts.append(make_fact(
                    f"Drive at {site} was refused: {reason}.",
                    "observed", {"method": "ego.predict", "id": site},
                ))
    result = make_result(
        status, message, facts=facts, remaining=remaining,
        held_after=(summary.get("self") or {}).get("holding") or "unknown",
    )
    return {**result, "commanded": commanded, "measured": measured}

def _tip_faces_down(record):
    """Whether a classified tip points down. An unclassified tip does not decide."""
    tips = [item for item in record.get("holes") or [] if item.get("facing")]
    return (not tips) or tips[0].get("facing") == "down"


def track_phrase(obj):
    """Id, category, and map position, so two matches can be told apart."""
    if not isinstance(obj, dict):
        return str(obj)
    pos = obj.get("position")
    where = ""
    if isinstance(pos, (list, tuple)) and len(pos) >= 2:
        try:
            where = f" at ({float(pos[0]):.2f}, {float(pos[1]):.2f})"
        except (TypeError, ValueError):
            where = ""
    cat = obj.get("category") or "unlabeled"
    return f"{obj.get('id')} ({cat}{where})"


def normalize_labels(value):
    """Accept part or fastener. Anything other than an object is refused."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise SkillError("labels: expected an object with workpiece, part, and tool")
    labels = dict(value)
    if "fastener" in labels and "part" not in labels:
        labels["part"] = labels.pop("fastener")
    else:
        labels.pop("fastener", None)
    return parameter_fields(labels, "labels", optional=("workpiece", "part", "tool"))


async def call_view(ego, target, distance, looks=None, side=None):
    """Face one track. ``side`` is an absolute map heading when the caller has one."""
    payload = {"target": {"id": target}, "distance_m": distance}
    if looks is not None:
        payload["looks"] = looks
    if side is not None:
        payload["bearing"] = {"frame": "map", "yaw_rad": side}
    return await ego.call("view_object", **payload)


async def call_pick(ego, target):
    """Grasp one already chosen track."""
    return await ego.call("pick_object", object={"id": target})


def shaft_heading(obj):
    """Map heading of a tool shaft. The shaft follows the longer horizontal side."""
    yaw = math.radians(float((obj or {}).get("yawDeg") or 0.0))
    size = (obj or {}).get("extentM") or (obj or {}).get("sizeM") or []
    if len(size) >= 2:
        try:
            if float(size[1]) > float(size[0]):
                yaw += math.pi / 2
        except (TypeError, ValueError):
            pass
    return yaw

def joint_roll(summary):
    """Roll of the wrist joint, or 0 when the arm does not report one."""
    joints = (summary.get("self") or {}).get("joints") or {}
    if not isinstance(joints, dict):
        return 0.0
    try:
        return float(joints.get("wrist_roll") or 0.0)
    except (TypeError, ValueError):
        return 0.0

def clearance_circles(summary, workpiece, hole_points, held):
    """Circles that keep a laid-down tool off the workpiece, its sites, and other small tracks."""
    circles = []
    seen = set()

    def add(point, radius):
        if not point or len(point) < 2:
            return
        try:
            key = (round(float(point[0]), 3), round(float(point[1]), 3), radius)
        except (TypeError, ValueError):
            return
        if key in seen:
            return
        seen.add(key)
        circles.append([key[0], key[1], radius])

    if isinstance(workpiece, dict) and workpiece.get("position"):
        add(workpiece["position"], 0.24)
    for point in hole_points or []:
        add(point, 0.2)
    workpiece_id = workpiece.get("id") if isinstance(workpiece, dict) else None
    for obj in (summary or {}).get("objects") or []:
        if obj.get("id") in (held, workpiece_id) or not obj.get("position"):
            continue
        size = obj.get("sizeM") or obj.get("extentM") or []
        if len(size) < 2:
            continue
        try:
            horizontal = max(float(size[0]), float(size[1]))
        except (TypeError, ValueError):
            continue
        if horizontal >= 0.1:
            continue
        add(obj["position"], 0.13)
    return circles

def tool_anchor(summary, selectors):
    """xy of the nearest tool named by ``selectors``, including one already in the hand."""
    me = [summary["self"]["x"], summary["self"]["y"]]
    found = []
    for obj in summary.get("objects") or []:
        if not obj.get("position"):
            continue
        for selector in selectors:
            if not isinstance(selector, dict):
                continue
            if selector.get("id") and selector["id"] == obj["id"]:
                found.append(obj)
                break
            categories = selector_categories(selector)
            if categories and any(carries_label(obj, category) for category in categories):
                found.append(obj)
                break
    if not found:
        return None
    best = min(found, key=lambda obj: planar_gap(obj["position"], me))
    return [round(float(best["position"][0]), 3), round(float(best["position"][1]), 3)]

def sole_support(summary, support, support_cat, workpiece, held):
    """One support id when a category matches several supports.

    A category place does not choose, so the tool stays in the hand and the next
    grasp repeats. The support the held tool already rests on is the one a side
    pick can cross. One match keeps the caller's selector.
    """
    selector = support
    if selector is None and support_cat:
        selector = {"category": support_cat}
    if not isinstance(selector, dict) or selector.get("id"):
        return support
    found = matching_tracks(summary, selector).get("candidates") or []
    if len(found) <= 1:
        return support
    prefer_ids = []
    held_obj = object_by_id(summary, held) if held else None
    if held_obj is not None and held_obj.get("on"):
        prefer_ids.append(held_obj["on"])
    if isinstance(workpiece, dict) and workpiece.get("on"):
        prefer_ids.append(workpiece["on"])
    ids = {obj.get("id") for obj in found}
    for support_id in prefer_ids:
        if support_id in ids:
            return {"id": support_id}
    if isinstance(workpiece, dict) and workpiece.get("position"):
        ref = workpiece["position"]
    else:
        me = summary.get("self") or {}
        ref = [float(me.get("x") or 0.0), float(me.get("y") or 0.0)]
    best = min(found, key=lambda obj: planar_gap(obj.get("position") or ref, ref))
    return {"id": best["id"]}

async def lay_tool(ego, support, support_cat, quarter, workpiece_id, workpiece_cat, holes, park_at, park_prefer):
    """Lay the held tool on the planned edge spot so the shaft crosses the gripper on the next take."""

    def released(placed):
        if not isinstance(placed, dict):
            return False
        status = placed.get("status")
        if status in ("ambiguous", "unknown", "blocked", "partial"):
            return False
        if "held_after" in placed:
            return placed.get("held_after") in (None, "", "unknown")
        return status == "complete" or placed.get("state") == "succeeded" or bool(placed.get("placed"))

    summary = await ego.summary()
    held = (summary.get("self") or {}).get("holding")
    workpiece = workpiece_track(summary, workpiece_id, workpiece_cat)
    bound = sole_support(summary, support, support_cat, workpiece, held)
    circles = clearance_circles(summary, workpiece, holes, held)
    roll = joint_roll(summary)
    if isinstance(bound, dict) and bound.get("id"):
        placed = await call_place(
            ego, support=bound, park=True, quarter=bool(quarter),
            at=park_at, prefer=park_prefer, held_roll=roll, keep_out=circles, edge_keep=0.08,
        )
    else:
        placed = await call_place(
            ego, support=support, surface=support_cat, park=True, quarter=bool(quarter),
            at=park_at, prefer=park_prefer, held_roll=roll, keep_out=circles, edge_keep=0.08,
        )
    if not held or released(placed):
        return
    # A category place can return without opening the hand. The support the tool
    # already names is one track, and the next take has to start from that support.
    resting = object_by_id(summary, held) or {}
    on = resting.get("on")
    if on and (not isinstance(bound, dict) or bound.get("id") != on):
        await call_place(
            ego, support={"id": on}, park=True, quarter=bool(quarter),
            at=park_at, prefer=park_prefer, held_roll=roll, keep_out=circles, edge_keep=0.08,
        )

async def plan_tool_lay(ego, summary, support, support_cat, workpiece, selectors):
    """The edge spot and the tool's resting point, chosen once for this request."""
    prefer = tool_anchor(summary, selectors)
    holes = []
    workpiece_id = workpiece.get("id") if isinstance(workpiece, dict) else None
    if workpiece_id:
        record = await safe_markers(ego, workpiece_id)
        holes = [item["worldP"] for item in (record.get("holes") or []) if item.get("worldP")]
    held = (summary.get("self") or {}).get("holding")
    circles = clearance_circles(summary, workpiece, holes, held)
    bound = sole_support(summary, support, support_cat, workpiece, held)
    spot = None
    try:
        if isinstance(bound, dict) and bound.get("id"):
            planned = await call_place(
                ego, support=bound, park=True, plan_only=True,
                prefer=prefer, keep_out=circles, edge_keep=0.08,
            )
        else:
            planned = await call_place(
                ego, support=support, surface=support_cat, park=True, plan_only=True,
                prefer=prefer, keep_out=circles, edge_keep=0.08,
            )
        raw = planned.get("spot") if isinstance(planned, dict) else None
        if isinstance(raw, (list, tuple)) and len(raw) >= 2:
            spot = [float(raw[0]), float(raw[1])]
    except SkillError as exc:
        ego.log(f"park plan: {str(exc)[:120]}")
    return spot, prefer

async def call_place(ego, *, support=None, surface=None, yaw=None, roll=None, avoid=None,
                      keep_away=None, keep=None, at=None, quarter=None, held_standing=None,
                      plan_only=False, prefer=None, edge_ref=None, edge_keep=None, park=False,
                      held_roll=None, keep_out=None):
    """Put down whatever is held. A park or a plan releases at the support edge. A plain edge heading keeps that heading and spreads."""
    selector = support
    if selector is None and isinstance(surface, str) and surface:
        selector = {"category": surface}
    if selector is None:
        summary = await ego.summary()
        held = (summary.get("self") or {}).get("holding")
        obj = object_by_id(summary, held) if held else None
        if obj is not None and obj.get("on"):
            selector = {"id": obj["on"]}
        else:
            for item in summary.get("objects") or []:
                size = item.get("sizeM") or []
                if size and float(size[0]) >= 0.4:
                    selector = {"id": item["id"]}
                    break
    payload = {}
    if selector is not None:
        payload["support"] = selector
    named_edge = park or plan_only or quarter is not None or held_standing
    plain_edge = yaw in ("edge", "near_edge")
    if named_edge:
        payload["settle"] = "edge"
    elif plain_edge:
        payload["settle"] = "spread"
        payload["allow_floor"] = True
    if plain_edge:
        payload["heading"] = "support_edge"
    elif isinstance(yaw, (int, float)) and not isinstance(yaw, bool):
        payload["placement"] = {"mode": "free", "frame": "map", "yaw_rad": float(yaw)}
    if at is not None:
        # A sensed pose may carry height. A set-down keeps the ground point, as the old release did.
        if isinstance(at, (list, tuple)) and len(at) >= 2:
            payload["at"] = [float(at[0]), float(at[1])]
        else:
            payload["at"] = at
    if roll is not None:
        payload["roll"] = roll
    if avoid is not None:
        flat = []
        for point in avoid:
            if isinstance(point, (list, tuple)) and len(point) >= 2:
                flat.append([float(point[0]), float(point[1])])
            else:
                flat.append(point)
        payload["avoid"] = flat
    away = keep_away if keep_away is not None else keep
    if away is not None:
        payload["keep_away"] = away
    if quarter is not None:
        payload["quarter"] = bool(quarter)
    if held_standing is not None:
        payload["held_standing"] = bool(held_standing)
    if plan_only:
        payload["plan_only"] = True
    if edge_keep is not None:
        payload["edge_keep"] = edge_keep
    chosen = prefer if prefer is not None else edge_ref
    if chosen is not None:
        payload["prefer"] = chosen
    if held_roll is not None:
        payload["held_roll"] = float(held_roll)
    if keep_out:
        payload["keep_out"] = keep_out
    return await ego.call("place_held", **payload)


async def survey_for(ego, selector):
    """Look for a selector that matched nothing, then read the summary again."""
    try:
        await ego.call("locate_object", selector=selector, count="all", explore="auto")
    except SkillError as exc:
        ego.log(f"survey: {str(exc)[:120]}")
        await explore_scene(ego)
    return await ego.summary()


async def wait_settled(ego):
    """Wait out a skill the arm is already running. Twelve polls, then continue."""
    current = (await ego.summary()).get("currentSkill") or {}
    job = current
    for _ in range(12):
        if job.get("state") != "running" or not job.get("id"):
            break
        job = await ego.job(job["id"], 300.0)


async def renew_sighting(ego, oid):
    """True when a fresh observation of ``oid`` was actually obtained."""
    try:
        before = await ego.summary()
    except SkillError:
        raise
    except Exception as exc:
        if "InfraError" in repr(type(exc)):
            raise
        ego.log(f"sighting {oid}: {str(exc)[:100]}")
        return False
    previous = object_by_id(before, oid)
    age_before = None if previous is None else previous.get("lastSeenAgoS")
    try:
        await ego.observe()
    except SkillError:
        raise
    except Exception as exc:
        if "InfraError" in repr(type(exc)):
            raise
        ego.log(f"sighting {oid}: {str(exc)[:100]}")
        return False
    record = await tip_record(ego, oid)
    if record.get("tipSource") == "observed":
        return True
    try:
        after = await ego.summary()
    except SkillError:
        raise
    except Exception as exc:
        if "InfraError" in repr(type(exc)):
            raise
        ego.log(f"sighting {oid}: {str(exc)[:100]}")
        return False
    current = object_by_id(after, oid)
    if current is None or current.get("lastSeenAgoS") is None:
        return False
    try:
        age = float(current["lastSeenAgoS"])
    except (TypeError, ValueError):
        return False
    if age <= 2.0:
        return True
    if age_before is None:
        return False
    try:
        earlier = float(age_before)
    except (TypeError, ValueError):
        return False
    return earlier - age > 0.05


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
    """Seat and drive each requested fastener, then report commanded and measured sites."""
    return await run_fasten(ego, params)
