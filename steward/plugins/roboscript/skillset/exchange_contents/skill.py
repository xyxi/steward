"""Exchange the contents of two selected containers through caller-given staging supports."""
import json
import math
import re

from steward_roboscript.skills.api import SkillError

NAME = "exchange_contents"
LAYER = "recipe"
DESCRIPTION = (
    "One call carries the loose contents of two containers from where they stand, exchanges them "
    "through the caller's staging supports, and closes both. No prior locate call is needed. "
    "Omit document unless the job states closing limits. Replace the sample categories with the "
    "categories the job names. "
    "Whole exchange: {\"containers\":[{\"category\":\"crate\"},{\"category\":\"bin\"}],"
    "\"staging\":[{\"category\":\"bench\"}]}. "
    "Two known tracks: {\"containers\":[{\"id\":\"e:4\"},{\"id\":\"e:5\"}],\"staging\":[{\"id\":\"e:9\"}]}. "
    "If a container is still open or a content was not delivered, call again with the same containers "
    "and staging and with remaining unchanged."
)
PARAMS = {
    "containers": (
        "Required. Exactly two selectors, category strings, or ids for the containers whose contents "
        "this call carries out, exchanges, and puts back. Comes from the job."
    ),
    "staging": (
        "Required. Ordered list of selectors or category strings for supports where contents are set "
        "down while the exchange runs, first used first. Comes from the job."
    ),
    "operation": "Rarely needed. exchange or swap. Both run the same exchange. Omit for exchange.",
    "document": (
        "Rarely needed. Fixture envelope, or a reference resolved through documents. "
        "payload.closure holds panel_home_m, shut_m, home_push_m, stall_m, stalls_home, max_reseats, "
        "max_pushes and overshoot_m. Comes from a declared document. Omit unless the job states the limits."
    ),
    "documents": "Rarely needed. List of document envelopes used when document is a reference.",
    "limits": (
        "Rarely needed. Measured closing limits with the same fields as document.payload.closure. "
        "Use this or document, not both. Omit both to open until the panel stops and close until the panel stops."
    ),
    "remaining": (
        "Rarely needed. The previous result's remaining, passed back unchanged, with the same containers "
        "and staging. The call delivers what is left and closes what is open."
    ),
    "container_label": (
        "Rarely needed. Category or role of the sliding part. Comes from the job. "
        "Omit to use a track that reports an opening."
    ),
    "excluded_labels": (
        "Rarely needed. Labels never treated as loose contents. Comes from the job. "
        "Omit to leave pieces that rest on a large support."
    ),
    "content_excluded_labels": "Rarely needed. Labels left in place while carrying. Comes from the job.",
    "support_labels": (
        "Rarely needed. Labels of large supports used to find a container's host. Comes from the job. "
        "Omit to use a large support that is not itself a sliding part."
    ),
    "release_labels": (
        "Rarely needed. Labels of supports where a held load may be set down. Comes from the job. "
        "Omit to use a large support."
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

def footprint(o):
    size = o.get("extentM") or o.get("sizeM") or [0.0, 0.0]
    return float(max(size[0], size[1])) if size else 0.0

def area(o):
    size = o.get("extentM") or o.get("sizeM") or [0.0, 0.0]
    return float(size[0]) * float(size[1])

async def _sleep(ego, seconds):
    """Let world time pass; a clock wait that times out while a slow keyframe holds the world is
    not a failure of the skill (the world simply has not moved on yet)."""
    try:
        await ego.sleep(seconds)
    except Exception as exc:  # noqa: BLE001 - advisory wait
        ego.log(f"sleep {seconds} s cut short: {str(exc)[:100]}")

async def finish(ego, receipt):
    job = await ego.run(receipt, wait_s=600.0)
    for _ in range(6):
        if job.get("state") != "running":
            break
        job = await ego.job(job["id"], 300.0)
    return job

def short(receipt):
    return (f"feasible={receipt.get('feasible')} risk={float(receipt.get('risk') or 0.0):.2f} "
            f"issues={[str(i)[:100] for i in (receipt.get('issues') or [])[:2]]}")

def _track_id(text):
    """Exchange."""
    return isinstance(text, str) and text.startswith("e:") and text[2:].isdigit()


def _clean_hint(value):
    """Exchange."""
    if not isinstance(value, dict):
        return None
    hint = {}
    for key in ("category", "color", "footprint", "position", "aliases"):
        if key in value and value[key] is not None:
            hint[key] = value[key]
    return hint or None


def _as_track(found, allow_many=False):
    """Exchange."""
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


async def _locate_track(ego, category, explore="auto", allow_many=False):
    """Exchange."""
    found = await ego.call(
        "locate_object",
        selector={"category": category, "order_by": "highest_confidence"},
        count="one",
        explore=explore,
    )
    track = _as_track(found, allow_many=allow_many)
    if track is None:
        message = found.get("message") if isinstance(found, dict) else None
        raise SkillError(message or f"no {category}")
    return track


async def _locate_by_id(ego, oid):
    found = await ego.call(
        "locate_object",
        selector={"id": oid, "order_by": "highest_confidence"},
        count="one",
        explore="auto",
    )
    track = _as_track(found)
    if track is None:
        message = found.get("message") if isinstance(found, dict) else None
        raise SkillError(message or f"{oid} is not in the Ego state")
    return track


async def _view_target(ego, target, distance, side=None):
    """Exchange."""
    params = {"target": {"id": target}, "distance_m": distance, "scan": "approach"}
    if side is not None:
        params["bearing"] = {"frame": "approach", "yaw_rad": float(side)}
    found = await ego.call("view_object", **params)
    if isinstance(found, dict) and found.get("status") in ("blocked", "unknown", "ambiguous"):
        # A closer look that finds no free viewpoint observes in place and lets the caller
        # read the tracks it already has. The view result's status is the signal.
        ego.log(f"view: {found.get('status')}")
        return found
    return found


async def _transfer(ego, **params):
    """Exchange."""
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
    """Exchange."""
    resolved = resolve_selector(summary, selector)
    if resolved["candidates"] or resolved.get("selected") is not None:
        return summary, resolved
    try:
        await ego.call("locate_object", selector=selector, count="all", explore="auto")
    except SkillError:
        pass
    summary = await ego.summary()
    return summary, resolve_selector(summary, selector)


async def exchange_containers(ego, spec):
    """Exchange contents through the caller's staging supports and closure limits."""
    closure = spec['closure']
    PANEL_HOME_M = float(closure['panel_home_m'])
    SHUT_M = float(closure['shut_m'])
    HOME_PUSH_M = float(closure['home_push_m'])
    STALL_M = float(closure['stall_m'])
    STALLS_HOME = int(closure['stalls_home'])
    MAX_RESEATS = int(closure['max_reseats'])
    MAX_PUSHES = int(closure['max_pushes'])
    OVERSHOOT_M = float(closure['overshoot_m'])
    excluded_labels = tuple(spec['excluded_labels'])
    content_excluded_labels = tuple(spec['content_excluded_labels'])
    support_labels = tuple(spec['support_labels'])
    release_labels = tuple(spec['release_labels'])
    container_label = spec['container_label']
    staging_categories = list(spec['staging_categories'])
    VIEW_M = 1.1
    TAG = 'swap-dest:'
    DONE_TAG = 'swap-done'
    GHOST_TAG = 'swap-ghost'
    TALL_M = 0.12
    FRONT_KEEP_M = 0.05
    VIEWS = ((0.95, None), (1.25, 0.6))
    ASIDE = 'swap-aside:'
    fit_span = {'hi': None}

    def height(o):
        size = o.get('extentM') or o.get('sizeM') or [0.0, 0.0, 0.0]
        return float(size[2]) if len(size) > 2 else 0.0

    def kind(o):
        return o.get('role') or o.get('category')

    def is_container(o):
        if container_label:
            return o.get('category') == container_label or o.get('role') == container_label
        opening = o.get('openingM')
        return type(opening) in (int, float) and math.isfinite(opening)

    def tag_of(o):
        for a in o.get('affordances') or []:
            if isinstance(a, str) and a.startswith(TAG):
                return a[len(TAG):]
        return None

    def moved_by_robot(o):
        return bool((o.get('placementEvidence') or {}).get('status'))

    def brief(o):
        return {'id': o['id'], 'category': kind(o), 'color': o.get('color'), 'footprint': round(footprint(o), 3), 'position': o.get('position')}

    def slid_cm(job):
        for line in (job or {}).get('log') or []:
            m = re.search('(?:opened|closed) \\S+ by (-?\\d+) cm', str(line))
            if m:
                return abs(int(m.group(1)))
        return None

    def fresh(objects, old, big=False):
        found = next((o for o in objects if o['id'] == old['id']), None)
        if found is not None:
            return found
        reach = 0.7 if big else 0.4
        cands = [o for o in objects if o.get('existence', 1.0) >= 0.5 and math.dist(o['position'][:2], old['position'][:2]) <= reach and (is_container(o) if is_container(old) else footprint(o) >= 0.35 if big else True)]
        return min(cands, key=lambda o: math.dist(o['position'][:2], old['position'][:2])) if cands else None

    async def closer(ego, obj, distance, big=False):
        objects = (await ego.summary())['objects']
        now = fresh(objects, obj, big=big)
        if now is None:
            near = [o for o in objects if o.get('existence', 1.0) >= 0.5 and footprint(o) >= 0.35 and (math.dist(o['position'][:2], obj['position'][:2]) <= 0.9)]
            now = min(near, key=lambda o: math.dist(o['position'][:2], obj['position'][:2])) if near else None
            if now is not None:
                ego.log(f"look closer: {obj['id']} is no longer tracked; looking at {now['id']} where it was")
                distance = max(distance, 0.55 + min((now.get('extentM') or now.get('sizeM'))[:2]) / 2)
        target = (now or obj)['id']
        try:
            await _view_target(ego, target, distance)
            return target
        except SkillError as exc:
            if 'not in the Ego state' not in str(exc):
                raise
            ego.log(f"look closer: {obj['id']} is no longer tracked ({str(exc)[:80]}); skipping this look")
            return None

    def container_of(objects, furniture):
        e = furniture.get('extentM') or furniture.get('sizeM')
        radius = max(0.9, max(e[0], e[1]) / 2 + 0.5)
        fx, fy = furniture['position'][:2]
        for floor in (0.5, 0.2):
            cands = [o for o in objects if is_container(o) and o.get('existence', 1.0) >= floor and (math.dist(o['position'][:2], [fx, fy]) < radius)]
            if cands:
                return min(cands, key=lambda o: math.dist(o['position'][:2], [fx, fy]))
        return None

    def top_z(furniture):
        e = furniture.get('extentM') or furniture.get('sizeM')
        return furniture['position'][2] + e[2] / 2

    def _plan_extent(o):
        size = o.get('extentM') or o.get('sizeM') or [0.0, 0.0]
        return (float(min(size[:2])), float(max(size[:2])))

    def _wall_gap(o, container):
        size = container.get('extentM') or container.get('sizeM')
        yaw = math.radians(container.get('yawDeg') or 0.0)
        dx = o['position'][0] - container['position'][0]
        dy = o['position'][1] - container['position'][1]
        lx = math.cos(yaw) * dx + math.sin(yaw) * dy
        ly = -math.sin(yaw) * dx + math.cos(yaw) * dy
        return min(size[0] / 2 - abs(lx), size[1] / 2 - abs(ly))

    def ghostlike(o, container, others):
        thin, long = _plan_extent(o)
        if thin < 0.035 and _wall_gap(o, container) < 0.05:
            return f'a thin sliver on the {container_label} wall'
        for b in others:
            if b['id'] == o['id']:
                continue
            if _plan_extent(b)[1] >= 1.5 * long and math.dist(o['position'][:2], b['position'][:2]) < 0.08:
                return f"a fragment beside the larger {kind(b)} {b['id']}"
        return None

    def contents(objects, container, furniture=None, held=None, log=None):
        def inside_container(obj):
            if furniture is not None:
                return in_container(obj, container, furniture)
            return obj.get("on") == container["id"]

        inside = [o for o in objects if inside_container(o) and o.get('existence', 1.0) >= 0.5 and (o['id'] != held) and (not is_container(o)) and (furniture is None or o['position'][2] - height(o) / 2 < top_z(furniture) - 0.03)]
        real = []
        for o in inside:
            why = ghostlike(o, container, inside)
            if why is None:
                real.append(o)
            elif log is not None:
                log(f"{kind(o)} {o['id']} in {container_label} {container['id']} left out: {why}")
        return sorted(real, key=area, reverse=True)

    def loose_items(objects, containers, held=None):
        out = []
        for o in objects:
            if o.get('existence', 1.0) < 0.5 or o['id'] == held or is_container(o):
                continue
            if excluded_labels and kind(o) in excluded_labels:
                continue
            if o.get('on') in containers or footprint(o) >= 0.35:
                continue
            if o['position'][2] - height(o) / 2 < 0.15:
                continue
            placed = tag_of(o) is not None or moved_by_robot(o)
            evidence = o.get('placementEvidence') or {}
            if not excluded_labels and evidence and footprint(o) < 0.35:
                placed = True
            if placed:
                out.append(o)
        return sorted(out, key=area, reverse=True)

    async def view_front(ego, furniture):
        yaw = math.radians(furniture.get('frontDeg', furniture.get('yawDeg') or 0.0))
        n = (math.cos(yaw), math.sin(yaw))
        e = furniture.get('extentM') or furniture.get('sizeM')
        half = furniture.get('frontHalfM') or e[0] / 2
        for extra in (0.0, 0.2, -0.15):
            x = furniture['position'][0] + n[0] * (half + VIEW_M + extra)
            y = furniture['position'][1] + n[1] * (half + VIEW_M + extra)
            receipt = await ego.predict('navigate', x=x, y=y, yaw=math.atan2(-n[1], -n[0]))
            if not receipt.get('withinRiskLimit'):
                continue
            try:
                job = await finish(ego, receipt)
            except SkillError as exc:
                ego.log(f'view front: {str(exc)[:100]}')
                continue
            if job.get('state') == 'succeeded':
                await _sleep(ego, 1.5)
                await ego.observe()
                return True
        await closer(ego, furniture, 1.0, big=True)
        return False

    async def open_container(ego, furniture, cat, refs=None, pulls=None):
        await view_front(ego, furniture)
        objects = (await ego.summary())['objects']
        furniture = fresh(objects, furniture, big=True) or furniture
        container = container_of(objects, furniture)
        if refs is not None and cat not in refs and (container is not None) and ((container.get('openingM') or 0.0) < 0.08):
            shut = panel_out(container, furniture)
            if shut is not None:
                refs[cat] = shut
                ego.log(f"{cat} {container_label} {container['id']} stands shut: its front panel reads {shut:.3f} m past the {cat} face; that is where the close must put it back")
        for distance in (0.95, 1.4, 1.15):
            if container is not None:
                break
            ego.log(f"no {container_label} seen at the {cat} {furniture['id']}: looking again from {distance} m")
            await closer(ego, furniture, distance, big=True)
            await _sleep(ego, 2.5)
            await ego.observe()
            objects = (await ego.summary())['objects']
            furniture = fresh(objects, furniture, big=True) or furniture
            container = container_of(objects, furniture)
        if container is None:
            raise SkillError(f'no {container_label} seen at the {cat}')
        slid = None
        for tries in range(3):
            if (container.get('openingM') or 0.0) >= 0.2:
                break
            receipt = await ego.predict('open', target=container['id'])
            if any(('already open' in str(i) for i in receipt.get('issues') or [])):
                break
            if not receipt.get('withinRiskLimit'):
                ego.log(f"open {container['id']}: {short(receipt)}")
                await closer(ego, container, 1.0)
                container = fresh((await ego.summary())['objects'], container) or container
                continue
            job = await finish(ego, receipt)
            if job.get('state') == 'succeeded':
                slid = slid_cm(job)
            ego.log(f"open {cat} {container_label} {container['id']}: {job.get('state')} {str(job.get('message'))[:80]} slid {slid_cm(job)} cm")
            await _sleep(ego, 1.5)
            container = fresh((await ego.summary())['objects'], container) or container
            if job.get('state') == 'succeeded':
                break
        if (container.get('openingM') or 0.0) < 0.15 and slid is not None:
            await closer(ego, container, 1.0)
            await _sleep(ego, 2.0)
            await ego.observe()
            container = fresh((await ego.summary())['objects'], container) or container
            if (container.get('openingM') or 0.0) < 0.15 and slid >= 15:
                ego.log(f"{cat} {container_label} {container['id']} still reads {container.get('openingM')} m open, but the open job slid it {slid} cm: trusting the job")
                container = dict(container, openingM=slid / 100.0)
        if (container.get('openingM') or 0.0) < 0.15:
            if closure.get('measured') and slid is not None and slid > 0:
                ego.log(f"open {cat} {container_label} {container['id']}: the pull stopped at {slid} cm; that is as far as it opens")
                container = dict(container, openingM=slid / 100.0)
            else:
                raise SkillError(f"could not open the {cat} {container_label} (opening {container.get('openingM')})")
        await closer(ego, container, 0.95)
        await _sleep(ego, 1.5)
        await ego.observe()
        objects = (await ego.summary())['objects']
        container, furniture = (fresh(objects, container) or container, fresh(objects, furniture, big=True) or furniture)
        if pulls is not None and slid is not None and (slid >= 15):
            pulls[cat] = slid / 100.0
            ego.log(f"{cat} {container_label} {container['id']}: this open pulled it {slid} cm (odometry); that is what the close has to push back")
        if refs is not None and cat in refs and (slid is not None) and (slid >= 15):
            now = panel_out(container, furniture)
            pulled = None if now is None else now - refs[cat]
            if pulled is None or pulled < slid / 100.0 - 0.1:
                ego.log(f"{cat} {container_label}: the pull slid {slid} cm but its front panel moved {('n/a' if pulled is None else f'{pulled:.3f}')} m past the shut reading: that reading was not a shut {container_label}; dropping it")
                refs.pop(cat, None)
        return (container, furniture)

    def back_spot(container):
        yaw = math.radians(container.get('frontDeg', container.get('yawDeg') or 0.0))
        half = container.get('frontHalfM') or (container.get('extentM') or container.get('sizeM'))[0] / 2
        return [round(container['position'][0] - math.cos(yaw) * half * 0.45, 3), round(container['position'][1] - math.sin(yaw) * half * 0.45, 3)]

    def _lateral_half(container):
        size = container.get('extentM') or container.get('sizeM')
        _, half = _front(container)
        a, b = (float(size[0]), float(size[1]))
        return (b if abs(a - 2 * half) <= abs(b - 2 * half) else a) / 2

    def overhang(container, furniture):
        if furniture is None:
            return 0.0
        panel = panel_out(container, furniture)
        if panel is None:
            return 0.0
        return max(0.0, panel - float(container.get('openingM') or 0.0))

    def container_spots(container, others, item, furniture=None):
        n, half = _front(container)
        t = (-n[1], n[0])
        r = max(footprint(item), 0.06) / 2
        lat = max(0.0, _lateral_half(container) - 0.035 - r)
        opening = float(container.get('openingM') or 0.25)
        front = half - overhang(container, furniture) - FRONT_KEEP_M - r
        back = max(half - opening, -half) + 0.03 + r
        if back > front:
            back = front
        cands = []
        for i in range(3):
            along = front + (back - front) * i / 2
            for j in (-1, 0, 1):
                x = container['position'][0] + n[0] * along + t[0] * lat * j
                y = container['position'][1] + n[1] * along + t[1] * lat * j
                gap = min((math.dist([x, y], o['position'][:2]) - r - (footprint(o) + 0.03) / 2 for o in others), default=1.0)
                back_bonus = (0.02 if height(item) >= TALL_M else 0.015) * i
                cands.append((round(gap + back_bonus - 0.005 * abs(j), 4), [round(x, 3), round(y, 3)]))
        cands.sort(key=lambda c: -c[0])
        return [c[1] for c in cands]

    def aside_spots(top, n=6):
        size = top.get('extentM') or top.get('sizeM')
        yaw = math.radians(top.get('yawDeg') or 0.0)
        ux, uy = (math.cos(yaw), math.sin(yaw))
        long_x = size[0] >= size[1]
        hl, hs = (max(size[0], size[1]) / 2, min(size[0], size[1]) / 2)
        out = []
        for c in (-0.12, 0.12):
            for a in (-0.3, 0.0, 0.3):
                a2, c2 = (a * min(1.0, (hl - 0.15) / 0.3), c * min(1.0, max(0.0, hs - 0.15) / 0.12))
                lx, ly = (a2, c2) if long_x else (c2, a2)
                out.append([round(top['position'][0] + ux * lx - uy * ly, 3), round(top['position'][1] + uy * lx + ux * ly, 3)])
        return out[:n]

    def centre_spot(container):
        return [round(container['position'][0], 3), round(container['position'][1], 3)]

    def _front(container):
        yaw = math.radians(container.get('frontDeg', container.get('yawDeg') or 0.0))
        half = container.get('frontHalfM') or (container.get('extentM') or container.get('sizeM'))[0] / 2
        return ((math.cos(yaw), math.sin(yaw)), half)

    def panel_out(container, furniture):
        n, half = _front(container)
        fn, fhalf = _front(furniture)
        if n[0] * fn[0] + n[1] * fn[1] < 0.5:
            return None
        face = furniture['position'][0] * n[0] + furniture['position'][1] * n[1] + fhalf
        front = container['position'][0] * n[0] + container['position'][1] * n[1] + half
        return round(front - face, 4)

    def container_floor(container):
        size = container.get('extentM') or container.get('sizeM')
        return container['position'][2] - (size[2] / 2 if len(size) > 2 else 0.115)

    def below_floor(o, container):
        drop = container_floor(container) - (o['position'][2] - height(o) / 2)
        return round(drop, 3) if drop > 0.05 else None

    def sticks_out(o, container, furniture):
        if o['position'][2] + height(o) / 2 > top_z(furniture) - 0.015:
            return f'above the {container_label}'
        n, half = _front(container)
        along = (o['position'][0] - container['position'][0]) * n[0] + (o['position'][1] - container['position'][1]) * n[1]
        if along + footprint(o) / 2 > half - 0.01:
            return f'past the {container_label} front'
        drop = below_floor(o, container)
        if drop is not None:
            return f'{drop:.3f} m below the {container_label} floor, off it in the carcass'
        return None

    def catch_gap(o, container):
        n, half = _front(container)
        along = (o['position'][0] - container['position'][0]) * n[0] + (o['position'][1] - container['position'][1]) * n[1]
        return half - along + footprint(o) / 2

    async def push(ego, container, extra):
        receipt = await ego.predict('close', target=container['id'], **extra)
        issues = ' '.join((str(i) for i in receipt.get('issues') or []))
        if not receipt.get('withinRiskLimit'):
            return (None, issues or short(receipt))
        try:
            return (await finish(ego, receipt), issues)
        except SkillError as exc:
            return (None, str(exc)[:120])

    async def put_down_held(ego, container, why):
        summary = await ego.summary()
        held = summary['self'].get('holding')
        if held is None:
            return
        ego.log(f'still holding {held} after {why}: setting it down')
        if release_labels:
            released = [o['id'] for o in summary['objects'] if kind(o) in release_labels and (not is_container(o))]
        else:
            released = [o['id'] for o in summary['objects'] if o.get('existence', 1.0) >= 0.5 and footprint(o) >= 0.35 and (not is_container(o))]
        targets = ([container['id']] if container is not None else []) + released
        for tid in targets:
            for extra in ({'clearance': 0.0}, {}):
                receipt = await ego.predict('place', on=tid, **extra)
                if not receipt.get('withinRiskLimit'):
                    continue
                try:
                    job = await finish(ego, receipt)
                except SkillError as exc:
                    ego.log(f'put down {held} on {tid}: {str(exc)[:80]}')
                    continue
                if (await ego.summary())['self'].get('holding') is None:
                    ego.log(f"put {held} down on {tid}: {job.get('state')}")
                    return
        ego.log(f'could not put {held} down anywhere')

    async def read_out(ego, container, furniture, cat, ref=None):
        await view_front(ego, furniture)
        await _sleep(ego, 1.0)
        await ego.observe()
        objects = (await ego.summary())['objects']
        furniture = fresh(objects, furniture, big=True) or furniture
        container = container_of(objects, furniture) or container
        opening = container.get('openingM')
        panel = panel_out(container, furniture)
        out = None if panel is None or ref is None else round(panel - ref, 3)
        worst = max([v for v in (opening, out) if v is not None], default=None)
        ego.log(f"{cat} {container_label} {container['id']} stands out: openingM {opening}, panel past the shut panel {('n/a' if out is None else f'{out:.3f}')} m (panel {panel}, shut {ref})")
        return (worst, opening, out, panel, container, furniture)

    async def close_container(ego, container, furniture, cat, ref=None, pulls=None):
        await put_down_held(ego, container, 'the moves')
        await reseat(ego, fresh((await ego.summary())['objects'], container) or container, furniture)
        reseats = stalls = pushes = confirms = 0
        worst, opening, out, panel, container, furniture = await read_out(ego, container, furniture, cat, ref)
        panel_prev = panel
        for _ in range(MAX_PUSHES):
            objects = (await ego.summary())['objects']
            furniture = fresh(objects, furniture, big=True) or furniture
            container = container_of(objects, furniture) or container
            if pushes == 0:
                pulled = None if pulls is None else pulls.get(cat)
                floor = panel if pulled is None else None
                want = max([v for v in (pulled, worst, floor) if v is not None], default=None)
                first = {} if want is None else {'distance': round(min(0.37, want + OVERSHOOT_M), 3)}
                if want is not None:
                    ego.log(f"close {cat} {container_label} {container['id']}: pushing {first['distance']} m -- the furthest of the {('n/a' if pulled is None else f'{pulled:.2f}')} m the open pulled it and the {('n/a' if worst is None else f'{worst:.2f}')} m it reads out, plus {OVERSHOOT_M:.2f} m into its stop")
                job, issues = await push(ego, container, first)
                if job is None and 'end pose' in issues:
                    ego.log(f"close {cat} {container_label} {container['id']}: {issues[:100]}; pushing in shorter strokes")
                    for stroke in (max(0.08, (container.get('openingM') or 0.3) - 0.1), 0.15, 0.08):
                        job, short_issues = await push(ego, container, {'distance': round(stroke, 3)})
                        if job is not None:
                            break
                        ego.log(f"close {cat} {container_label} {container['id']} by {stroke:.2f} m: {short_issues[:100]}")
            else:
                want = HOME_PUSH_M if not worst else min(0.34, max(HOME_PUSH_M, worst + 0.02))
                job, issues = await push(ego, container, {'distance': round(want, 3)})
            pushes += 1
            if job is None and 'already closed' not in issues:
                ego.log(f"close {cat} {container_label} {container['id']} push {pushes}: {issues[:120]}")
            worst, opening, out, panel, container, furniture = await read_out(ego, container, furniture, cat, ref)
            moved = None if panel is None or panel_prev is None else abs(panel_prev - panel)
            panel_prev = panel
            refused = job is None and 'already closed' not in (issues or '')
            if not refused:
                stalls = stalls + 1 if moved is not None and moved < STALL_M else 0
            ego.log(f"close {cat} {container_label} {container['id']} push {pushes}: base slid {slid_cm(job)} cm, the {container_label}'s front moved {('n/a' if moved is None else f'{moved:.3f}')} m ({stalls} still in a row)")
            shut = worst is None or worst <= SHUT_M
            artefact = out is not None and out < -STALL_M
            if artefact:
                ego.log(f"close {cat} {container_label} {container['id']}: its front panel reads {out:.3f} m BEHIND where it stood shut; that is the track following the push, not the {container_label} sliding")
            confirms = confirms + 1 if shut and job is not None and (moved is None or moved < STALL_M or artefact) else 0
            if confirms >= STALLS_HOME:
                return (True, worst)
            if stalls >= STALLS_HOME and out is not None and (out <= PANEL_HOME_M):
                ego.log(f"close {cat} {container_label} {container['id']}: openingM reads {opening}, but its front panel sits {out:.3f} m from where it stood shut and {stalls} pushes did not move it: home")
                return (True, out)
            if stalls >= STALLS_HOME and reseats >= MAX_RESEATS:
                if closure.get('measured') and (worst is None or worst <= SHUT_M):
                    ego.log(f"close {cat} {container_label} {container['id']}: the panel stopped moving after {pushes} pushes: shut")
                    return (True, worst)
                shown = 'n/a' if worst is None else f'{worst:.3f}'
                ego.log(f"close {cat} {container_label} {container['id']}: reads {shown} m out, {stalls} pushes in a row did not move it and its contents were re-seated {reseats}x: not shut")
                return (False, worst)
            if stalls >= STALLS_HOME:
                reseats += 1
                ego.log(f'{cat} {container_label} stops {worst:.3f} m out and no push moves it: re-opening to re-seat what catches ({reseats} of {MAX_RESEATS})')
                container, furniture = await open_container(ego, furniture, cat, pulls=pulls)
                await reseat(ego, container, furniture, catch=worst)
                stalls = pushes = confirms = 0
                panel_prev = None
        return (False, worst)

    async def reseat(ego, container, furniture, catch=None):
        objects = (await ego.summary())['objects']
        inside = contents(objects, container, furniture)
        inside += [o for o in objects if item_like(o, container) and in_container(o, container, furniture) and (not ghost_tagged(o)) and (o['id'] not in {x['id'] for x in inside}) and (ghostlike(o, container, inside) is None)]
        out = [(o, sticks_out(o, container, furniture)) for o in inside]
        picks = [(o, why) for o, why in out if why is not None][:2]
        if catch is not None and inside:
            best = min(inside, key=lambda o: abs(catch_gap(o, container) - catch))
            if abs(catch_gap(best, container) - catch) <= 0.08 and best['id'] not in [o['id'] for o, _ in picks]:
                picks.append((best, f'its back face is {catch_gap(best, container):.2f} m from the front, where the {container_label} stopped'))
            elif not picks:
                tallest = max(inside, key=height)
                picks.append((tallest, f'the tallest item, the {container_label} stopped at no item'))
        for o, why in picks[:2]:
            ego.log(f"{kind(o)} {o['id']} catches ({why}); placing it again, squared to the {container_label}")
            extra = {'spot': container_spots(container, [x for x in inside if x['id'] != o['id']], o, furniture)[0]}
            try:
                await _transfer(ego, object=o['id'], on=container['id'], hint=brief(o), on_hint=brief(container), clearance=0.005, square=True, attempts=2, **extra)
            except SkillError as exc:
                ego.log(f"re-seat {o['id']}: {str(exc)[:120]}")
            await put_down_held(ego, container, f"re-seating {o['id']}")

    def _tags(o):
        return [a for a in o.get('affordances') or [] if isinstance(a, str)]

    async def add_tag(ego, oid, tag, drop_prefix=None):
        o = next((x for x in (await ego.summary())['objects'] if x['id'] == oid), None)
        if o is None or tag in _tags(o):
            return
        keep = [a for a in o.get('affordances') or [] if not (drop_prefix and isinstance(a, str) and a.startswith(drop_prefix))]
        try:
            await ego.annotate(oid, affordances=keep + [tag])
        except Exception as exc:
            ego.log(f'tag {oid} {tag}: {str(exc)[:80]}')

    async def tag_by_id(ego, oid, dest):
        await add_tag(ego, oid, TAG + dest, drop_prefix=TAG)

    async def furniture_category(ego, name):
        name = str(name).strip()
        if not re.match('^e:\\d+$', name):
            return name
        objects = (await ego.summary())['objects']
        obj = next((o for o in objects if o['id'] == name), None)
        if obj is None:
            try:
                await _locate_by_id(ego, name)
            except SkillError:
                pass
            objects = (await ego.summary())['objects']
            obj = next((o for o in objects if o['id'] == name), None)
        if obj is None:
            raise SkillError(f'{name} is not in the Ego state; pass furniture categories, e.g. ["support", "support"]')
        if is_container(obj):
            return obj['id']
        return kind(obj)

    async def mark_ghost(ego, oid):
        await add_tag(ego, oid, GHOST_TAG)

    async def unmark_ghost(ego, oid):
        o = next((x for x in (await ego.summary())['objects'] if x['id'] == oid), None)
        if o is None or GHOST_TAG not in _tags(o):
            return
        try:
            await ego.annotate(oid, affordances=[a for a in o.get('affordances') or [] if a != GHOST_TAG])
        except Exception as exc:
            ego.log(f'clear the ghost tag on {oid}: {str(exc)[:80]}')

    def ghost_tagged(o):
        return GHOST_TAG in (o.get('affordances') or [])

    def fit_limit(container):
        size = container.get('extentM') or container.get('sizeM') or ()
        dims = []
        for value in list(size)[:2]:
            try:
                number = float(value)
            except (TypeError, ValueError):
                continue
            if math.isfinite(number) and number > 0:
                dims.append(number)
        return min(dims) if dims else None

    def item_like(o, container=None):
        limit = fit_limit(container) if isinstance(container, dict) else None
        if limit is not None:
            fit_span['hi'] = limit if fit_span['hi'] is None else min(fit_span['hi'], limit)
        hi = limit if limit is not None else fit_span['hi']
        try:
            wide = footprint(o)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(wide) or (hi is not None and wide > hi):
            return False
        return o.get('existence', 1.0) >= 0.5 and (not is_container(o)) and (kind(o) not in content_excluded_labels)

    def completion_tag(objects, fa, fb):
        found = []
        for host in (fa, fb):
            container = host if is_container(host) else container_of(objects, host)
            if container is None:
                continue
            for obj in objects:
                if not item_like(obj, container):
                    continue
                if obj.get('on') == container['id'] or in_container(obj, container, host):
                    found.append(obj['id'])
        pair = ','.join(sorted((fa['id'], fb['id'])))
        return f"{DONE_TAG}:{pair}:{','.join(sorted(set(found)))}"

    def already_swapped(objects, fa, fb):
        def tags(host):
            current = next((obj for obj in objects if obj.get('id') == host['id']), host)
            return [item for item in (current.get('affordances') or []) if isinstance(item, str)]

        left, right = (tags(fa), tags(fb))
        specific_left = [item for item in left if item.startswith(DONE_TAG + ':')]
        specific_right = [item for item in right if item.startswith(DONE_TAG + ':')]
        tag = completion_tag(objects, fa, fb)
        if tag in specific_left and tag in specific_right:
            return True
        return DONE_TAG in left and DONE_TAG in right and (not specific_left) and (not specific_right)

    async def mark_done(ego, ids, objects):
        hosts = [obj for oid in ids for obj in objects if obj.get('id') == oid]
        if len(hosts) != 2:
            return
        tag = completion_tag(objects, hosts[0], hosts[1])
        for oid in ids:
            await add_tag(ego, oid, tag)

    def in_container(o, container, furniture):
        if o['position'][2] - height(o) / 2 >= top_z(furniture) - 0.03:
            return False
        if o.get('on') == container['id']:
            return True
        size = container.get('extentM') or container.get('sizeM')
        yaw = math.radians(container.get('yawDeg') or 0.0)
        dx, dy = (o['position'][0] - container['position'][0], o['position'][1] - container['position'][1])
        lx, ly = (math.cos(yaw) * dx + math.sin(yaw) * dy, -math.sin(yaw) * dx + math.cos(yaw) * dy)
        bottom = container['position'][2] - (size[2] / 2 if len(size) > 2 else 0.12)
        return abs(lx) <= size[0] / 2 + 0.01 and abs(ly) <= size[1] / 2 + 0.01 and (o['position'][2] >= bottom - 0.03)

    def on_surface_of(o, top):
        size = top.get('extentM') or top.get('sizeM')
        return o.get('on') == top['id'] or (math.dist(o['position'][:2], top['position'][:2]) <= max(size[0], size[1]) / 2 and o['position'][2] - height(o) / 2 >= top_z(top) - 0.05)

    def seen_since(o, t0, t1):
        if t0 is None or t1 is None or o.get('lastSeenAgoS') is None:
            return True
        return t1 - float(o['lastSeenAgoS']) >= t0 - 0.5

    def aside_points(o):
        out = []
        for a in _tags(o):
            if a.startswith(ASIDE):
                try:
                    x, y = (float(v) for v in a[len(ASIDE):].split(','))
                    out.append([x, y])
                except ValueError:
                    continue
        return out

    async def swap(ego, ca, cb, aside_cat):
        fa = await (_locate_by_id(ego, ca) if _track_id(str(ca)) else _locate_track(ego, ca))
        fb = await (_locate_by_id(ego, cb) if _track_id(str(cb)) else _locate_track(ego, cb))
        seen = (await ego.summary())['objects']
        objects = {o['id']: o for o in seen}
        if already_swapped(seen, fa, fb):
            ego.log('this swap already finished and was verified; not repeating it')
            return {'alreadyDone': True, 'closed': True, 'done': f'SWAP DONE, DO NOT REPEAT: this swap already finished and both {container_label}s were verified shut in an earlier call. Report the stage done now.'}
        tops = []
        for cat in staging_categories:
            try:
                if _track_id(str(cat)):
                    top = await _locate_by_id(ego, str(cat))
                else:
                    top = await _locate_track(ego, cat, explore='never')
            except SkillError:
                continue
            if top['id'] not in [t['id'] for t in tops] and (not is_container(top)):
                tops.append(top)
        # The caller's staging support is first. The two container hosts are the same fallback
        # surfaces the exchange uses when that support has no room.
        def carrier(track):
            if not is_container(track):
                return track
            if support_labels:
                hosts = [o for o in seen if kind(o) in support_labels and o.get('existence', 1.0) >= 0.5 and (not is_container(o))]
            else:
                hosts = [o for o in seen if o.get('existence', 1.0) >= 0.5 and footprint(o) >= 0.35 and (not is_container(o))]
            if not hosts or not track.get('position'):
                return None
            return min(hosts, key=lambda o: math.dist(o['position'][:2], track['position'][:2]))

        for host in (fa, fb):
            surface = carrier(host)
            if surface is not None and surface['id'] not in [t['id'] for t in tops] and (not is_container(surface)):
                tops.append(surface)
        if not tops:
            tops = [fa]
        aside_top = tops[0]
        furn = {ca: fa, cb: fb}

        def furniture_now(objects, cat):
            f = furn[cat]
            now = next((o for o in objects if o['id'] == f['id'] and o.get('existence', 1.0) >= 0.5 and (math.dist(o['position'][:2], f['position'][:2]) <= 0.5)), None)
            if now is None:
                near = [o for o in objects if o.get('existence', 1.0) >= 0.5 and footprint(o) >= 0.35 and (not is_container(o)) and (math.dist(o['position'][:2], f['position'][:2]) <= 0.7)]
                now = min(near, key=lambda o: (kind(o) != cat, math.dist(o['position'][:2], f['position'][:2]))) if near else f
            furn[cat] = now
            return now

        def emptied_tag(a, b):
            return f"swap-emptied:{','.join(sorted((a['id'], b['id'])))}"

        def state(objects):
            a = furniture_now(objects, ca)
            b = furniture_now(objects, cb)
            tag = emptied_tag(a, b)
            return (tag in _tags(a), tag in _tags(b))
        stats = {'aside': 0, 'intoFirst': 0, 'intoSecond': 0, 'ghosts': [], 'left': [], 'owed': {}}
        shut_refs = {}
        pulls = {}
        held_first = {}
        taken_at = []

        def near_taken(o):
            return any((math.dist(o['position'][:2], p[:2]) <= 0.08 for p in taken_at))
        fails = {}
        moved_ids = set()

        async def container_view(cat, views=VIEWS):
            summary = await ego.summary()
            t0 = summary.get('t')
            f = furniture_now(summary['objects'], cat)
            d = container_of(summary['objects'], f)
            for dist, side in views:
                target = (d or f)['id']
                try:
                    await _view_target(ego, target, dist, side)
                except SkillError as exc:
                    ego.log(f'view of the {cat} {container_label}: {str(exc)[:80]}')
                await _sleep(ego, 1.0)
                await ego.observe()
                summary = await ego.summary()
                f = furniture_now(summary['objects'], cat)
                d = container_of(summary['objects'], f) or d
            if d is None:
                raise SkillError(f'no {container_label} seen at the {cat}')
            objects, t1 = (summary['objects'], summary.get('t'))
            cands = [o for o in objects if item_like(o, d) and in_container(o, d, f) and (not ghost_tagged(o))]
            items = []
            stale = [o for o in cands if not seen_since(o, t0, t1) and near_taken(o)]
            for o in stale:
                ego.log(f"{kind(o)} {o['id']} in the {cat} {container_label} not seen in the fresh views, where an item was taken from: a stale copy")
            cands = [o for o in cands if o not in stale]
            for o in cands:
                why = ghostlike(o, d, cands)
                if why is not None:
                    ego.log(f"{kind(o)} {o['id']} in the {cat} {container_label} left out: {why}")
                    continue
                items.append(o)
            return (sorted(items, key=area, reverse=True), d, f)

        async def ensure_open(cat):
            objects = (await ego.summary())['objects']
            f = furniture_now(objects, cat)
            d = container_of(objects, f)
            if d is not None and (d.get('openingM') or 0.0) >= 0.15:
                return (d, f)
            d, f = await open_container(ego, f, cat, refs=shut_refs, pulls=pulls)
            furn[cat] = f
            return (d, f)

        async def settle_check(res, into, o):
            on_cat, d = into
            await _sleep(ego, 1.0)
            await ego.observe()
            objects = (await ego.summary())['objects']
            now = next((x for x in objects if x['id'] == res['object']), None)
            f = furniture_now(objects, on_cat)
            d = container_of(objects, f) or d
            floor = container_floor(d)
            if now is None:
                return res
            stands = now['position'][2] - height(now) / 2 - floor
            if -0.05 <= stands <= 0.045:
                return res
            others = [x for x in objects if item_like(x, d) and in_container(x, d, f) and (x['id'] != now['id'])]
            spots = container_spots(d, others, now, f)
            ego.log(f"{kind(now)} {now['id']} stands {stands:+.3f} m from the {on_cat} {container_label} floor ({('on another item?' if stands > 0 else 'dropped off the floor into the carcass?')}): setting it down again at {spots[0]}")
            try:
                again = await _transfer(ego, object=now['id'], on=d['id'], hint=brief(now), on_hint=brief(d), spot=spots[0], clearance=0.01, square=True, attempts=2)
                if again and again.get('object'):
                    moved_ids.add(again['object'])
                return again or res
            except SkillError as exc:
                ego.log(f"setting {now['id']} down again: {str(exc)[:120]}")
                await put_down_held(ego, d, f"re-placing {now['id']}")
                return res

        async def carry(o, on_cat, region, extra, note, source=None):
            summary = await ego.summary()
            if summary['self'].get('holding') is not None:
                await put_down_held(ego, None, 'an earlier step')
            objects = summary['objects']
            xy, radius = region
            below = None
            if source is not None:
                below = top_z(furniture_now(objects, source)) - 0.03
            never = sorted({x['id'] for x in objects if x['id'] != o['id'] and (not is_container(x)) and (footprint(x) < 0.35) and (math.dist(x['position'][:2], xy[:2]) > radius or (below is not None and x['position'][2] - height(x) / 2 >= below))} | moved_ids - {o['id']})
            if on_cat is None:
                kw = {'on': aside_top['id'], 'alternates': [t['id'] for t in tops[1:]], 'clearance': 0.03}
                top = next((x for x in objects if x['id'] == aside_top['id']), aside_top)
                used = aside_points(top)
                free = [p for p in aside_spots(top) if all((math.dist(p, q) > 0.15 for q in used)) and all((math.dist(p, x['position'][:2]) > 0.12 for x in objects if item_like(x) and x['id'] != o['id'] and on_surface_of(x, top)))]
                if free:
                    kw['spot'] = free[0]
                into = None
            else:
                d, f = await ensure_open(on_cat)
                into = (on_cat, d)
                kw = {'on': d['id'], 'on_hint': brief(d), 'clearance': 0.01, 'square': True}
                inside_now = [x for x in objects if item_like(x, d) and in_container(x, d, f) and (x['id'] != o['id'])]
                kw['spot'] = container_spots(d, inside_now, o, f)[0]
            def owe(obj):
                into_index = 1 if on_cat is None or on_cat == cb else 0
                stats['owed'][obj['id']] = {'object': obj['id'], 'into': into_index}

            kw.update(extra)
            for tries in range(3):
                try:
                    res = await _transfer(ego, object=o['id'], hint=brief(o), exclude=never, attempts=2, **kw)
                    if res and res.get('object'):
                        moved_ids.add(res['object'])
                    taken_at.append(list(o['position']))
                    if into is not None and res and res.get('object') and (tries == 0):
                        res = await settle_check(res, into, o)
                    stats['owed'].pop(o['id'], None)
                    return res
                except SkillError as exc:
                    text = str(exc)
                    back = into[1] if into else None
                    if back is None and source is not None:
                        back = container_of((await ego.summary())['objects'], furniture_now((await ego.summary())['objects'], source))
                    await put_down_held(ego, back, f"moving {o['id']}")
                    if 'phantom track' in text or 'not in the Ego state' in text:
                        ego.log(f"{note}: {kind(o)} {o['id']} is gone (a phantom or stale track)")
                        stats['ghosts'].append(kind(o))
                        return None
                    picks = text.split('attempts:', 1)[-1]
                    if "'place'" not in picks and any((k in picks for k in ('grasp missed', 'no feasible approach', 'take those out first', 'is not graspable'))):
                        fails[o['id']] = fails.get(o['id'], 0) + 1
                        if fails[o['id']] >= 3:
                            ego.log(f"{note}: {kind(o)} {o['id']} could not be picked again ({picks[:120]}); marked a ghost")
                            stats['ghosts'].append(kind(o))
                            await mark_ghost(ego, o['id'])
                            owe(o)
                        else:
                            ego.log(f"{note}: {kind(o)} {o['id']} could not be picked ({picks[:120]}); the next look decides whether it is real")
                        return None
                    if into is None or tries == 2:
                        ego.log(f"{note}: {kind(o)} {o['id']} not moved ({text[:160]})")
                        stats['left'].append(kind(o))
                        owe(o)
                        return None
                    ego.log(f"{note}: placing {kind(o)} {o['id']} into the {on_cat} {container_label} failed ({text[:120]}); opening it wider and placing again")
                    try:
                        d, f = await open_container(ego, furn[on_cat], on_cat, refs=shut_refs, pulls=pulls)
                        furn[on_cat] = f
                    except SkillError as open_exc:
                        ego.log(f"{note}: re-open {on_cat} {container_label}: {str(open_exc)[:80]}")
                        _, d, _ = await container_view(on_cat, views=((0.95, None),))
                    into = (on_cat, d)
                    kw.update(on=d['id'], on_hint=brief(d), clearance=0.0)
                    spots = container_spots(d, [x for x in (await ego.summary())['objects'] if item_like(x, d) and in_container(x, d, furn[on_cat]) and (x['id'] != o['id'])], o, furn[on_cat])
                    kw.update(spot=spots[min(tries + 1, len(spots) - 1)])
                    if tries == 1:
                        kw.pop('spot', None)
            return None

        async def resume_left(work):
            owed = [dict(item) for item in work.get('deliver') or [] if isinstance(item, dict) and item.get('object')]
            close_idx = []
            for index in work.get('close') or []:
                if index in (0, 1, '0', '1'):
                    close_idx.append(int(index))
            still = []
            for item in owed:
                summary = await ego.summary()
                obj = next((o for o in summary['objects'] if o['id'] == item['object']), None)
                if obj is None:
                    ego.log(f"resume: {item['object']} is not in the scene")
                    continue
                into = 0 if int(item.get('into', 0)) == 0 else 1
                cat = ca if into == 0 else cb
                furniture = furniture_now(summary['objects'], cat)
                container = container_of(summary['objects'], furniture)
                if container is not None and in_container(obj, container, furniture):
                    floor = container_floor(container)
                    stands = obj['position'][2] - height(obj) / 2 - floor
                    if -0.05 <= stands <= 0.045:
                        continue
                try:
                    res = await carry(obj, cat, (obj['position'], 0.6), {}, 'resume')
                except SkillError as exc:
                    ego.log(f"resume: {item['object']} not delivered ({str(exc)[:80]})")
                    res = None
                if res is None:
                    still.append({'object': item['object'], 'into': into})
            indices = list(close_idx)
            if owed:
                for index in (0, 1):
                    if index not in indices:
                        indices.append(index)
            recorded = {}
            for key, value in (work.get('openings') or {}).items():
                try:
                    recorded[str(int(key))] = float(value)
                except (TypeError, ValueError):
                    continue
            not_shut = []
            fresh_openings = {}
            unchanged_indices = []
            for index in indices:
                cat = ca if index == 0 else cb
                objects = (await ego.summary())['objects']
                furniture = furniture_now(objects, cat)
                container = container_of(objects, furniture)
                if container is None:
                    container, furniture = await ensure_open(cat)
                closed, opening = await close_container(ego, container, furniture, cat, ref=shut_refs.get(cat), pulls=pulls)
                if not closed:
                    not_shut.append(index)
                    ego.log(f"resume: the {cat} {container_label} still reads open ({opening} m)")
                    if isinstance(opening, (int, float)) and math.isfinite(opening):
                        fresh_openings[str(index)] = float(opening)
                        prior = recorded.get(str(index))
                        if prior is not None and abs(float(opening) - prior) <= STALL_M and float(opening) > SHUT_M:
                            unchanged_indices.append(index)
            result = {'moved': 0, 'setAside': 0, 'intoFirst': 0, 'intoSecond': 0, 'closed': not still and not not_shut, 'pending': {'deliver': still, 'close': not_shut, 'openings': fresh_openings}}
            result['unchanged'] = bool(not_shut and (not still) and recorded and len(unchanged_indices) == len(not_shut))
            if result['closed']:
                current = (await ego.summary())['objects']
                await mark_done(ego, [furniture_now(current, c)['id'] for c in (ca, cb)], current)
                result['done'] = f"SWAP DONE, DO NOT REPEAT: the remaining contents are in their {container_label}s and both {container_label}s are verified shut. Report the stage done now."
            else:
                for obj in (await ego.summary())['objects']:
                    if ghost_tagged(obj):
                        await unmark_ghost(ego, obj['id'])
            return result

        if spec.get('resume'):
            return await resume_left(spec['resume'])
        summary = await ego.summary()
        held = summary['self'].get('holding')
        a_done, b_done = state(summary['objects'])
        ego.log(f'resume state: {ca} {container_label} emptied={a_done}, {cb} {container_label} emptied={b_done}')
        if held is not None:
            ego.log(f'holding {held} at the start: setting it down first')
            if a_done and (not b_done):
                d, _ = await ensure_open(ca)
                await put_down_held(ego, d, 'an earlier call')
            elif a_done and b_done:
                d, _ = await ensure_open(cb)
                await put_down_held(ego, d, 'an earlier call')
            else:
                res = await _transfer(ego, object=held, on=aside_top['id'], alternates=[t['id'] for t in tops[1:]])
                if res and res.get('object') and res.get('position'):
                    await tag_by_id(ego, res['object'], cb)
                    await add_tag(ego, aside_top['id'], f"{ASIDE}{res['position'][0]:.3f},{res['position'][1]:.3f}")
        if not a_done:
            await ensure_open(ca)
            await ensure_open(cb)
            emptied = False
            for rnd in range(1, 4):
                items, da, fa_now = await container_view(ca, views=VIEWS[:1])
                ego.log(f"step 1 round {rnd}: {ca} {container_label} holds {[(kind(o), o['id'], round(footprint(o), 2)) for o in items]}")
                held_first[ca] = max(held_first.get(ca, 0), len(items) + (stats['aside'] if rnd > 1 else 0))
                if not items:
                    emptied = True
                    break
                for o in items[:5]:
                    res = await carry(o, None, (o['position'], 0.6), {}, f'step 1 round {rnd}', source=ca)
                    if res is None:
                        continue
                    stats['aside'] += 1
                    at = res.get('position') or o.get('position')
                    if res.get('object'):
                        await tag_by_id(ego, res['object'], cb)
                    await add_tag(ego, aside_top['id'], f'{ASIDE}{at[0]:.3f},{at[1]:.3f}')
            if emptied:
                current = (await ego.summary())['objects']
                a = furniture_now(current, ca)
                b = furniture_now(current, cb)
                await add_tag(ego, a['id'], emptied_tag(a, b))
        moved_ids.clear()
        if not b_done:
            await ensure_open(ca)
            emptied = False
            for rnd in range(1, 4):
                await ensure_open(cb)
                items, db, fb_now = await container_view(cb, views=VIEWS[:1])
                ego.log(f"step 2 round {rnd}: {cb} {container_label} holds {[(kind(o), o['id'], round(footprint(o), 2)) for o in items]}")
                held_first[cb] = max(held_first.get(cb, 0), len(items) + (stats['intoFirst'] if rnd > 1 else 0))
                if not items:
                    emptied = True
                    break
                for o in items[:5]:
                    res = await carry(o, ca, (o['position'], 0.6), {}, f'step 2 round {rnd}', source=cb)
                    if res is not None:
                        stats['intoFirst'] += 1
                        if res.get('object'):
                            await tag_by_id(ego, res['object'], ca)
            if emptied:
                current = (await ego.summary())['objects']
                a = furniture_now(current, ca)
                b = furniture_now(current, cb)
                await add_tag(ego, b['id'], emptied_tag(a, b))
        moved_ids.clear()
        for rnd in range(1, 4):
            summary = await ego.summary()
            objects = summary['objects']
            top = next((o for o in objects if o['id'] == aside_top['id']), aside_top)
            points = aside_points(top)
            t0 = summary.get('t')
            await closer(ego, top, 1.1, big=True)
            await _sleep(ego, 1.0)
            await ego.observe()
            summary = await ego.summary()
            objects, t1 = (summary['objects'], summary.get('t'))
            containers_now = {d['id'] for d in objects if is_container(d)}
            pending = []
            for o in objects:
                if not item_like(o) or ghost_tagged(o) or (o['id'] in moved_ids):
                    continue
                # A missing support link still leaves the piece in the container's footprint.
                stored = o.get('on') in containers_now or any((is_container(d) and in_container(o, d, top) for d in objects))
                if stored:
                    continue
                if o['position'][2] - height(o) / 2 < 0.15:
                    continue
                tagged = tag_of(o) == cb
                at_spot = any((math.dist(o['position'][:2], p) <= 0.12 for p in points))
                if not (tagged or at_spot):
                    continue
                if not seen_since(o, t0, t1) and near_taken(o):
                    continue
                pending.append(o)
            pending.sort(key=area, reverse=True)
            ego.log(f"step 3 round {rnd}: set aside, for the {cb} {container_label}: {[(kind(o), o['id']) for o in pending]}")
            if not pending:
                break
            for o in pending[:5]:
                res = await carry(o, cb, (o['position'], 0.2), {}, f'step 3 round {rnd}')
                if res is not None:
                    stats['intoSecond'] += 1
                    if res.get('object'):
                        await tag_by_id(ego, res['object'], f'{cb}-in')
        top = next((o for o in (await ego.summary())['objects'] if o['id'] == aside_top['id']), None)
        if top is not None and aside_points(top):
            try:
                await ego.annotate(top['id'], affordances=[a for a in _tags(top) if not a.startswith(ASIDE)])
            except Exception as exc:
                ego.log(f'clear aside record: {str(exc)[:80]}')
        for rnd in (1, 2):
            try:
                items_a, _, fa_now = await container_view(ca, views=VIEWS[:1])
                items_b, _, fb_now = await container_view(cb, views=VIEWS[:1])
            except SkillError as exc:
                ego.log(f'check round {rnd}: could not look into both {container_label}s ({str(exc)[:100]}); closing as it stands')
                break
            want = {ca: held_first.get(cb, len(items_a)), cb: held_first.get(ca, len(items_b))}
            have = {ca: items_a, cb: items_b}
            ego.log(f'check round {rnd}: the {ca} {container_label} holds {len(items_a)} of the {want[ca]} items the {cb} {container_label} had, the {cb} {container_label} {len(items_b)} of {want[cb]}')
            if all((len(have[c]) >= want[c] for c in (ca, cb))):
                break
            objects = (await ego.summary())['objects']
            containers_now = {d['id'] for d in objects if is_container(d)}
            here = {o['id'] for c in (ca, cb) for o in have[c]}
            carried = 0
            for dest in (ca, cb):
                missing = want[dest] - len(have[dest])
                if missing <= 0:
                    continue
                strays = [o for o in objects if item_like(o) and (not ghost_tagged(o)) and (tag_of(o) == dest) and (o['id'] not in here) and (o['position'][2] - height(o) / 2 >= 0.15)]
                strays += [o for o in have[ca if dest == cb else cb] if tag_of(o) == dest]
                strays.sort(key=area, reverse=True)
                ego.log(f"check round {rnd}: the {dest} {container_label} is {missing} item(s) short; strays for it: {[(kind(o), o['id']) for o in strays[:3]]}")
                for o in strays[:missing]:
                    source = cb if dest == ca and o.get('on') in containers_now else ca if dest == cb and o.get('on') in containers_now else None
                    res = await carry(o, dest, (o['position'], 0.3), {}, f'check round {rnd}', source=source)
                    if res is not None:
                        carried += 1
                        stats['intoFirst' if dest == ca else 'intoSecond'] += 1
                        if res.get('object'):
                            await tag_by_id(ego, res['object'], f'{dest}-in')
            if not carried:
                ego.log(f'check round {rnd}: nothing left that could be carried across; closing as it stands')
                break

        async def seat_in_container(cat, container, furniture, rounds=2):
            bad = []
            for rnd in range(1, rounds + 1):
                t0 = (await ego.summary()).get('t')
                await _sleep(ego, 1.0)
                await ego.observe()
                summary = await ego.summary()
                objects, t1 = (summary['objects'], summary.get('t'))
                furniture = furniture_now(objects, cat)
                container = container_of(objects, furniture) or container
                floor = container_floor(container)
                items = [o for o in objects if item_like(o, container) and in_container(o, container, furniture) and (not ghost_tagged(o))]
                fresh_items = []
                for o in items:
                    if not seen_since(o, t0, t1) and near_taken(o):
                        ego.log(f"before closing the {cat} {container_label}: {kind(o)} {o['id']} was not seen in this look, where an item was taken from: a stale copy, left alone")
                        continue
                    why = ghostlike(o, container, items)
                    if why is not None:
                        ego.log(f"before closing the {cat} {container_label}: {kind(o)} {o['id']} left out: {why}")
                        continue
                    fresh_items.append(o)
                stuck = [o for o in objects if item_like(o, container) and in_container(o, container, furniture) and ghost_tagged(o) and ((o.get('lastSeenAgoS') or 0.0) <= 20.0) and (ghostlike(o, container, items) is None)]
                for o in stuck:
                    ego.log(f"before closing the {cat} {container_label}: {kind(o)} {o['id']} is still lying in it and no pick of it worked: it never reached the {container_label} it belongs in")
                bad = []
                for o in fresh_items:
                    stands = o['position'][2] - height(o) / 2 - floor
                    if not -0.05 <= stands <= 0.045:
                        bad.append((o, f"stands {stands:+.3f} m from the {cat} {container_label} floor ({('on another item' if stands > 0 else 'off the floor in the carcass')})"))
                if not bad:
                    if rnd > 1 and (not stuck):
                        ego.log(f'before closing the {cat} {container_label}: every content rests on its floor')
                    return (items, stuck)
                for o, why in bad[:2]:
                    ego.log(f"before closing the {cat} {container_label}: {kind(o)} {o['id']} {why}; setting it down again")
                    others = [x for x in fresh_items if x['id'] != o['id']]
                    try:
                        res = await _transfer(ego, object=o['id'], on=container['id'], hint=brief(o), on_hint=brief(container), spot=container_spots(container, others, o, furniture)[0], clearance=0.01, square=True, attempts=2)
                        if res and res.get('object'):
                            moved_ids.add(res['object'])
                    except SkillError as exc:
                        ego.log(f"setting {kind(o)} {o['id']} down again: {str(exc)[:120]}")
                        await put_down_held(ego, container, f"re-seating {o['id']}")
            return (items, [o for o, _ in bad] + stuck)
        result = {'moved': stats['aside'] + stats['intoFirst'] + stats['intoSecond'], 'setAside': stats['aside'], 'intoFirst': stats['intoFirst'], 'intoSecond': stats['intoSecond']}
        for key, cat in (('second', cb), ('first', ca)):
            objects = (await ego.summary())['objects']
            furniture = furniture_now(objects, cat)
            container = container_of(objects, furniture)
            if container is None:
                container, furniture = await ensure_open(cat)
            items, unseated = await seat_in_container(cat, container, furniture)
            into_index = 0 if cat == ca else 1
            for o in unseated:
                if kind(o) not in stats['left']:
                    stats['left'].append(kind(o))
                if o['id'] not in stats['owed']:
                    stats['owed'][o['id']] = {'object': o['id'], 'into': into_index}
            objects = (await ego.summary())['objects']
            furniture = furniture_now(objects, cat)
            container = container_of(objects, furniture) or container
            closed, opening = await close_container(ego, container, furniture, cat, ref=shut_refs.get(cat), pulls=pulls)
            result[key] = {'furniture': cat, 'container': container['id'], 'holds': sorted((kind(o) for o in items)), 'closed': closed, 'openingM': opening}
        shut = bool(result['first']['closed'] and result['second']['closed'])
        openings = {}
        for index, part in ((0, 'first'), (1, 'second')):
            if result[part]['closed']:
                continue
            opening = result[part].get('openingM')
            if isinstance(opening, (int, float)) and math.isfinite(opening):
                openings[str(index)] = float(opening)
        pending = {'deliver': list(stats['owed'].values()), 'close': [index for index, part in ((0, 'first'), (1, 'second')) if not result[part]['closed']], 'openings': openings}
        result['closed'] = shut and not pending['deliver']
        result['pending'] = pending
        if stats['ghosts']:
            result['ghostTracks'] = stats['ghosts']
        if stats['left']:
            result['notMoved'] = stats['left']
        if result['closed']:
            current = (await ego.summary())['objects']
            await mark_done(ego, [furniture_now(current, c)['id'] for c in (ca, cb)], current)
            result['done'] = f"SWAP DONE, DO NOT REPEAT: the first {container_label} was emptied (checked by looking again), the second {container_label}'s items went into the first and it was checked empty, the set-aside items went into the second, and both {container_label}s are verified shut. Names in 'holds' are only what perception calls the items (often wrong at depth); they are not a reason to re-open or re-run. Report the stage done now."
            ego.log(f"after: {ca} {container_label} {result['first']['holds']}, {cb} {container_label} {result['second']['holds']}")
        else:
            for obj in (await ego.summary())['objects']:
                if ghost_tagged(obj):
                    await unmark_ghost(ego, obj['id'])
            left = ', '.join(sorted(set(stats['left'])))
            open_names = ', '.join(part['furniture'] for part in (result['first'], result['second']) if not part['closed'])
            ego.log(f"unfinished: not delivered [{left}]; still open [{open_names}]")
        return result
    first = await furniture_category(ego, spec['first'])
    second = await furniture_category(ego, spec['second'])
    if first == second:
        raise SkillError(f'the two containers name the same support twice ({first})')
    return await swap(ego, first, second, None)

_CLOSURE_NUMBERS = ("panel_home_m", "shut_m", "home_push_m", "stall_m", "overshoot_m")
_CLOSURE_COUNTS = ("stalls_home", "max_reseats", "max_pushes")


def _optional_strings(params, key):
    if key not in params:
        return []
    return _parameter_strings(params[key], key)


def _default_closure():
    """Open and close until the panel stops when the job did not state limits."""
    return {
        "panel_home_m": float("0.005"),
        "shut_m": float("0.015"),
        "home_push_m": float("0.06"),
        "stall_m": float("0.02"),
        "stalls_home": int("2"),
        "max_reseats": int("2"),
        "max_pushes": int("9"),
        "overshoot_m": float("0.08"),
        "measured": True,
    }


def _resume_from(value):
    """The previous remaining list, when it is one JSON object this call can run."""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or len(value) != 1 or not isinstance(value[0], str):
        return None
    try:
        blob = json.loads(value[0])
    except json.JSONDecodeError:
        return None
    if not isinstance(blob, dict) or not isinstance(blob.get("containers"), list):
        return None
    if not blob.get("deliver") and not blob.get("close"):
        return None
    call = {key: blob[key] for key in blob if key not in ("deliver", "close", "openings")}
    openings = blob.get("openings") if isinstance(blob.get("openings"), dict) else {}
    return {"call": call, "deliver": list(blob.get("deliver") or []), "close": list(blob.get("close") or []), "openings": openings}


def _resume_token(name):
    if _track_id(name):
        return name
    return json.dumps({"category": name}, separators=(",", ":"))


async def _prepare_name(ego, summary, value, path):
    selector = validate_selector(_as_selector(value, path), path)
    summary, _resolved = await _refresh_if_empty(ego, summary, selector)
    chosen, blocked = _one_name(summary, selector, path)
    return summary, chosen, blocked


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
    resume = None
    if isinstance(params, dict):
        params = dict(params)
        resume = _resume_from(params.get("remaining"))
        if resume:
            for key, value in resume["call"].items():
                params.setdefault(key, value)
    params = parameter_fields(
        params, "params",
        required=("containers", "staging"),
        optional=(
            "operation", "container_label", "excluded_labels", "content_excluded_labels",
            "support_labels", "release_labels", "document", "documents", "limits", "remaining",
        ),
    )
    _parameter_choice(params.get("operation", "exchange"), "operation", ("exchange", "swap"))
    has_document = "document" in params
    has_limits = "limits" in params
    if has_document and has_limits:
        raise SkillError("params: pass exactly one of document or limits")
    closure = _closure(params) if has_document or has_limits else _default_closure()
    container_label = _parameter_text(params["container_label"], "container_label") if "container_label" in params else ""
    excluded = _optional_strings(params, "excluded_labels")
    content_excluded = _optional_strings(params, "content_excluded_labels")
    support_labels = _optional_strings(params, "support_labels")
    release_labels = _optional_strings(params, "release_labels")
    containers = params["containers"]
    if not isinstance(containers, list) or len(containers) != 2:
        raise SkillError("containers: expected exactly two selectors")
    staging = params["staging"]
    if not isinstance(staging, list) or not staging:
        raise SkillError("staging: expected a non-empty list of selectors")
    summary = await ego.summary()
    ends = []
    for index, item in enumerate(containers):
        summary, chosen, blocked = await _prepare_name(ego, summary, item, f"containers[{index}]")
        if blocked is not None:
            return blocked
        ends.append(chosen)
    places = []
    for index, item in enumerate(staging):
        summary, chosen, blocked = await _prepare_name(ego, summary, item, f"staging[{index}]")
        if blocked is not None:
            return blocked
        places.append(chosen)
    spec = {
        "first": ends[0], "second": ends[1], "staging_categories": places, "closure": closure,
        "container_label": container_label, "excluded_labels": excluded,
        "content_excluded_labels": content_excluded, "support_labels": support_labels,
        "release_labels": release_labels,
    }
    if resume:
        spec["resume"] = {"deliver": resume["deliver"], "close": resume["close"], "openings": resume.get("openings") or {}}
    try:
        outcome = await exchange_containers(ego, spec)
    except SkillError as exc:
        raise SkillError(
            f"{exc}; outstanding containers remain. Call again with the same containers. Progress tags resume the work."
        ) from None
    pending = outcome.get("pending") or {}
    left_work = bool(pending.get("deliver") or pending.get("close"))
    done = bool(outcome.get("alreadyDone") or (outcome.get("closed") and not left_work))
    unchanged = bool(outcome.get("unchanged")) and not done
    message = (
        "The contents are exchanged."
        if done
        else "A container stayed open at the same measured opening."
        if unchanged
        else "A container is still open or a content was not delivered. "
             "Pass the same containers and staging."
    )
    status = "complete" if done else "blocked" if unchanged else "partial"
    if done:
        remaining = []
    else:
        blob = {
            "containers": params["containers"],
            "staging": params["staging"],
            "deliver": list(pending.get("deliver") or []),
            "close": list(pending.get("close") or []),
        }
        if pending.get("openings"):
            blob["openings"] = pending["openings"]
        for key in (
            "operation", "document", "documents", "limits", "container_label",
            "excluded_labels", "content_excluded_labels", "support_labels", "release_labels",
        ):
            if key in params:
                blob[key] = params[key]
        remaining = [json.dumps(blob, separators=(",", ":"), sort_keys=True)]
    return make_result(
        status, message,
        facts=[make_fact(message, "observed", {"method": "summary"})] if done else [],
        remaining=remaining,
        held_after=await _held(ego),
    )


def _as_selector(item, path):
    """Accept an id, a category, or a selector anywhere a selector is accepted."""
    if isinstance(item, str):
        text = _parameter_text(item, path)
        if text[:1] in "[{":
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                return parsed
        if _track_id(text):
            return {"id": text}
        return {"category": text}
    return item


def _closure(params):
    if "limits" in params:
        return _closure_fields(params["limits"], "limits")
    documents = params.get("documents") or []
    if not isinstance(documents, list):
        raise SkillError("documents: expected a list of declared document envelopes")
    envelope = resolve_document(params["document"], documents, kind="fixture")
    payload = envelope["payload"]
    if not isinstance(payload.get("closure"), dict):
        raise SkillError("document.payload.closure: expected an object")
    return _closure_fields(payload["closure"], "document.payload.closure")


def _closure_fields(value, path):
    value = parameter_fields(value, path, required=_CLOSURE_NUMBERS + _CLOSURE_COUNTS)
    out = {key: _parameter_number(value[key], f"{path}.{key}", minimum=0) for key in _CLOSURE_NUMBERS}
    for key in _CLOSURE_COUNTS:
        if type(value[key]) is not int or value[key] < 0:
            raise SkillError(f"{path}.{key}: expected a non-negative integer")
        out[key] = value[key]
    return out


def _one_name(summary, value, path):
    selector = validate_selector(value, path)
    categories = selector.get("category")
    resolved = resolve_selector(summary, selector)
    if isinstance(categories, list) and len(categories) != 1:
        if len(resolved["candidates"]) == 1:
            return resolved["candidates"][0]["id"], None
        return None, _ambiguous(summary, resolved, path)
    if len(resolved["candidates"]) > 1 and resolved["selected"] is None:
        return None, _ambiguous(summary, resolved, path)
    qualified = any(key in selector for key in ("id", "exclude", "on", "near", "order_by"))
    if qualified:
        chosen = resolved["selected"]
        if chosen is None and len(resolved["candidates"]) == 1:
            chosen = resolved["candidates"][0]
        if chosen is not None:
            return chosen["id"], None
    if isinstance(categories, str):
        return categories, None
    if isinstance(categories, list) and len(categories) == 1:
        return categories[0], None
    if "id" in selector:
        return selector["id"], None
    if resolved["selected"] is not None:
        return resolved["selected"]["id"], None
    raise SkillError(f"{path}: expected a category or an id")


def _match_note(row):
    """Exchange."""
    extent = row.get("extentM") or row.get("sizeM")
    position = row.get("position") or [None, None]
    x = position[0] if isinstance(position, (list, tuple)) and position else None
    y = position[1] if isinstance(position, (list, tuple)) and len(position) > 1 else None
    return f"{row.get('id')} extent {extent} map {x},{y}"


def _ambiguous(summary, resolved, path):
    """Ambiguous container or staging selector."""
    notes = "; ".join(_match_note(row) for row in resolved["candidates"])
    return make_result(
        "ambiguous", f"{path}: several tracks match and none was selected: {notes}",
        candidates=resolved["candidates"], held_after=_held_value(summary),
    )


def _held_value(summary):
    """Held id after an exchange, or unknown."""
    holding = (summary.get("self") or {}).get("holding")
    return holding if isinstance(holding, str) and holding.strip() else "unknown"


async def _held(ego):
    """Read the held id after an exchange."""
    return _held_value(await ego.summary())
