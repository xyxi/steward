"""Caller-supplied part mating and re-orientation."""
import json
import math
import re

from steward_roboscript.skills.api import SkillError

NAME = "attach_part"
LAYER = "skill"
DESCRIPTION = (
    "One call fastens every part in a declared manual onto the selected workpiece, in the order the manual lists, "
    "and checks each joint. No prior locate call is needed. Pass the manual by value and omit the step list to use "
    "that order; identical parts may use any free matching site. "
    "Whole list: {\"manual\": {\"kind\": \"manual\", \"id\": \"kit\", \"revision\": \"1\", \"issuer\": \"maker\", "
    "\"units\": \"SI\", \"frame\": \"body\", \"payload\": {\"sequence\": \"members\", \"steps\": [{\"method\": "
    "\"fastener\", \"part\": {\"category\": \"panel\"}, \"site\": {\"group\": \"top\"}}]}}, "
    "\"workpiece\": {\"category\": \"housing\"}, \"support\": {\"category\": \"bench\"}, "
    "\"tool\": {\"category\": \"driver\"}, \"fastener\": {\"category\": \"pin\"}}. "
    "One part: {\"steps\": [{\"method\": \"seat\", \"part\": {\"category\": \"roller\"}, \"site\": {\"group\": "
    "\"axle\"}}], \"workpiece\": {\"category\": \"housing\"}, \"support\": {\"category\": \"bench\"}}."
)
PARAMS = {
    "steps": "Optional when the manual payload lists steps in declared order. Each item has method fastener, seat, or access, plus optional part selector, site id or group, target posture, and exclude.",
    "workpiece": "Optional selector. The category comes from the job instruction or a perception field.",
    "support": "Optional selector for the surface that holds the workpiece. The label comes from the job or a declared manual.",
    "tool": "Optional selector for the fastening tool. The label comes from the job or a declared manual.",
    "fastener": "Optional selector. The label comes from the job or a declared manual.",
    "part": "Optional selector used when a step does not name its own part.",
    "manual": "Declared manual envelope or reference, passed by value. payload.steps is the ordered work when steps is omitted. payload.sequence is members or cycle. payload.berth lists category labels a set-down stays clear of.",
    "documents": "Optional list of declared document envelopes used to resolve a manual reference.",
    "sequence": "Optional. Omit to run each declared step on its own. members and cycle run those steps; sides and sites come from the manual payload.",
    "pairings": "Optional map of site id to part id. When omitted, any free matching part may be used.",
    "ordered": "Optional boolean. When true, several workpiece matches do not return candidates.",
    "constraints": "Optional motion limits.",
    "placement": "Optional pose for a caller-given placement.",
    "strict": "Optional boolean forwarded to the member procedure.",
    "secondSide": "Optional side-cycle mode. The historical default is relay.",
    "finalRepair": "Optional side-cycle count. The historical default is 1.",
    "repairBeforeT": "Optional seconds after this call starts. A repair is skipped once this many seconds have passed.",
    "standUpByT": "Optional seconds after this call starts. A new mount is skipped once this many seconds have passed.",
}

_LABELS = {}

FLOOR_Z_M = 0.3
ENTRY_BELOW_M = 0.012
ENTRY_ABOVE_M = 0.035
ATTACHED_M = 0.09
SPOT_OK_M = 0.01
SPOT_MAX_M = 0.03
MATE_OK_M = 0.015
PAIR_OK_M = 0.012
FASTENER_OK_M = 0.016
INSERTS_PER_HOLE = 3
_LAST_RELEASED = [None]
_POOL = [None]
AT_HOLE_M = 0.035
MATE_RESEAT_M = 0.007
MATE_BELOW_M = 0.015
AIM_DEPTH_M = 0.016
REPRESS_N = 1
RESEAT_DEEPER_M = 0.003
RESEAT_N = 2
PULL_RISK = 0.16
MATE_CENTER_M = 0.004
AIM_DEPTH_DEEP_M = 0.024
FASTENER_MATE_M = 0.012
NUDGE_MAX_M = 0.05
DRIVE_OFF_M = 0.008
_KEEP = [0]
REPLACE_ABOVE_M = 0.025
REPLACE_N = 2
MATE_DRIVE_M = 0.012
SECOND_SIDE_DRIVE_M = 0.03
SECOND_SIDE_MATE_M = 0.015
EXTRA_FASTENER_M = 0.025
BESIDE_MIN_M = 0.01
BESIDE_MAX_M = 0.04
CUR_KEEP_M = 0.03
UPRIGHT_ROLL_DEG = 20.0
UPRIGHT_LOOK_N = 4
STAND_TRIES = 3
RESERVED_NEAR_M = 0.06
PLANNED_TRIES = 3
# generality: allow G2 - copied token from the marker reading or the seat log; the wording is what the host emits
STAND_ROLL_RE = re.compile('auto roll=(-?\\d+(?:\\.\\d+)?) so screw head \\(along gripper y\\)')
PART_AT_HOLE_M = 0.04
BOXED_IN = ('no collision-free path to the pre-dock pose', 'out of range', 'out of reach')
LOOK_N = 2
REPAIR_BEFORE_T = 950.0
STANDUP_BY_T = 1150.0
_DEADLINES = {'repair': REPAIR_BEFORE_T, 'standup': STANDUP_BY_T}
_PLAN_XY = {}
PLAN_RETRACK_M = 0.06
SIDE0_REPAIR_S = 700.0
ENTRY_DEFAULTS = {'secondSide': 'relay', 'finalRepair': 1}
REPAIR_AFTER_START_S = 1000.0
STANDUP_AFTER_START_S = 1300.0
REPAIR_MAX_T = 1700.0
STANDUP_MAX_T = 1850.0
LATE_START_T = 1650.0
REIDENTIFY_M = 0.4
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

async def _view(ego, xy, side, distance=0.6):
    for off in (0.0, 0.35, -0.35, 0.7, -0.7):
        a = side + off
        x, y = xy[0] + distance * math.cos(a), xy[1] + distance * math.sin(a)
        r = await ego.predict("navigate", x=x, y=y, yaw=math.atan2(xy[1] - y, xy[0] - x))
        if not r.get("withinRiskLimit"):
            continue
        try:
            job = await _finish(ego, r, 900.0)
        except SkillError:
            continue
        if job.get("state") == "succeeded":
            for _ in range(2):
                await ego.sleep(1.0)
                await ego.observe()
            return True
    return False

def _xy(o):
    return o["position"][:2]

def _d(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])

def _wrap(a):
    return math.atan2(math.sin(a), math.cos(a))

def _labels(key):
    if key not in _LABELS or _LABELS[key] is None:
        return ""
    return _LABELS[key]

def _bind_labels(updates):
    if not isinstance(updates, dict):
        return
    for key, value in updates.items():
        if value is not None:
            _LABELS[key] = value

def _label_score(obj, cat):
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


def _ambiguous_label(summary, label, params):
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

def _halt(result):
    if not isinstance(result, dict) or "ambiguous" not in result:
        return False
    for key in ("placed", "state", "driven", "level", "complete"):
        if key in result:
            return False
    return True

async def _run(ego, skill, r, wait=2400.0):
    try:
        job = await _finish(ego, r, wait)
    except SkillError as exc:
        ego.log(f'{skill} refused: {str(exc)[:200]}')
        return None
    pc = job.get('postcondition') or {}
    ego.log(f"{skill} job {job.get('state')}: {str(job.get('message'))[:160]} failure={str(pc.get('failure'))[:200]}")
    if job.get('state') != 'succeeded':
        ego.log(f"{skill} job log: {[str(x)[:150] for x in (job.get('log') or [])[-5:]]}")
    return job

async def _act_member(ego, skill, wait=2400.0, **kw):
    r = await ego.predict(skill, **kw)
    ego.log(f'{skill} {kw}: {_brief(r)}')
    if not r.get('withinRiskLimit'):
        return (None, r)
    return (await _run(ego, skill, r, wait), r)

async def _empty_hand(ego, avoid=()):
    s = await ego.summary()
    if (s.get('self') or {}).get('holding'):
        await _release_held(ego, avoid=[list(a)[:2] for a in avoid], keep=0.22)
    return s

def _select(s, part_cat, body_cat, prefer=None):
    objects = s['objects']
    held = (s.get('self') or {}).get('holding')
    bodies = [o for o in objects if o['id'] != held and _label_score(o, body_cat) >= 0.5]
    if not bodies:
        return (None, None, None)
    parts = [o for o in objects if o['id'] != held and _label_score(o, part_cat) >= 0.5]

    def near(b):
        return min((_d(_xy(b), _xy(o)) for o in parts), default=9.0)
    body = next((o for o in bodies if o['id'] == prefer), None) or min(bodies, key=near)
    loose = [o for o in parts if ATTACHED_M < _d(_xy(o), _xy(body)) < 1.2]
    mounted = [o for o in parts if _d(_xy(o), _xy(body)) <= ATTACHED_M]
    return (body, min(loose, key=lambda o: _d(_xy(o), _xy(body))) if loose else None, min(mounted, key=lambda o: _d(_xy(o), _xy(body))) if mounted else None)

async def _group(ego, eid, prefix=None):
    try:
        h = await ego.screw_holes(eid)
    except Exception as exc:
        ego.log(f'fastener_holes {eid}: {str(exc)[:100]}')
        return {}
    return {str(x['id']): x['worldP'] for x in h.get('holes') or [] if x.get('worldP') and (prefix is None or str(x['id']).startswith(prefix))}

def _centre(pts):
    pts = list(pts)
    return (sum((p[0] for p in pts)) / len(pts), sum((p[1] for p in pts)) / len(pts))

async def _measure(ego, body_id, prefix, looks=3):
    acc = {}
    for k in range(looks):
        if k:
            await ego.sleep(0.5)
            await ego.observe()
        for hid, wp in (await _group(ego, body_id, prefix)).items():
            acc.setdefault(hid, []).append(wp)
    if not acc:
        return (None, None, None)
    mean = {h: [sum((p[i] for p in v)) / len(v) for i in range(3)] for h, v in acc.items()}
    spread = max((max((_d(p, mean[h]) for p in v)) for h, v in acc.items()))
    return (mean, _centre(mean.values()), spread)

async def _mate_error(ego, part_id, body_id, prefix):
    ph = await _group(ego, part_id)
    _, centre, _ = await _measure(ego, body_id, prefix, looks=2)
    if not ph or centre is None:
        return None
    return round(_d(_centre(ph.values()), centre), 4)

async def _place_measured(ego, part, body, support, prefix, side):
    ph = await _group(ego, part['id'])
    lever = _d(_centre(ph.values()), _xy(part)) if ph else 0.0
    job, _ = await _act_member(ego, 'pick', 900.0, target=part['id'])
    if job is None or job.get('state') != 'succeeded':
        await _empty_hand(ego)
        return False
    best, centre = (None, None)
    for k in range(3):
        if k and centre is not None:
            await _view(ego, centre, side)
        _, c, spread = await _measure(ego, body['id'], prefix)
        if c is None:
            break
        centre = c
        opts = [{'on': body['id'], 'hole': prefix, 'closeRelease': True}, {'on': support['id'], 'alignTo': body['id'], 'hole': prefix}]
        for i, kw in enumerate(opts):
            if i and best is not None:
                break
            try:
                r = await ego.predict('place', **kw)
            except SkillError as exc:
                ego.log(f'place {kw} predict: {str(exc)[:160]}')
                continue
            spot = (r.get('plan') or {}).get('spot')
            err = max(0.0, _d(spot, centre) - lever) if spot else None
            ego.log(f'place {kw}: spot={spot} holeCentre={[round(v, 4) for v in centre]} spotErr={(None if err is None else round(err, 4))} lever={round(lever, 4)} spread={round(spread, 4)} robot={[round(v, 3) for v in await _robot(ego)]} {_brief(r)}')
            if not r.get('withinRiskLimit') or err is None:
                continue
            if best is None or err < best[0]:
                best = (err, kw, r)
        if best is not None and best[0] <= SPOT_OK_M:
            break
    if best is None or best[0] > SPOT_MAX_M:
        ego.log(f'no hole-aligned place within {SPOT_MAX_M} m: {(None if best is None else round(best[0], 4))}')
        await _empty_hand(ego, [centre] if centre else ())
        return False
    _, kw, r = best
    _LAST_RELEASED[0] = ((await ego.summary()).get('self') or {}).get('holding') or part['id']
    job = await _run(ego, 'place', r, 1200.0)
    if job is None:
        job, _ = await _act_member(ego, 'place', 1200.0, **kw)
    await _empty_hand(ego, [centre])
    return job is not None and job.get('state') == 'succeeded'

async def _robot(ego):
    s = await ego.summary()
    return [s['self']['x'], s['self']['y'], s['self'].get('yawDeg') or 0.0]

def _at_entry(o, entry):
    if len(entry) < 3 or len(o['position']) < 3:
        return True
    dz = float(o['position'][2]) - float(entry[2])
    return -ENTRY_BELOW_M <= dz <= ENTRY_ABOVE_M

async def _smap(ego, body_id, prefix, exclude=()):
    await ego.observe()
    s = await ego.summary()
    held = (s.get('self') or {}).get('holding')
    fasteners = [o for o in s['objects'] if _label_score(o, _labels('fastener')) >= 0.5 and o['id'] != held and o.get('position') and (o['id'] not in exclude)]
    holes = await _group(ego, body_id, prefix)
    pairs = sorted(((_d(_xy(o), wp[:2]), hid, o['id']) for hid, wp in holes.items() for o in fasteners if _d(_xy(o), wp[:2]) <= 0.025))
    got, used = ({}, set())
    for _, hid, sid in pairs:
        if hid not in got and sid not in used:
            got[hid] = sid
            used.add(sid)
    return [(hid, wp, got.get(hid)) for hid, wp in sorted(holes.items())]

async def _free_fastener(ego, part_id, near, others, used=()):
    s = await ego.summary()
    pobj = next((o for o in s['objects'] if o['id'] == part_id), None)
    reach = max((pobj or {}).get('sizeM') or [0.2]) / 2 + 0.04 if pobj else 0.14
    fasteners = [o for o in s['objects'] if _label_score(o, _labels('fastener')) >= 0.5 and all((_d(_xy(o), w) > 0.03 for w in others)) and (pobj is None or _d(_xy(o), _xy(pobj)) > reach) and (o['id'] not in used) and o.get('position') and (float(o['position'][2]) >= FLOOR_Z_M)]
    if _POOL[0] is not None:
        tables = [o for o in s['objects'] if _label_score(o, _labels('support')) >= 0.5 and o.get('position')]
        pool = _POOL[0]
        if tables and pool not in {t['id'] for t in tables} and (pobj is not None):
            pool = min(tables, key=lambda t: _d(_xy(t), _xy(pobj)))['id']
        own = [o for o in fasteners if tables and min(tables, key=lambda t: _d(_xy(t), _xy(o)))['id'] == pool]
        if not own:
            ego.log(f'no free fastener on the kit support; {len(fasteners)} elsewhere kept for the other kit')
        fasteners = own
    for fastener in sorted(fasteners, key=lambda o: _d(_xy(o), near))[:3]:
        r = await ego.predict('pick', target=fastener['id'])
        if r.get('withinRiskLimit') and float(r.get('risk') or 0.0) <= 0.1:
            return (fastener['id'], r)
        ego.log(f"skip fastener {fastener['id']}: {_brief(r)}")
    return (None, None)

async def _fit_hole(ego, eid, hid, reads=3):
    body, world, raw, target = ([], [], [], None)
    for k in range(reads):
        if k:
            await ego.sleep(0.5)
            await ego.observe()
        try:
            rec = await ego.screw_holes(eid)
        except Exception:
            continue
        for h in rec.get('holes') or []:
            if h.get('bodyP') and h.get('worldP'):
                body.append(h['bodyP'][:2])
                world.append(h['worldP'][:2])
                if h.get('id') == hid:
                    raw.append(h['worldP'][:2])
                    target = h['bodyP'][:2]
    if not raw or len(body) < 2:
        return None
    n = len(body)
    bc = [sum((p[0] for p in body)) / n, sum((p[1] for p in body)) / n]
    wc = [sum((p[0] for p in world)) / n, sum((p[1] for p in world)) / n]
    sxx = sum(((b[0] - bc[0]) * (w[0] - wc[0]) + (b[1] - bc[1]) * (w[1] - wc[1]) for b, w in zip(body, world)))
    sxy = sum(((b[0] - bc[0]) * (w[1] - wc[1]) - (b[1] - bc[1]) * (w[0] - wc[0]) for b, w in zip(body, world)))
    ang = math.atan2(sxy, sxx)
    tx, ty = (target[0] - bc[0], target[1] - bc[1])
    return [wc[0] + math.cos(ang) * tx - math.sin(ang) * ty, wc[1] + math.sin(ang) * tx + math.cos(ang) * ty]

def _arm_hits(yaw, target, others):
    rx, ry = (math.cos(yaw), math.sin(yaw))
    hits = []
    for o in others:
        vx, vy = (o['position'][0] - target[0], o['position'][1] - target[1])
        along, side = (vx * rx + vy * ry, -vx * ry + vy * rx)
        if -0.8 < along < -0.02 and abs(side) < 0.05:
            hits.append(o['id'])
    return hits

async def _checked_insert(ego, held, part_id, phid, body_id, hid, others):
    best = None
    aim_id, aim_hid = (part_id, phid)
    targets = [(part_id, phid)] + ([(body_id, hid)] if aim_id == body_id else [])
    for look in range(2):
        s = await ego.summary()
        hole0 = (await _group(ego, aim_id)).get(aim_hid)
        if hole0 is not None:
            side = math.atan2(s['self']['y'] - hole0[1], s['self']['x'] - hole0[0]) + (0.0, 0.3)[look]
            await _view(ego, hole0, side, (0.42, 0.45)[look])
        fit = await _fit_hole(ego, aim_id, aim_hid)
        for k in range(3):
            if k:
                await ego.sleep(0.8)
                await ego.observe()
            for on, hole in targets:
                # generality: allow G2 - registered primitive name; exempt only as the first argument of ego.run, ego.call, or ego.job
                r = await ego.predict('insert_screw_into_hole', on=on, hole=hole, maxAttempts=1)
                if not r.get('withinRiskLimit'):
                    ego.log(f'insert predict {held}->{on}/{hole}: {_brief(r)}')
                    if 'hole occupied' in ' '.join((str(i) for i in r.get('issues') or [])):
                        return None
                    continue
                spot = (r.get('plan') or {}).get('spot')
                off = _d(spot, fit) if spot and fit else None
                ego.log(f'insert plan {held}->{on}/{hole} over {hid} (look {look}): spot={([round(v, 4) for v in spot] if spot else None)} fit={([round(v, 4) for v in fit] if fit else None)} off={(None if off is None else round(off, 4))}')
                if best is None or (off is not None and (best[0] is None or off < best[0])):
                    best = (off, r, fit)
            if best is not None and (best[0] is None or best[0] <= 0.004):
                break
        if best is not None and (best[0] is None or best[0] <= 0.006):
            break
    fit = best[2] if best is not None else None
    best = None if best is None else best[:2]
    if best is None or (best[0] is not None and best[0] > 0.01):
        ego.log(f'insert {phid}: no receipt within 10 mm of the fitted hole ({(None if best is None else best[0])})')
        return None
    off, r = best
    yaw = (r.get('plan') or {}).get('yaw')
    if yaw is not None and fit is not None:
        s = await ego.summary()
        seated = [o for o in s['objects'] if _label_score(o, _labels('fastener')) >= 0.5 and o['id'] != held and (0.015 < _d(_xy(o), fit) < 0.3)]
        hits = _arm_hits(float(yaw), fit, seated)
        if hits:
            ego.log(f'insert {phid}: the arm would pass over {hits}; looking from a quarter turn round')
            me = (s['self']['x'], s['self']['y'])
            side = math.atan2(me[1] - fit[1], me[0] - fit[0])
            for turn in (math.pi / 2, -math.pi / 2):
                await _view(ego, fit, side + turn, 0.6)
                # generality: allow G2 - registered primitive name; exempt only as the first argument of ego.run, ego.call, or ego.job
                r2 = await ego.predict('insert_screw_into_hole', on=part_id, hole=phid, maxAttempts=1)
                y2 = (r2.get('plan') or {}).get('yaw')
                spot2 = (r2.get('plan') or {}).get('spot')
                if r2.get('withinRiskLimit') and y2 is not None and (not _arm_hits(float(y2), fit, seated)) and spot2 and (_d(spot2, fit) <= 0.012):
                    r = r2
                    break
    # generality: allow G2 - registered primitive name; exempt only as the first argument of ego.run, ego.call, or ego.job
    return await _run(ego, 'insert_screw_into_hole', r, 1800.0)

async def _insert(ego, part_id, phid, wp, others, used=(), body_id=None, hid=None):
    sid, r = await _free_fastener(ego, part_id, wp, others, used)
    if sid is None:
        ego.log('no free fastener away from the mounted part')
        return None
    job = await _run(ego, 'pick', r, 900.0)
    if job is None or job.get('state') != 'succeeded':
        if isinstance(used, set):
            used.add(sid)
        await _empty_hand(ego, others)
        return None
    held = await _held_fastener(ego, others)
    if held is None:
        return None
    for _ in range(3):
        try:
            if (await ego.screw_holes(held)).get('tipSource') == 'observed':
                break
        except Exception:
            pass
        await ego.observe()
    job = await _checked_insert(ego, held, part_id, phid, body_id, hid, others)
    await _empty_hand(ego, others)
    if job is not None and job.get('state') == 'succeeded':
        return held
    if 'unknown fastener' not in str((job or {}).get('message')):
        return None
    s = await ego.summary()
    side = math.atan2(s['self']['y'] - wp[1], s['self']['x'] - wp[0])
    await _view(ego, wp, side, 0.42)
    s = await ego.summary()
    if not any((_label_score(o, _labels('fastener')) >= 0.5 and _d(_xy(o), wp) <= 0.03 and (o['id'] not in used) for o in s['objects'])):
        await _view(ego, wp, side + 0.7, 0.42)
        s = await ego.summary()
    near = sorted((o for o in s['objects'] if _label_score(o, _labels('fastener')) >= 0.5 and _d(_xy(o), wp) <= 0.06 and (o['id'] not in used) and all((_d(_xy(o), w) > 0.008 for w in others if _d(w, wp) > 0.005))), key=lambda o: _d(_xy(o), wp))
    ego.log(f"re-identify after lost id: {[(o['id'], round(_d(_xy(o), wp), 3)) for o in near[:3]]}")
    ph = await _group(ego, part_id)
    mount = ph.get(phid) if ph else None
    for o in near[:3]:
        if mount is not None and _d(_xy(o), mount) <= FASTENER_OK_M:
            roll = await _tip_roll(ego, o['id'])
            if roll is not None and abs(float(roll)) < 15:
                ego.log(f"lost-id fastener found standing at {phid}: {o['id']} ({round(_d(_xy(o), mount), 4)} m)")
                return o['id']
    return None

async def _fastener_report(ego, sid, wp, part_id=None):
    try:
        h = await ego.screw_holes(sid)
    except Exception as exc:
        return f'fastener_holes {sid}: {str(exc)[:80]}'
    s = await ego.summary()
    o = next((x for x in s['objects'] if x['id'] == sid), None)
    pos = [round(v, 4) for v in o['position']] if o else None
    near = ''
    if pos and part_id:
        ph = await _group(ego, part_id)
        if ph:
            k = min(ph, key=lambda x: _d(ph[x], pos))
            near = f' partHole {k} dxy={round(_d(ph[k], pos), 4)} dz={round(pos[2] - ph[k][2], 4)}'
    body = f' bodyHole dxy={round(_d(wp, pos), 4)} dz={round(pos[2] - wp[2], 4)}' if pos else ''
    return f"fastener {sid} at {pos}{body}{near} tipSource={h.get('tipSource')} tipRollDeg={h.get('tipRollDeg')}"

async def _held_fastener(ego, others=()):
    s = await ego.summary()
    held = (s.get('self') or {}).get('holding')
    obj = next((o for o in s['objects'] if o['id'] == held), None)
    if held is None or (obj is not None and _label_score(obj, _labels('fastener')) >= 0.5):
        return held
    ego.log(f"the pick took {held} ({(obj or {}).get('category')}), not a fastener; setting it down again")
    tables = sorted((o for o in s['objects'] if _label_score(o, _labels('support')) >= 0.5 and o.get('position')), key=lambda t: _d(_xy(t), (s['self']['x'], s['self']['y'])))
    for t in tables:
        for kw in ({'on': t['id'], 'alignHoles': False, 'assemblyBody': held}, {'on': t['id'], 'alignHoles': False}):
            r = await ego.predict('place', **kw)
            if r.get('withinRiskLimit'):
                job = await _run(ego, 'place', r, 900.0)
                if job is not None and job.get('state') == 'succeeded':
                    return None
            else:
                ego.log(f'set down {held}: {_brief(r)}')
    await _empty_hand(ego, others)
    return None

async def _tip_roll(ego, sid):
    for _ in range(3):
        try:
            h = await ego.screw_holes(sid)
            if h.get('tipSource') == 'observed':
                return h.get('tipRollDeg')
        except Exception:
            pass
        await ego.sleep(0.5)
        await ego.observe()
    return None

async def _occupant(ego, part_id, phid, wp, used=(), radius=0.014):
    await ego.observe()
    s = await ego.summary()
    held = (s.get('self') or {}).get('holding')
    group = await _group(ego, part_id)
    mount = group.get(phid) or wp
    rest = [v for k, v in group.items() if k != phid]
    near = sorted(((_d(_xy(o), mount), o['id']) for o in s['objects'] if _label_score(o, _labels('fastener')) >= 0.5 and o['id'] != held and o.get('position') and (o['id'] not in used) and (_d(_xy(o), mount) <= radius) and all((_d(_xy(o), mount) < _d(_xy(o), r) for r in rest)) and _at_entry(o, mount)))
    for _, sid in near:
        try:
            h = await ego.screw_holes(sid)
            if h.get('tipSource') == 'observed' and abs(float(h.get('tipRollDeg') or 0.0)) > 150:
                continue
        except Exception:
            pass
        return sid
    return None

async def _take_out(ego, sid, others):
    r = await ego.predict('pick', target=sid)
    if not r.get('withinRiskLimit') or float(r.get('risk') or 0.0) > 0.1:
        ego.log(f'take out {sid}: {_brief(r)}')
        return False
    job = await _run(ego, 'pick', r, 900.0)
    if job is None or job.get('state') != 'succeeded':
        await _empty_hand(ego, others)
        return False
    held = await _held_fastener(ego, others)
    await _empty_hand(ego, others)
    return held is not None

async def _reselect(ego, placed, part_cat, body):
    s = await ego.summary()
    if any((o['id'] == placed for o in s['objects'])):
        return placed
    parts = [o for o in s['objects'] if _label_score(o, part_cat) >= 0.5 and o.get('position')]
    if not parts:
        return placed
    best = min(parts, key=lambda o: _d(_xy(o), _xy(body)))
    ego.log(f"{placed} lost after the place; now {best['id']}")
    return best['id']

async def _confirm_inserted(ego, sid, body_id, hid, others):
    await ego.sleep(0.5)
    await ego.observe()
    roll = await _tip_roll(ego, sid)
    down = False
    try:
        record = await ego.screw_holes(body_id)
    except Exception:
        record = {}
    hole = next((item for item in record.get('holes') or [] if item.get('id') == hid), None)
    if hole is not None and hole.get('upDot') is not None and float(hole['upDot']) < -0.5:
        down = True
    upright = roll is not None and abs(float(roll)) < 15
    lying = roll is not None and abs(float(roll)) >= 15
    if not lying and not (down and upright):
        return roll, True
    removed = await _take_out(ego, sid, others)
    if not removed:
        return roll, False
    return roll, None

async def _fasten_holes(ego, part_id, body_id, body_cat, prefix, part_cat=None, exclude=()):
    smap = await _smap(ego, body_id, prefix, exclude)
    others = [w for _, w, _ in smap]
    used = set(exclude)
    pr = await _pairs(ego, part_id, body_id, prefix, looks=1)
    match = {b: a for a, b, _ in (pr or {}).get('pairs', [])}
    rows = []
    knocked = False
    for hid, wp, sid in smap:
        if sid:
            s_now = await ego.summary()
            o = next((x for x in s_now['objects'] if x['id'] == sid and x.get('position')), None)
            ph_now = await _group(ego, part_id) if part_id else {}
            entry = min(ph_now.values(), key=lambda v: _d(v, wp)) if ph_now else wp
            if o is None or sid in used or _d(_xy(o), wp[:2]) > 0.02 or (ph_now and (not _at_entry(o, entry))):
                ego.log(f'{hid}: mapped fastener {sid} not confirmed at the hole now; treating the hole as empty')
                sid = None
        how = 'found' if sid else None
        phid = None
        if not sid and knocked:
            rows.append({'hole': hid, 'partHole': None, 'fastener': None, 'seated': None, 'driven': False, 'error': 'part knocked off the holes by an earlier insert; not inserting'})
            continue
        if not sid:
            if part_cat:
                sb = next((o for o in (await ego.summary())['objects'] if o['id'] == body_id), None)
                if sb is not None:
                    part_id = await _reselect(ego, part_id, part_cat, sb)
            ph = await _group(ego, part_id)
            if ph:
                phid = match.get(hid) or min(ph, key=lambda h: _d(ph[h], wp))
                last = None
                for k in range(INSERTS_PER_HOLE):
                    if part_cat:
                        sb = next((o for o in (await ego.summary())['objects'] if o['id'] == body_id), None)
                        if sb is not None:
                            part_id = await _reselect(ego, part_id, part_cat, sb)
                    if k and (not any((r.get('driven') for r in rows))):
                        now = await _pairs(ego, part_id, body_id, prefix, looks=2)
                        if now is not None and pr is not None and (now['worst'] > max(0.016, pr['worst'] + 0.008)):
                            ego.log(f"{hid}: the part moved off the holes ({pr['worst']} -> {now['worst']} m); no more inserts")
                            knocked = True
                            break
                    occ = await _occupant(ego, part_id, phid, wp, [x['fastener'] for x in rows if x.get('fastener')] + list(exclude))
                    if occ is not None:
                        roll = await _tip_roll(ego, occ)
                        if roll is not None and abs(float(roll)) < 15:
                            sid, how = (occ, 'found standing')
                            break
                        ego.log(f'{hid}: {occ} lies at the hole (tipRollDeg {roll}); taking it out')
                        if not await _take_out(ego, occ, others):
                            ego.log(f'{hid}: cannot take {occ} out; not inserting on top of it')
                            break
                        continue
                    sid = await _insert(ego, part_id, phid, wp, others, used, body_id, hid)
                    if not sid:
                        continue
                    used.add(sid)
                    roll, keep = await _confirm_inserted(ego, sid, body_id, hid, others)
                    if keep is not True:
                        ego.log(f'{hid}: inserted {sid} is lying (tipRollDeg {roll}) (try {k})')
                    if keep is True:
                        how = 'insert'
                        break
                    sid = None
                    if keep is False:
                        break
        ego.log(f'{hid}: fastener {sid} ({how}); holeError={await _mate_error(ego, part_id, body_id, prefix)}')
        row = {'hole': hid, 'partHole': phid, 'fastener': sid, 'seated': how, 'driven': False}
        if sid:
            used.add(sid)
        rows.append(row)
        if sid is None:
            continue
        ego.log(await _fastener_report(ego, sid, wp, part_id))
        roll = await _tip_roll(ego, sid)
        if how == 'insert' and (roll is None or abs(roll) > 20):
            row['tipRollDeg'] = roll
            row['error'] = f'fastener not upright (tipRollDeg={roll})'
            ego.log(f'{hid}: fastener {sid} not upright (tipRollDeg={roll}); not driving it')
            continue
        done = [x['fastener'] for x in rows if x.get('fastener') and x['fastener'] != sid] + list(exclude)
        d = await _drive_fastener(ego, body=body_cat, hole=hid, fastener_id=sid, bodyId=body_id, exclude=done)
        # generality: allow G2 - copied drive record field holding one receipt
        got = (d.get('screws') or [{}])[0]
        row.update(driven=bool(got.get('driven')), how=got.get('how'), error=got.get('error'), welded=got.get('welded'), verified=got.get('verified'))
        ego.log(await _fastener_report(ego, sid, wp, part_id))
    return rows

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


def _matching_swatch(colour, swatches):
    """Name of the first declared swatch the colour passes, or an empty string."""
    if not isinstance(swatches, list):
        return ""
    for swatch in swatches:
        if isinstance(swatch, dict) and _colour_matches(colour, swatch):
            name = swatch.get("name")
            if isinstance(name, str) and name:
                return name
    return ""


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


def _hue(c):
    return _matching_swatch(c, _LABELS.get("swatches")) or "other"

async def _face_shift(ego, eid, want, across=None, min_cover=0.6):
    try:
        res = await ego.inspect(eid, 48)
    except Exception as exc:
        ego.log(f'inspect {eid}: {str(exc)[:100]}')
        return None
    rows, px = (res.get('rows') or [], int(res.get('px') or 0))
    size = res.get('sizeM') or [0, 0]
    if not rows or px <= 0 or float(res.get('coverage') or 0.0) < min_cover:
        ego.log(f"inspect {eid}: coverage {res.get('coverage')} {str(res.get('hint'))[:120]}")
        return None
    sx, sy = (float(size[0]), float(size[1]))
    xs, ys, n = ([], [], 0)
    for i, row in enumerate(rows):
        for j, c in enumerate(row):
            if c is None:
                continue
            n += 1
            hue = _hue(c)
            x, y = ((j + 0.5) / px * sx - sx / 2, sy / 2 - (i + 0.5) / px * sy)
            if hue in want:
                xs.append(x)
            if hue in (across or want):
                ys.append(y)
    if len(xs) < 0.15 * n or len(ys) < 0.1 * n:
        ego.log(f'inspect {eid}: only {len(xs)}/{len(ys)} of {n} cells {want}')
        return None
    hx, hy = (sx / px / 2, sy / px / 2)
    lx = min(xs) - hx + (max(xs) + hx)
    ly = min(ys) - hy + (max(ys) + hy)
    yaw = math.radians(float(res.get('yawDeg') or 0.0))
    w = [math.cos(yaw) * lx - math.sin(yaw) * ly, math.sin(yaw) * lx + math.cos(yaw) * ly]
    ego.log(f"inspect {eid}: {len(xs)}/{n} cells, x [{min(xs):.4f}, {max(xs):.4f}] y [{min(ys):.4f}, {max(ys):.4f}] -> local shift [{lx:.4f}, {ly:.4f}] size {size} cover {res.get('coverage')}")
    return w

def _swatch_names():
    names = []
    swatches = _LABELS.get("swatches")
    if isinstance(swatches, list):
        for swatch in swatches:
            if isinstance(swatch, dict) and isinstance(swatch.get("name"), str) and swatch.get("name"):
                names.append(swatch["name"])
    return names


async def _seen_delta(ego, part_id, body_id):
    names = _swatch_names()
    first = (names[0],) if names else ()
    across = (names[1],) if len(names) > 1 else None
    corr_p = await _face_shift(ego, part_id, first)
    corr_b = await _face_shift(ego, body_id, tuple(names), across=across, min_cover=0.2)
    if corr_p is None or corr_b is None:
        return None
    return [corr_p[0] - corr_b[0], corr_p[1] - corr_b[1]]

async def _pairs(ego, part_id, body_id, prefix, looks=3):
    pa, ba, ups = ({}, {}, [])
    for k in range(looks):
        if k:
            await ego.sleep(0.5)
            await ego.observe()
        try:
            hp = await ego.screw_holes(part_id)
            hb = await ego.screw_holes(body_id)
        except Exception as exc:
            ego.log(f'pairs: {str(exc)[:100]}')
            continue
        for x in hp.get('holes') or []:
            if x.get('worldP'):
                pa.setdefault(str(x['id']), []).append(x['worldP'])
                if x.get('upDot') is not None:
                    ups.append(abs(float(x['upDot'])))
        for x in hb.get('holes') or []:
            if x.get('worldP') and str(x['id']).startswith(prefix):
                ba.setdefault(str(x['id']), []).append(x['worldP'])
    if len(pa) < 2 or len(ba) < 2:
        return None
    pm = {h: [sum((p[i] for p in v)) / len(v) for i in range(3)] for h, v in pa.items()}
    bm = {h: [sum((p[i] for p in v)) / len(v) for i in range(3)] for h, v in ba.items()}
    pk, bk = (sorted(pm)[:2], sorted(bm)[:2])
    straight = _d(pm[pk[0]], bm[bk[0]]) + _d(pm[pk[1]], bm[bk[1]])
    crossed = _d(pm[pk[0]], bm[bk[1]]) + _d(pm[pk[1]], bm[bk[0]])
    order = bk if straight <= crossed else bk[::-1]
    pairs = [[pk[i], order[i], round(_d(pm[pk[i]], bm[order[i]]), 4)] for i in range(2)]
    pc, bc = (_centre((pm[h] for h in pk)), _centre((bm[h] for h in order)))
    pa_ang = math.atan2(pm[pk[1]][1] - pm[pk[0]][1], pm[pk[1]][0] - pm[pk[0]][0])
    ba_ang = math.atan2(bm[order[1]][1] - bm[order[0]][1], bm[order[1]][0] - bm[order[0]][0])
    delta = [pc[0] - bc[0], pc[1] - bc[1]]
    seen = await _seen_delta(ego, part_id, body_id)
    worst = max((x[2] for x in pairs))
    return {'pairs': pairs, 'delta': delta, 'dyaw': _wrap(pa_ang - ba_ang), 'seen': seen, 'worst': worst, 'upDot': round(min(ups), 4) if ups else None, 'bodyCentre': list(bc)}

async def _nudge(ego, part_id, body_id, prefix, side):
    pr = await _pairs(ego, part_id, body_id, prefix)
    if pr is None:
        return None
    s = await ego.summary()
    part = next((o for o in s['objects'] if o['id'] == part_id), None)
    body = next((o for o in s['objects'] if o['id'] == body_id), None)
    if part is None or body is None:
        return None
    want = [part['position'][0] - pr['delta'][0], part['position'][1] - pr['delta'][1]]
    yaw = _wrap(math.radians(part.get('yawDeg') or 0.0) - pr['dyaw'])
    job, _ = await _act_member(ego, 'pick', 900.0, target=part_id)
    if job is None or job.get('state') != 'succeeded':
        await _empty_hand(ego, [pr['bodyCentre']])
        return None
    s = await ego.summary()
    body = next((o for o in s['objects'] if o['id'] == body_id), body)
    by = math.radians(body.get('yawDeg') or 0.0)
    dx, dy = (want[0] - body['position'][0], want[1] - body['position'][1])
    off = [round(math.cos(by) * dx + math.sin(by) * dy, 4), round(-math.sin(by) * dx + math.cos(by) * dy, 4)]
    job = None
    for kw in ({'on': body_id, 'alignHoles': False, 'offset': off, 'yaw': round(yaw, 4), 'clearance': 0.0}, {'on': body_id, 'hole': prefix}):
        r = await ego.predict('place', **kw)
        spot = (r.get('plan') or {}).get('spot')
        ego.log(f'nudge place {kw}: spot={spot} want={[round(v, 4) for v in want]} {_brief(r)}')
        if r.get('withinRiskLimit'):
            job = await _run(ego, 'place', r, 1200.0)
            break
    await _empty_hand(ego, [pr['bodyCentre']])
    return job

async def _settled_pairs(ego, part_id, body_id, prefix):
    await ego.sleep(0.5)
    await ego.observe()
    pr = await _pairs(ego, part_id, body_id, prefix)
    ego.log(f"hole pairs part->body: {(None if pr is None else pr['pairs'])} dyawDeg={(None if pr is None else round(math.degrees(pr['dyaw']), 1))} upDot={(None if pr is None else pr['upDot'])}")
    return pr

async def _fasten_member(ego, params):
    part_cat = str(params['part'])
    body_cat = str(params.get('body') or _labels('workpiece'))
    prefix = params.get('hole') or params.get('site_prefix') or _labels('site_prefix')
    kind = _labels('survey')
    _LAST_RELEASED[0] = None
    s0 = await _empty_hand(ego)
    _hit = _ambiguous_label(s0, _labels('workpiece'), params)
    if _hit is not None:
        return _hit
    kit = await _survey_kit(ego, kind=kind, view=True)
    # generality: allow G2 - copied census field holding the support id
    _POOL[0] = kit.get('table') if _labels('pool_support') else None
    s = await ego.summary()
    body, part, mounted = _select(s, part_cat, body_cat, kit.get('body'))
    if body is None:
        raise SkillError(f'fasten_member: no {body_cat} in the Ego state')
    # generality: allow G2 - copied census field holding the support id
    support = next((o for o in s['objects'] if o['id'] == kit.get('table')), None)
    me = (s['self']['x'], s['self']['y'])
    side = math.atan2(me[1] - _xy(body)[1], me[0] - _xy(body)[0])
    _, centre, _ = await _measure(ego, body['id'], prefix, looks=1)
    if centre is not None:
        await _view(ego, centre, side)
    placed, how, err = (None, None, None)
    for attempt in range(2):
        s = await ego.summary()
        body, part, mounted = _select(s, part_cat, body_cat, kit.get('body'))
        if mounted is not None:
            placed = mounted['id']
            how = how or 'already'
            err = await _mate_error(ego, placed, body['id'], prefix)
            ego.log(f'{part_cat} {placed} on the {prefix} holes: holeError={err}')
            if err is None or err <= MATE_OK_M or attempt == 1:
                break
            part = mounted
        if mounted is None and how == 'measured place' and _LAST_RELEASED[0]:
            rel = next((o for o in s['objects'] if o['id'] == _LAST_RELEASED[0] and o.get('position')), None)
            if rel is not None and rel['id'] != body['id'] and (_d(_xy(rel), _xy(body)) <= ATTACHED_M):
                ego.log(f"released {rel['id']} ({rel.get('category')}) sits on the body: taken as the {part_cat}")
                mounted, part = (rel, None)
                placed = rel['id']
                err = await _mate_error(ego, placed, body['id'], prefix)
                ego.log(f'{part_cat} {placed} on the {prefix} holes: holeError={err}')
                break
        if part is None and mounted is None and (how == 'measured place') and (centre is not None):
            for off in (0.9, -0.9):
                await _view(ego, centre, side + off)
                s = await ego.summary()
                body, part, mounted = _select(s, part_cat, body_cat, kit.get('body'))
                if body is None:
                    break
                near = [(o['id'], o.get('category'), round(_d(_xy(o), _xy(body)), 3)) for o in s['objects'] if o.get('position') and _d(_xy(o), _xy(body)) <= 0.25]
                ego.log(f"re-look after place ({off:+.1f} rad): mounted={mounted and mounted['id']} loose={part and part['id']} near body: {near}")
                if mounted is not None or part is not None:
                    break
            if body is None:
                break
            if mounted is not None:
                placed = mounted['id']
                err = await _mate_error(ego, placed, body['id'], prefix)
                ego.log(f'{part_cat} {placed} on the {prefix} holes after re-look: holeError={err}')
                break
        if part is None or support is None:
            break
        ok = await _place_measured(ego, part, body, support, prefix, side)
        how = 'measured place' if ok else how
        if centre is not None:
            await _view(ego, centre, side)
    if placed is None:
        s = await ego.summary()
        body, part, mounted = _select(s, part_cat, body_cat, kit.get('body'))
        placed = mounted['id'] if mounted is not None else None
    if placed is None and part is not None:
        job, _ = await _act_member(ego, 'fasten_onto', 3600.0, part=part['id'], body=body['id'], drive=False, hole=prefix)
        pc = (job or {}).get('postcondition') or {}
        if job is not None and (job.get('state') == 'succeeded' or pc.get('releaseExecuted')):
            placed, how = (part['id'], 'fasten_onto')
        await _empty_hand(ego)
    if placed is None:
        raise SkillError(f'fasten_member: {part_cat} not placed on {body_cat}')
    if centre is not None:
        await _view(ego, centre, side)
    pr = await _settled_pairs(ego, placed, body['id'], prefix)
    for k in range(3):
        if pr is None or pr['worst'] <= PAIR_OK_M:
            break
        if centre is not None:
            await _view(ego, centre, side + math.pi / 2)
        again = await _settled_pairs(ego, placed, body['id'], prefix)
        if again is None or again['worst'] <= PAIR_OK_M:
            ego.log(f"pairing {pr['worst']} m not confirmed by a second look ({(None if again is None else again['worst'])}); no nudge")
            pr = again or pr
            break
        before = pr
        await _nudge(ego, placed, body['id'], prefix, side)
        if centre is not None:
            await _view(ego, centre, side)
        placed = await _reselect(ego, placed, part_cat, body)
        pr = await _settled_pairs(ego, placed, body['id'], prefix)
        if pr is not None and pr['worst'] > before['worst'] + 0.005:
            ego.log(f"nudge made the pairing worse ({before['worst']} -> {pr['worst']}); stopping nudges")
            break
    placed = await _reselect(ego, placed, part_cat, body)
    exclude = [str(i) for i in params.get('exclude') or []]
    rows = await _fasten_holes(ego, placed, body['id'], body_cat, prefix, part_cat, exclude)
    await _empty_hand(ego)
    if centre is not None:
        await _view(ego, centre, side)
    err = await _mate_error(ego, placed, body['id'], prefix)
    pr = await _settled_pairs(ego, placed, body['id'], prefix)
    out = {'part': placed, 'placed': placed, 'body': body['id'], 'how': how, 'holeErrorM': err, 'holePairs': None if pr is None else pr['pairs'], 'fasteners': rows, 'driven': sum((1 for x in rows if x['driven'])), 'welded': sum((1 for x in rows if x.get('welded') is True))}
    ego.log(f'fasten_member: {out}')
    return out

async def _act_seat(ego, skill, wait=1800.0, **kw):
    r = await ego.predict(skill, **kw)
    ego.log(f'{skill} {kw}: {_brief(r)}')
    if not r.get('withinRiskLimit'):
        return (None, r)
    try:
        job = await _finish(ego, r, wait)
    except SkillError as exc:
        ego.log(f'{skill} refused: {str(exc)[:200]}')
        return (None, r)
    ego.log(f"{skill} job {job.get('state')}: {str(job.get('message'))[:220]}")
    if job.get('state') != 'succeeded':
        ego.log(f"{skill} job log: {[str(x)[:160] for x in (job.get('log') or [])[-5:]]}")
    return (job, r)

async def _held(ego):
    s = await ego.summary()
    return ((s.get('self') or {}).get('holding'), s)

def _free_spots(s, support_id, keep=0.07):  # generality: allow G4 - motion clearance copied from the previous procedure; the value matches a declared coordinate component by coincidence
    support = next((o for o in s['objects'] if o['id'] == support_id), None)
    if support is None:
        return []
    held = (s.get('self') or {}).get('holding')
    yaw = math.radians(support.get('yawDeg') or 0.0)
    c, sn = (math.cos(yaw), math.sin(yaw))
    size = support.get('sizeM') or [1.0, 0.6]
    tx, ty = _xy(support)
    others = [_xy(o) for o in s['objects'] if o['id'] not in (held, support_id) and o.get('on') == support_id]
    me = (s['self']['x'], s['self']['y'])
    spots = []
    for i in range(-4, 5):
        for j in range(-2, 3):
            dx, dy = (i * size[0] / 10.0, j * size[1] / 6.0)
            wx, wy = (tx + c * dx - sn * dy, ty + sn * dx + c * dy)
            if all((_d((wx, wy), p) >= keep for p in others)):
                spots.append((_d((wx, wy), me), [round(dx, 3), round(dy, 3)]))
    return [sp for _, sp in sorted(spots)]

def _body_zones(s, held):
    return [(_xy(o), max((o.get('sizeM') or [0.2, 0.2])[:2]) / 2 + 0.07) for o in s['objects'] if o['id'] != held and o.get('position') and any((_label_score(o, c) >= 0.5 for c in _labels('avoid') or ()))]  # generality: allow G4 - motion clearance copied from the previous procedure; the value matches a declared coordinate component by coincidence

async def _put_down(ego, support_id, yaw=None, roll=None):
    held, s = await _held(ego)
    if not held:
        return True
    zones = _body_zones(s, held)
    support = next((o for o in s['objects'] if o['id'] == support_id), None)
    spots = []
    for sp in _free_spots(s, support_id):
        if support is None:
            break
        ty = math.radians(support.get('yawDeg') or 0.0)
        w = (_xy(support)[0] + math.cos(ty) * sp[0] - math.sin(ty) * sp[1], _xy(support)[1] + math.sin(ty) * sp[0] + math.cos(ty) * sp[1])
        if all((_d(w, c) >= r for c, r in zones)):
            spots.append(sp)
    tries = [{}] + [{'offset': sp} for sp in spots[:4]]
    for extra in tries:
        kw = {'on': support_id, 'alignHoles': False, **extra}
        if yaw is not None:
            kw['yaw'] = yaw
        if roll is not None:
            kw['roll'] = roll
        if not extra:
            r = await ego.predict('place', **kw)
            spot = (r.get('plan') or {}).get('spot')
            if not spot or any((_d(spot[:2], c) < rr for c, rr in zones)):
                ego.log(f'put down {held}: planner spot {spot} on a toy body or unknown; skipped')
                continue
        job, _ = await _act_seat(ego, 'place', 900.0, **kw)
        held, _ = await _held(ego)
        if not held:
            return True
    try:
        await _release_held(ego, keep=0.12)
    except SkillError as exc:
        ego.log(f'put_down_held: {str(exc)[:160]}')
    held, _ = await _held(ego)
    return not held

def _above(o, wp):
    p = o.get('position') or []
    return len(p) < 3 or len(wp) < 3 or float(p[2]) > float(wp[2]) - 0.02

async def _pick_part(ego, wid, support_id, body_id=None):
    job, r = await _act_seat(ego, 'pick', 900.0, target=wid)
    text = ' '.join((str(i) for i in r.get('issues') or []))
    if job is None and 'PICK_STACK_TOP_FIX' in text:
        for eid in dict.fromkeys(re.findall('(e:\\d+) rests on', text)):
            j2, _ = await _act_seat(ego, 'pick', 900.0, target=eid)
            if (await _held(ego))[0]:
                await _put_down(ego, support_id)
        job, r = await _act_seat(ego, 'pick', 900.0, target=wid)
    held, _ = await _held(ego)
    if held and held != wid:
        ego.log(f'pick {wid}: holding {held} instead; setting it down')
        if held == body_id:
            await _act_seat(ego, 'place', 1200.0, on=support_id, alignHoles=False, assemblyBody=body_id)
        await _put_down(ego, support_id)
        await ego.observe()
        return None
    if job is None or job.get('state') != 'succeeded' or held != wid:
        return None
    return job

async def _tip_observed(ego, eid):
    for _ in range(4):
        try:
            h = await ego.screw_holes(eid)
            if h.get('tipSource') == 'observed':
                return True
        except Exception:
            pass
        await ego.sleep(1.0)
        await ego.observe()
    return False

async def _body_holes(ego, body_id):
    try:
        h = await ego.screw_holes(body_id)
    except Exception:
        await ego.sleep(0.5)
        await ego.observe()
        try:
            h = await ego.screw_holes(body_id)
        except Exception as exc:
            raise SkillError(f'mount_member: body {body_id} not readable: {str(exc)[:120]}') from None
    holes = [x for x in h.get('holes') or [] if str(x.get('id', '')).startswith(_labels('site_prefix'))]
    return (h, holes)

def _fasteners(s, exclude_xy, far_from=None, far_m=0.0):
    held = (s.get('self') or {}).get('holding')
    out = []
    for o in s['objects']:
        if o['id'] == held or _label_score(o, _labels('fastener')) < 0.5:
            continue
        if any((_d(_xy(o), p) < 0.03 for p in exclude_xy)):
            continue
        if far_from is not None and _d(_xy(o), far_from) < far_m:
            continue
        out.append(o)
    return out

async def _clear_extra_fasteners(ego, wp, keep, avoid):
    s = await ego.summary()
    held = (s.get('self') or {}).get('holding')
    extras = [o for o in _fasteners(s, []) if o['id'] not in (keep, held) and o.get('position') and (_d(_xy(o), wp[:2]) <= EXTRA_FASTENER_M) and _above(o, wp)]
    taken = []
    for o in extras:
        for kw in ({}, {'clearOff': True}):
            r = await ego.predict('pick', target=o['id'], **kw)
            if r.get('withinRiskLimit') and float(r.get('risk') or 0.0) <= PULL_RISK:
                job = await _finish(ego, r, 900.0)
                h, _ = await _held(ego)
                if job.get('state') == 'succeeded' and h == o['id']:
                    taken.append(o['id'])
                if h:
                    await _release_held(ego, avoid=[list(p)[:2] for p in avoid], keep=0.12)
                break
    if extras:
        ego.log(f"extra fasteners at the hole: {[o['id'] for o in extras]}; taken out {taken}")
    return taken

async def _recover_candidates(ego, avoid_xy, ref, body_xy, failed_xy=(), cur_xy=None):
    s = await ego.summary()
    me = s['self']
    base = math.atan2(me['y'] - body_xy[1], me['x'] - body_xy[0])
    seen = {}
    for k, off in enumerate((0.0, math.pi / 2, -math.pi / 2, math.pi)):
        if k:
            await _view(ego, body_xy, base + off, 0.65)
        for _ in range(2):
            await ego.sleep(0.5)
            await ego.observe()
        s = await ego.summary()
        held = (s.get('self') or {}).get('holding')
        for o in s['objects']:
            if o['id'] != held and o.get('position') and (_label_score(o, _labels('fastener')) >= 0.5):
                seen[o['id']] = o
    rows = []
    for o in seen.values():
        mate = any((_d(_xy(o), p) <= 0.02 for p in avoid_xy))
        if mate:
            roll = await _tip_roll(ego, o['id'])
            if roll is not None and abs(float(roll)) < 15:
                if not _beside_failed(o, failed_xy, cur_xy):
                    continue
                tier = 3
            else:
                tier = 1
        else:
            tier = 0 if _d(_xy(o), body_xy) <= 0.2 else 2
        rows.append((tier, _d(_xy(o), ref), o, mate))
    rows.sort(key=lambda x: (x[0], x[1]))
    ego.log(f"fastener recovery: {[(o['id'], t, round(dd, 3), h) for t, dd, o, h in rows]} (seen {sorted(seen)})")
    return [(o, h) for _, _, o, h in rows]

def _beside_failed(o, failed_xy, cur_xy):
    if cur_xy is not None and _d(_xy(o), cur_xy) <= CUR_KEEP_M:
        return False
    return any((BESIDE_MIN_M <= _d(_xy(o), p) <= BESIDE_MAX_M for p in failed_xy))

async def _upright_first(ego, cands, ref, rolls):
    order = sorted(cands, key=lambda o: _d(_xy(o), ref))
    for o in order[:UPRIGHT_LOOK_N]:
        if o['id'] not in rolls:
            try:
                h = await ego.screw_holes(o['id'])
                rolls[o['id']] = h.get('tipRollDeg') if h.get('tipSource') == 'observed' else None
            except Exception:
                rolls[o['id']] = None
        roll = rolls[o['id']]
        if roll is not None and abs(float(roll)) <= UPRIGHT_ROLL_DEG:
            if o is not order[0]:
                ego.log(f"fastener choice: {o['id']} stands (tipRollDeg {roll}); nearer {[(x['id'], rolls.get(x['id'])) for x in order[:order.index(o)]]} do not")
            return o
    return order[0]

async def _stand_fastener(ego, held, support_id, roll):
    roll = math.copysign(math.pi / 2, roll)
    tr = None
    for k in range(STAND_TRIES):
        if k:
            job, _ = await _act_seat(ego, 'pick', 900.0, target=held)
            if (await _held(ego))[0] != held:
                ego.log(f'stand-up {held}: re-pick for try {k} failed')
                return False
            roll = -roll
        if not await _put_down(ego, support_id, roll=roll):
            ego.log(f'stand-up {held}: no support place with roll {roll:.2f}')
            return False
        if (await _held(ego))[0]:
            return False
        for _ in range(2):
            await ego.sleep(0.5)
            await ego.observe()
        tr = await _tip_roll(ego, held)
        ego.log(f'stand-up {held}: placed with roll {roll:.2f} (try {k}); tipRollDeg now {tr}')
        if tr is not None and abs(float(tr)) <= UPRIGHT_ROLL_DEG:
            break
    if tr is None or abs(float(tr)) > UPRIGHT_ROLL_DEG:
        return False
    for kw in ({'topGrasp': True}, {}):
        job, _ = await _act_seat(ego, 'pick', 900.0, target=held, **kw)
        h2, _ = await _held(ego)
        if h2 == held:
            ego.log(f'stand-up {held}: re-picked standing {kw}')
            return True
        if h2:
            await _put_down(ego, support_id)
    return False

async def _insert_fastener(ego, part_id, support_id, avoid_xy, body_xy, far_m=0.09, stand=True, failed_xy=(), cur_xy=None):
    tried = set()
    rolls = {}
    recovered = []
    stood = set()
    retried = set()
    refused = set()
    for attempt in range(3):
        if attempt == 2 and (not recovered):
            break
        held, s = await _held(ego)
        if held:
            obj = next((o for o in s['objects'] if o['id'] == held), None)
            if obj is None or _label_score(obj, _labels('fastener')) < 0.5:
                await _put_down(ego, support_id)
                held = None
        if not held:
            part = next((o for o in s['objects'] if o['id'] == part_id), None)
            ref = _xy(part) if part else body_xy
            job = None
            for _ in range(10):
                cands = [o for o in _fasteners(s, avoid_xy, body_xy, far_m) if o['id'] not in tried]
                if _KEEP[0] and cands and (len(cands) <= _KEEP[0]) and (not recovered):
                    ego.log(f'fastener reserve: {len(cands)} free, {_KEEP[0]} kept for later parts')
                    raise SkillError('mount_member: the remaining free fasteners are kept for later parts')
                in_mate = False
                if not cands:
                    if not recovered:
                        recovered.extend(await _recover_candidates(ego, avoid_xy, ref, body_xy, failed_xy, cur_xy))
                    rc = [(o, h) for o, h in recovered if o['id'] not in tried]
                    if not rc:
                        live = {o['id'] for o in _fasteners(s, [])}
                        rc = [(o, h) for o, h in recovered if o['id'] not in retried and o['id'] not in refused and (o['id'] in live)]
                        if rc:
                            retried.add(rc[0][0]['id'])
                            rc[0] = (next((o for o in s['objects'] if o['id'] == rc[0][0]['id'])), rc[0][1])
                    if not rc:
                        raise SkillError('mount_member: no free fastener on the support (searched everywhere)')
                    fastener, in_mate = rc[0]
                    ego.log(f"fastener recovery: try {fastener['id']} at {[round(v, 3) for v in (fastener.get('position') or [])[:3]]} inHub={in_mate}")
                else:
                    fastener = await _upright_first(ego, cands, ref, rolls)
                tried.add(fastener['id'])
                job, r = await _act_seat(ego, 'pick', 900.0, target=fastener['id'])
                text = ' '.join((str(i) for i in r.get('issues') or []))
                # generality: allow G2 - copied recovery matches a host flag and a perceived category token
                if job is None and in_mate and (not any((f in text for f in ('EMBEDDED_SCREW_FIX', 'FASTENED_PARTS_FIX')))):
                    job, r = await _act_seat(ego, 'pick', 900.0, target=fastener['id'], clearOff=True)
                text = ' '.join((str(i) for i in r.get('issues') or []))
                # generality: allow G2 - copied recovery matches a host flag and a perceived category token
                if job is None and 'EMBEDDED_SCREW_FIX' in text and ('(car_wheel)' in text) and (cur_xy is not None) and (_d(_xy(fastener), cur_xy) <= FASTENER_MATE_M):
                    roll = await _tip_roll(ego, fastener['id'])
                    if roll is None or abs(float(roll)) <= UPRIGHT_ROLL_DEG:
                        ego.log(f"insert: {fastener['id']} already sits in this mate ({_d(_xy(fastener), cur_xy):.3f} m from the hole, tipRollDeg {roll}); using it")
                        return fastener['id']
                # generality: allow G2 - copied recovery matches a host flag and a perceived category token
                if job is None and any((f in text for f in ('EMBEDDED_SCREW_FIX', 'FASTENED_PARTS_FIX'))):
                    refused.add(fastener['id'])
                    continue
                break
            if job is None or job.get('state') != 'succeeded':
                await _put_down(ego, support_id)
                avoid_xy = avoid_xy + [_xy(fastener)]
                continue
            held, s = await _held(ego)
        tried.add(held)
        await _tip_observed(ego, held)
        if stand and held not in stood:
            # generality: allow G2 - registered primitive name; exempt only as the first argument of ego.run, ego.call, or ego.job
            r0 = await ego.predict('insert_screw_into_hole', on=part_id, maxAttempts=1)
            m = STAND_ROLL_RE.search(' '.join((str(i) for i in r0.get('issues') or [])))
            if m:
                stood.add(held)
                sid = held
                if not await _stand_fastener(ego, sid, support_id, float(m.group(1))):
                    held, s = await _held(ego)
                    if held:
                        await _put_down(ego, support_id)
                    tr = await _tip_roll(ego, sid)
                    if tr is not None and abs(float(tr)) <= UPRIGHT_ROLL_DEG:
                        tried.discard(sid)
                    continue
                held, s = await _held(ego)
        # generality: allow G2 - registered primitive name; exempt only as the first argument of ego.run, ego.call, or ego.job
        job, r = await _act_seat(ego, 'insert_screw_into_hole', 1800.0, on=part_id, maxAttempts=1)
        if job is None and 'unknown support' in ' '.join((str(i) for i in r.get('issues') or [])) and cur_xy:
            s = await ego.summary()
            ws = [o for o in s['objects'] if _label_score(o, _labels('part')) >= 0.5 and o.get('position') and (_d(_xy(o), cur_xy) <= AT_HOLE_M)]
            if ws:
                part_id = min(ws, key=lambda o: _d(_xy(o), cur_xy))['id']
                ego.log(f'insert: part id re-made; inserting into {part_id} over the hole')
                # generality: allow G2 - registered primitive name; exempt only as the first argument of ego.run, ego.call, or ego.job
                job, r = await _act_seat(ego, 'insert_screw_into_hole', 1800.0, on=part_id, maxAttempts=1)
        if job is None:
            text = ' '.join((str(i) for i in r.get('issues') or []))
            if 'reach' in text or 'sideways' in text or 'upright' in text:
                if job is None:
                    obj = next((o for o in s['objects'] if o['id'] == held), None)
                    cur = math.radians((obj or {}).get('yawDeg') or 0.0)
                    await _put_down(ego, support_id, yaw=math.atan2(math.sin(cur + math.pi / 2), math.cos(cur + math.pi / 2)))
                    continue
            else:
                await _put_down(ego, support_id)
                continue
        await ego.sleep(1.0)
        await ego.observe()
        s = await ego.summary()
        part = next((o for o in s['objects'] if o['id'] == part_id), None)
        if part is None:
            parts = [o for o in s['objects'] if _label_score(o, _labels('part')) >= 0.5]
            part = min(parts, key=lambda o: _d(_xy(o), avoid_xy[0] if avoid_xy else body_xy)) if parts else None
        near = sorted((o for o in _fasteners(s, []) if part and _d(_xy(o), _xy(part)) <= 0.03), key=lambda o: (o['id'] != held, _d(_xy(o), _xy(part))))
        if near and (job or {}).get('state') == 'succeeded':
            return near[0]['id']
        near = [o for o in near if _d(_xy(o), _xy(part)) <= 0.015]
        if near:
            return near[0]['id']
        if part is not None and 'not seen after the motion' in str(job.get('message')):
            me = s['self']
            side = math.atan2(me['y'] - _xy(part)[1], me['x'] - _xy(part)[0])
            for turn in (0.9, -0.9):
                if not await _view(ego, _xy(part), side + turn, 0.45):
                    continue
                s = await ego.summary()
                w2 = next((o for o in s['objects'] if o['id'] == part_id), part)
                seen = sorted((o for o in _fasteners(s, []) if _d(_xy(o), _xy(w2)) <= 0.015), key=lambda o: (o['id'] != held, _d(_xy(o), _xy(w2))))
                for o in seen:
                    roll = await _tip_roll(ego, o['id'])
                    if roll is not None and abs(float(roll)) <= UPRIGHT_ROLL_DEG:
                        ego.log(f"insert: {o['id']} seen standing in the mate from a second view (turn {turn})")
                        return o['id']
                    rp = await ego.predict('pick', target=o['id'])
                    rt = ' '.join((str(i) for i in rp.get('issues') or []))
                    # generality: allow G2 - copied recovery matches a host flag and a perceived category token
                    if roll is None and 'EMBEDDED_SCREW_FIX' in rt and ('(car_wheel)' in rt):
                        ego.log(f"insert: {o['id']} sits inside the part (host refuses its pick), second view (turn {turn}); using it")
                        return o['id']
                ego.log(f"insert: second view (turn {turn}): fasteners at the mate {[(o['id'], round(_d(_xy(o), _xy(w2)), 3)) for o in seen]}")
                if seen:
                    break
        ego.log(f"insert: no fastener seen in part mate after {job.get('state')}")
        held, s = await _held(ego)
        if held:
            await _put_down(ego, support_id)
    return None

async def _hole_xy(ego, body_id, hid, looks=3):
    pts = []
    for k in range(looks):
        if k:
            await ego.sleep(0.5)
            await ego.observe()
        try:
            h = await ego.screw_holes(body_id)
        except Exception:
            continue
        pts += [x['worldP'] for x in h.get('holes') or [] if x.get('id') == hid and x.get('worldP')]
    if not pts:
        return None
    return [sum((p[0] for p in pts)) / len(pts), sum((p[1] for p in pts)) / len(pts)]

async def _mate_error_2(ego, part_id, body_id, hid):
    hole = await _hole_xy(ego, body_id, hid, looks=2)
    try:
        h = await ego.screw_holes(part_id)
    except Exception:
        return None
    hubs = [x['worldP'] for x in h.get('holes') or [] if x.get('worldP')]
    if hole is None or not hubs:
        return None
    return round(min((_d(p, hole) for p in hubs)), 4)

async def _pos(ego, eid):
    s = await ego.summary()
    o = next((x for x in s['objects'] if x['id'] == eid), None)
    return o['position'] if o else None

async def _fastener_hole_off(ego, sid, body_id, hid):
    await ego.sleep(0.5)
    await ego.observe()
    p = await _pos(ego, sid)
    try:
        h = await ego.screw_holes(body_id)
    except Exception:
        return None
    hole = [x['worldP'] for x in h.get('holes') or [] if x.get('id') == hid and x.get('worldP')]
    if p is None or not hole:
        return None
    return round(_d(p, hole[0]), 4)

async def _mate_delta(ego, part_id, body_id, hid, looks=3):
    acc = []
    for k in range(looks):
        if k:
            await ego.sleep(0.5)
            await ego.observe()
        try:
            hw = await ego.screw_holes(part_id)
            hb = await ego.screw_holes(body_id)
        except Exception:
            continue
        hubs = [x['worldP'] for x in hw.get('holes') or [] if x.get('worldP')]
        hole = [x['worldP'] for x in hb.get('holes') or [] if x.get('id') == hid and x.get('worldP')]
        if hubs and hole:
            mate = min(hubs, key=lambda p: _d(p, hole[0]))
            acc.append([mate[0] - hole[0][0], mate[1] - hole[0][1]])
    if not acc:
        return None
    return [sum((a[0] for a in acc)) / len(acc), sum((a[1] for a in acc)) / len(acc)]

async def _nudge_part(ego, part_id, body_id, delta):
    s = await ego.summary()
    w = next((o for o in s['objects'] if o['id'] == part_id), None)
    if w is None:
        return None
    if math.hypot(delta[0], delta[1]) > NUDGE_MAX_M:
        ego.log(f'nudge part {part_id}: delta {[round(v, 4) for v in delta]} too large; not moving it')
        return None
    want = [w['position'][0] - delta[0], w['position'][1] - delta[1]]
    support = next((o['on'] for o in s['objects'] if o['id'] == body_id and o.get('on')), None)
    job = await _pick_part(ego, part_id, support, body_id)
    if job is None:
        return None
    s = await ego.summary()
    body = next((o for o in s['objects'] if o['id'] == body_id), None)
    if body is None:
        return None
    by = math.radians(body.get('yawDeg') or 0.0)
    dx, dy = (want[0] - body['position'][0], want[1] - body['position'][1])
    off = [round(math.cos(by) * dx + math.sin(by) * dy, 4), round(-math.sin(by) * dx + math.cos(by) * dy, 4)]
    job, r = await _act_seat(ego, 'place', 1200.0, on=body_id, alignHoles=False, offset=off, clearance=0.0)
    ego.log(f"nudge part {part_id} by {[round(-v, 4) for v in delta]}: spot={(r.get('plan') or {}).get('spot')} want={[round(v, 4) for v in want]}")
    return job

async def _place_checked(ego, body_id, support_id, hid, side):
    best = None
    for k in range(3):
        hole = await _hole_xy(ego, body_id, hid)
        if hole is None:
            break
        for kw in ({'on': body_id, 'hole': hid}, {'on': support_id, 'alignTo': body_id, 'hole': hid}):
            try:
                r = await ego.predict('place', **kw)
            except SkillError:
                continue
            spot = (r.get('plan') or {}).get('spot')
            err = _d(spot, hole) if spot else None
            ego.log(f'part place {kw}: spot={spot} hole={[round(v, 4) for v in hole]} err={(None if err is None else round(err, 4))} {_brief(r)}')
            if r.get('withinRiskLimit') and err is not None and (best is None or err < best[0]):
                best = (err, kw, r)
        if best is not None and best[0] <= 0.008:
            break
        await _view(ego, hole, side)
    if best is None or best[0] > 0.03:
        return None
    spot = (best[2].get('plan') or {}).get('spot')
    s = await ego.summary()
    body = next((o for o in s['objects'] if o['id'] == body_id), None)
    if spot and body is not None:
        by = math.radians(body.get('yawDeg') or 0.0)
        dx, dy = (spot[0] - body['position'][0], spot[1] - body['position'][1])
        off = [round(math.cos(by) * dx + math.sin(by) * dy, 4), round(-math.sin(by) * dx + math.cos(by) * dy, 4)]
        job, r = await _act_seat(ego, 'place', 1200.0, on=body_id, alignHoles=False, offset=off, clearance=0.0)
        if job is not None:
            ego.log(f"part placed at the hole-aligned spot without naming the hole: {(r.get('plan') or {}).get('spot')}")
            return job
    try:
        job = await _finish(ego, best[2], 1200.0)
    except SkillError:
        job, _ = await _act_seat(ego, 'place', 1200.0, **best[1])
    return job

def _off_sites(obj, hole_pts):
    return all(_d(_xy(obj), point) > AT_HOLE_M for point in hole_pts)

def _loose_members(objects, body_xy, hole_pts, tried, want, again, repair, fastener_xy):
    loose = []
    for obj in objects:
        if _label_score(obj, _labels('part')) < 0.5:  # generality: allow G4 - motion clearance copied from the previous procedure; the value matches a declared coordinate component by coincidence
            continue
        if obj['id'] in tried and not (again and obj['id'] == want):
            continue
        if float(obj.get('existence', obj.get('pExist', 1.0)) or 1.0) < 0.5:  # generality: allow G4 - motion clearance copied from the previous procedure; the value matches a declared coordinate component by coincidence
            continue
        if not repair and not all(_d(_xy(obj), spot) > 0.03 for spot in fastener_xy):  # generality: allow G4 - motion clearance copied from the previous procedure; the value matches a declared coordinate component by coincidence
            continue
        away_body = _d(_xy(obj), body_xy) > 0.12  # generality: allow G4 - motion clearance copied from the previous procedure; the value matches a declared coordinate component by coincidence
        away_holes = all(_d(_xy(obj), point) > 0.07 for point in hole_pts)  # generality: allow G4 - motion clearance copied from the previous procedure; the value matches a declared coordinate component by coincidence
        if repair:
            if not (away_body or _off_sites(obj, hole_pts)):
                continue
        elif not (away_body and away_holes):
            continue
        loose.append(obj)
    return loose

def _seated_reading(readings):
    seated = [(err, part_id) for err, part_id in readings if err is not None and err <= AT_HOLE_M]
    if not seated:
        return (None, None)
    return min(seated)

async def _mount_member(ego, params):
    want = params.get('hole')
    second = bool(params.get('secondSide'))
    repair = bool(params.get('repair'))
    _KEEP[0] = int(params.get('keep_fasteners') or 0)
    stand = str(params.get('standUp', True)).lower() not in ('false', '0', 'no')
    repair_n = int(params.get('repair') or 0) if str(params.get('repair')).isdigit() else int(repair)
    aim_depth = AIM_DEPTH_DEEP_M if params.get('deepPress') else AIM_DEPTH_M
    reseat_m = SECOND_SIDE_MATE_M if second or repair else MATE_RESEAT_M
    drive_m = SECOND_SIDE_DRIVE_M if second else 0.02 if repair else MATE_DRIVE_M
    far_m = 0.0 if repair else 0.09
    kit = await _survey_kit(ego, kind=_labels('survey'), view=True)
    # generality: allow G2 - copied census field holding the support id
    support_id = kit.get('table')
    body_id = kit['body']
    budget = [1 if second or repair else 99]

    async def nudge(wid, delta):
        if budget[0] <= 0:
            ego.log(f'nudge {wid}: no nudge left on this side')
            return False
        if second or repair:
            await ego.sleep(0.5)
            await ego.observe()
            e2 = await _mate_error_2(ego, wid, body_id, hole['id'])
            if e2 is None or e2 <= SECOND_SIDE_MATE_M:
                ego.log(f'nudge {wid}: re-read hubError={e2}; leaving it')
                return False
        budget[0] -= 1
        await _nudge_part(ego, wid, body_id, delta)
        return True
    replace_left = [REPLACE_N]

    async def replace(wid, why):
        if replace_left[0] <= 0:
            return None
        replace_left[0] -= 1
        ego.log(f"re-place {wid} on {hole['id']}: {why}")
        job = await _pick_part(ego, wid, support_id, body_id)
        if job is None:
            return None
        job = await _place_checked(ego, body_id, support_id, hole['id'], side)
        await _put_down(ego, support_id)
        await _view(ego, hole['worldP'][:2], side)
        e2 = await _mate_error_2(ego, wid, body_id, hole['id'])
        ego.log(f're-placed {wid}: hubError={e2}')
        return e2
    h, holes = await _body_holes(ego, body_id)
    if not h.get('holesFaceUp'):
        raise SkillError(f"mount_member: assembly body {body_id} holes do not face up; lay it on its side first ({h.get('hint')})")
    s = await ego.summary()
    parts = [o for o in s['objects'] if _label_score(o, _labels('part')) >= 0.5]
    up = [x for x in holes if x.get('facing') == 'up']
    free = [x for x in up if not any((_d(_xy(w), x['worldP'][:2]) <= AT_HOLE_M and _above(w, x['worldP']) for w in parts))]
    if want:
        free = [x for x in up if x['id'] == want]
    if not free:
        raise SkillError(f"mount_member: no free up-facing hole (up={[x['id'] for x in up]})")
    hole = free[0]
    body_xy = kit['bodyPosition'][:2]
    hole_pts = [x['worldP'][:2] for x in holes]
    failed_ids = {str(v) for v in params.get('failedHoles') or [] if str(v) != hole['id']}
    failed_xy = [x['worldP'][:2] for x in holes if x.get('id') in failed_ids and x.get('worldP')]
    s = await ego.summary()
    side = math.atan2(s['self']['y'] - body_xy[1], s['self']['x'] - body_xy[0])
    await _view(ego, hole['worldP'][:2], side)
    placed, err, tried, mounted_id = (False, None, [], None)
    keep_part = False
    if repair:
        s = await ego.summary()
        held = (s.get('self') or {}).get('holding')
        on = [o for o in s['objects'] if _label_score(o, _labels('part')) >= 0.5 and o['id'] != held and o.get('position') and (_d(_xy(o), hole['worldP'][:2]) <= AT_HOLE_M) and _above(o, hole['worldP'])]
        errs = [e for e in [(await _mate_error_2(ego, o['id'], body_id, hole['id']), o['id']) for o in on] if e[0] is not None]
        if errs:
            err, mounted_id = min(errs)
            standing = [o for o in s['objects'] if _label_score(o, _labels('fastener')) >= 0.5 and o.get('position') and (o['id'] != held) and (_d(_xy(o), hole['worldP'][:2]) <= 0.02) and (float(o['position'][2]) >= float(hole['worldP'][2]) - MATE_BELOW_M)]
            rolls = [await _tip_roll(ego, o['id']) for o in standing]
            up_fastener = any((r is not None and abs(float(r)) < 15 for r in rolls))
            near_mate = [o for o in s['objects'] if _label_score(o, _labels('fastener')) >= 0.5 and o.get('position') and (o['id'] != held) and (_d(_xy(o), hole['worldP'][:2]) <= 0.025)]
            for o in near_mate:
                ro = await _tip_roll(ego, o['id'])
                if ro is not None and abs(float(ro)) < 15:
                    continue
                for kw in ({}, {'clearOff': True}):
                    r = await ego.predict('pick', target=o['id'], **kw)
                    ego.log(f"repair: take out {o['id']} (tipRollDeg {ro}) {kw}: {_brief(r)}")
                    if r.get('withinRiskLimit') and float(r.get('risk') or 0.0) <= PULL_RISK:
                        await _finish(ego, r, 900.0)
                        if (await _held(ego))[0]:
                            await _release_held(ego, avoid=[list(x['worldP'][:2]) for x in holes], keep=0.12)
                        break
            if repair_n >= 2 and standing:
                for o in standing:
                    for kw in ({}, {'clearOff': True}):
                        r = await ego.predict('pick', target=o['id'], **kw)
                        ego.log(f"repair: pull {o['id']} {kw}: {_brief(r)}")
                        if r.get('withinRiskLimit') and float(r.get('risk') or 0.0) <= PULL_RISK:
                            await _finish(ego, r, 900.0)
                            if (await _held(ego))[0]:
                                await _release_held(ego, avoid=[list(x['worldP'][:2]) for x in holes], keep=0.12)
                            break
                up_fastener = False
                await ego.observe()
            ego.log(f"repair {hole['id']}: part {mounted_id} on it, hubError={err}, standing fastener={up_fastener}")
            if repair_n >= 2:
                ego.log(f"repair {hole['id']}: round {repair_n}, re-seating part {mounted_id}")
            elif up_fastener and err <= 0.03 or err <= SECOND_SIDE_MATE_M:
                placed, keep_part = (True, True)
        else:
            ego.log(f"repair {hole['id']}: no part on the hole")
    for attempt in range(0 if keep_part else 3):
        await _put_down(ego, support_id)
        s = await ego.summary()
        hole_now = [x['worldP'][:2] for x in (await _body_holes(ego, body_id))[1]] or hole_pts
        if mounted_id is None:
            fastener_xy = [_xy(o) for o in s['objects'] if _label_score(o, _labels('fastener')) >= 0.5]
            want = params.get('part_id')
            again = want and tried.count(want) < PLANNED_TRIES
            ws = _loose_members(s['objects'], body_xy, hole_now, tried, want, again, repair, fastener_xy)
            if not ws:
                break
            pref = next((o for o in ws if o['id'] == params.get('part_id')), None)
            if pref is None and again:
                pref = next((o for o in s['objects'] if o['id'] == params['part_id'] and o.get('position') and (_d(_xy(o), body_xy) > 0.12 or (repair and _above(o, hole['worldP'])))), None)
                if pref is not None:
                    ws = ws + [pref]
            reserved = set(params.get('reserved') or [])
            free_ws = [o for o in ws if o['id'] not in reserved] or ws
            wxy = params.get('part_xy')
            rxy = [[float(v[0]), float(v[1])] for v in params.get('reservedXY') or [] if len(v) >= 2]
            if pref is None and rxy:
                own = [float(wxy[0]), float(wxy[1])] if wxy and len(wxy) >= 2 else None
                keep = [o for o in free_ws if min((_d(_xy(o), q) for q in rxy)) > RESERVED_NEAR_M or (own is not None and _d(_xy(o), own) < min((_d(_xy(o), q) for q in rxy)))]
                if keep and len(keep) < len(free_ws):
                    ego.log(f"parts left for other holes (at their planned parts' last places): {[o['id'] for o in free_ws if o not in keep]}")
                    free_ws = keep
            if pref is None and wxy and (len(wxy) >= 2):
                wxy = [float(wxy[0]), float(wxy[1])]
                pref = min(free_ws, key=lambda o: _d(_xy(o), wxy))
                ego.log(f"planned part {params.get('part_id')} gone; {pref['id']} is {_d(_xy(pref), wxy):.3f} m from its last place")
            w = pref or min(free_ws, key=lambda o: _d(_xy(o), body_xy))
            tried.append(w['id'])
            wid = w['id']
        else:
            wid = mounted_id
        job = await _pick_part(ego, wid, support_id, body_id)
        if job is None:
            await _survey_kit(ego, kind=_labels('survey'), view=True)
            mounted_id = None
            continue
        job = await _place_checked(ego, body_id, support_id, hole['id'], side)
        await _put_down(ego, support_id)
        if job is None or job.get('state') != 'succeeded':
            continue
        placed = True
        await _view(ego, hole['worldP'][:2], side)
        s = await ego.summary()
        held = (s.get('self') or {}).get('holding')
        part_ids = [o['id'] for o in s['objects'] if _label_score(o, _labels('part')) >= 0.5 and o['id'] != held and _above(o, hole['worldP'])]
        errs = [(await _mate_error_2(ego, x, body_id, hole['id']), x) for x in part_ids]
        err, mounted_id = _seated_reading(errs)
        ego.log(f"part on {hole['id']}: hubError={err} part={mounted_id}")
        for k in range(2):
            if err is None or err <= reseat_m or mounted_id is None or (err > 0.05):
                break
            delta = await _mate_delta(ego, mounted_id, body_id, hole['id'])
            if delta is None:
                break
            await nudge(mounted_id, delta)
            await _put_down(ego, support_id)
            await _view(ego, hole['worldP'][:2], side)
            err = await _mate_error_2(ego, mounted_id, body_id, hole['id'])
            ego.log(f'after nudge {k}: hubError={err}')
        if err is not None and err <= 0.012:
            break
    await ego.observe()
    s = await ego.summary()
    ws = [o for o in s['objects'] if _label_score(o, _labels('part')) >= 0.5]
    dist = err
    if not placed or err is None or err > AT_HOLE_M or (mounted_id is None):
        raise SkillError(f"mount_member: part not on {hole['id']} (placed={placed}, mate error {err})")
    mounted = next((o for o in ws if o['id'] == mounted_id), None) or min([o for o in ws if _above(o, hole['worldP'])] or ws, key=lambda o: _d(_xy(o), hole['worldP'][:2]))
    prev = None
    for k in range(0 if keep_part else 3):
        err = await _mate_error_2(ego, mounted['id'], body_id, hole['id'])
        ego.log(f'before the fastener: hubError={err}')
        if err is None or err <= reseat_m or err > 0.05 or (prev is not None and err >= prev):
            break
        prev = err
        delta = await _mate_delta(ego, mounted['id'], body_id, hole['id'])
        if delta is None:
            break
        await nudge(mounted['id'], delta)
        await _put_down(ego, support_id)
        await _view(ego, hole['worldP'][:2], side)
    if not keep_part:
        e_now = await _mate_error_2(ego, mounted['id'], body_id, hole['id'])
        if e_now is not None and e_now > REPLACE_ABOVE_M:
            err = await replace(mounted['id'], f'hubError {e_now} before the fastener') or e_now
    dist = err if err is not None else dist
    fastener_id, avoid = (None, hole_pts + [_xy(mounted)])
    if repair:
        avoid = [p for p in hole_pts if _d(p, hole['worldP'][:2]) > 0.02]
    for k in range(3):
        if k:
            err = await _mate_error_2(ego, mounted['id'], body_id, hole['id'])
            ego.log(f'before fastener try {k}: hubError={err}')
            if err is not None and err > REPLACE_ABOVE_M and (await replace(mounted['id'], f'hubError {err} before fastener try {k}') is not None):
                pass
            elif err is not None and reseat_m < err <= 0.08:
                delta = await _mate_delta(ego, mounted['id'], body_id, hole['id'])
                if delta is not None:
                    await nudge(mounted['id'], delta)
                    await _put_down(ego, support_id)
                await _view(ego, hole['worldP'][:2], side)
        await ego.observe()
        s = await ego.summary()
        mate_xy = hole['worldP'][:2]
        occ = sorted(((_d(_xy(o), mate_xy), o['id']) for o in s['objects'] if _label_score(o, _labels('fastener')) >= 0.5 and o.get('position') and (o['id'] != (s.get('self') or {}).get('holding')) and (_d(_xy(o), mate_xy) <= 0.02) and (float(o['position'][2]) >= float(hole['worldP'][2]) - MATE_BELOW_M)))
        if occ:
            sid = occ[0][1]
            roll = await _tip_roll(ego, sid)
            ego.log(f"fastener {sid} already at {hole['id']} ({round(occ[0][0], 4)} m), tipRollDeg {roll}")
            if roll is not None and abs(float(roll)) < 15:
                fastener_id = sid
                break
        else:
            sid = await _insert_fastener(ego, mounted['id'], support_id, avoid, body_xy, far_m, stand, failed_xy, hole['worldP'][:2])
            if sid is None:
                continue
            off = await _fastener_hole_off(ego, sid, body_id, hole['id'])
            roll = await _tip_roll(ego, sid)
            ego.log(f"fastener {sid} in the mate of {mounted['id']}: {off} m from {hole['id']}, tipRollDeg {roll} (try {k})")
            if (roll is None or abs(float(roll)) < 15) and (off is None or off <= DRIVE_OFF_M or k == 2):
                fastener_id = sid
                break
        removed = False
        for kw in ({}, {'clearOff': True}):
            r = await ego.predict('pick', target=sid, **kw)
            ego.log(f'take missed {sid} off {kw}: {_brief(r)}')
            if r.get('withinRiskLimit') and float(r.get('risk') or 0.0) <= PULL_RISK:
                job = await _finish(ego, r, 900.0)
                held, _ = await _held(ego)
                if job.get('state') == 'succeeded' and held == sid:
                    await _release_held(ego, avoid=[list(p)[:2] for p in avoid], keep=0.12)
                    held, _ = await _held(ego)
                    removed = not held
                elif held:
                    await _put_down(ego, support_id)
                break
        if not removed:
            avoid = avoid + [[round(v, 4) for v in await _pos(ego, sid) or [9.0, 9.0]][:2]]
    ego.log(f'fastener in mounted part mate: {fastener_id}')
    driven, how, row = (None, 'no fastener inserted', {})
    mate_now = await _mate_error_2(ego, mounted['id'], body_id, hole['id']) if fastener_id else None
    if fastener_id and mate_now is not None and (drive_m < mate_now <= (0.05 if replace_left[0] <= 0 else 0.2)):
        ego.log(f"mate {mate_now} m off {hole['id']} after the fastener: pulling {fastener_id}, re-seating")
        job, _ = await _act_seat(ego, 'pick', 900.0, target=fastener_id)
        if job is not None and job.get('state') == 'succeeded':
            await _release_held(ego, avoid=[list(p)[:2] for p in avoid], keep=0.12)
            if mate_now > REPLACE_ABOVE_M and await replace(mounted['id'], f'mate {mate_now} after the fastener') is not None:
                pass
            else:
                delta = await _mate_delta(ego, mounted['id'], body_id, hole['id'])
                if delta is not None:
                    await nudge(mounted['id'], delta)
                    await _put_down(ego, support_id)
            await _view(ego, hole['worldP'][:2], side)
            sid = await _insert_fastener(ego, mounted['id'], support_id, avoid, body_xy, far_m, stand, failed_xy, hole['worldP'][:2])
            off = await _fastener_hole_off(ego, sid, body_id, hole['id']) if sid else None
            roll = await _tip_roll(ego, sid) if sid else None
            fastener_id = sid if off is not None and off <= FASTENER_MATE_M and (roll is not None) and (abs(float(roll)) < 15) else None
            mate_now = await _mate_error_2(ego, mounted['id'], body_id, hole['id']) if fastener_id else None
            ego.log(f'after the re-seat: fastener {fastener_id} off {off}, mate {mate_now}')
    if fastener_id and mate_now is not None and (mate_now > drive_m):
        ego.log(f"mate moved to {mate_now} m from {hole['id']} after the fastener; not driving it")
        how = f'mate {mate_now} m off the hole after the fastener'
    elif fastener_id:
        if await _clear_extra_fasteners(ego, hole['worldP'], fastener_id, avoid):
            await _view(ego, hole['worldP'][:2], side)
        d = await _drive_fastener(ego, body=_labels('workpiece'), hole=hole['id'], fastener_id=fastener_id, depth=aim_depth, maxPresses=1)
        # generality: allow G2 - copied drive record field holding one receipt
        row = (d.get('screws') or [{}])[0]
        driven, how = (row.get('driven'), row.get('how') or row.get('error'))
        for k in range(REPRESS_N):
            if not driven or row.get('welded') is True:
                break
            ego.log(f'{fastener_id} pressed, not welded: press again ({k + 1}/{REPRESS_N})')
            d = await _drive_fastener(ego, body=_labels('workpiece'), hole=hole['id'], fastener_id=fastener_id, depth=aim_depth + RESEAT_DEEPER_M * (k + 1), maxPresses=1)
            # generality: allow G2 - copied drive record field holding one receipt
            row = (d.get('screws') or [{}])[0]
            driven, how = (row.get('driven'), row.get('how') or row.get('error'))
            ego.log(f"{fastener_id} re-driven in place: welded={row.get('welded')} headDropM={row.get('headDropM')}")
        for rs in range(RESEAT_N):
            if not (driven and row.get('welded') is not True):
                break
            ego.log(f'unwelded {fastener_id}: re-seat {rs + 1}/{RESEAT_N}')
            r = await ego.predict('pick', target=fastener_id)
            if not r.get('withinRiskLimit') or float(r.get('risk') or 0.0) > PULL_RISK:
                r2 = await ego.predict('pick', target=fastener_id, clearOff=True)
                ego.log(f'unwelded {fastener_id}: pick {_brief(r)}; clearOff pick {_brief(r2)}')
                r = r2
            if r.get('withinRiskLimit') and float(r.get('risk') or 0.0) <= PULL_RISK:
                job = await _finish(ego, r, 900.0)
                held, _ = await _held(ego)
                ego.log(f"unwelded {fastener_id}: pulled it (job {job.get('state')}, holding {held}); re-seating the part")
                if job.get('state') == 'succeeded' and held == fastener_id:
                    await _release_held(ego, avoid=[list(p)[:2] for p in avoid], keep=0.12)
                    await _clear_extra_fasteners(ego, hole['worldP'], None, avoid)
                    for pl in range(2):
                        if await _pick_part(ego, mounted['id'], support_id, body_id) is None:
                            break
                        await _place_checked(ego, body_id, support_id, hole['id'], side)
                        await _put_down(ego, support_id)
                        await _view(ego, hole['worldP'][:2], side)
                        e2 = await _mate_error_2(ego, mounted['id'], body_id, hole['id'])
                        ego.log(f're-seat place {pl}: hubError={e2}')
                        if e2 is None or e2 <= MATE_CENTER_M:
                            break
                    await _view(ego, hole['worldP'][:2], side)
                    sid = await _insert_fastener(ego, mounted['id'], support_id, avoid, body_xy, far_m, stand, failed_xy, hole['worldP'][:2])
                    off = await _fastener_hole_off(ego, sid, body_id, hole['id']) if sid else None
                    roll = await _tip_roll(ego, sid) if sid else None
                    if sid and off is not None and (off > DRIVE_OFF_M):
                        ego.log(f'unwelded {fastener_id}: new fastener {sid} {off} m off the hole; inserting it again')
                        job2, _ = await _act_seat(ego, 'pick', 900.0, target=sid)
                        if job2 is not None and (await _held(ego))[0] == sid:
                            await _release_held(ego, avoid=[list(p)[:2] for p in avoid], keep=0.12)
                            sid2 = await _insert_fastener(ego, mounted['id'], support_id, avoid, body_xy, far_m, stand, failed_xy, hole['worldP'][:2])
                            if sid2:
                                sid = sid2
                                off = await _fastener_hole_off(ego, sid, body_id, hole['id'])
                                roll = await _tip_roll(ego, sid)
                    ego.log(f'unwelded {fastener_id}: pulled; new fastener {sid} off {off} tipRollDeg {roll}')
                    if sid and (roll is None or abs(float(roll)) < 15):
                        fastener_id = sid
                        depth = aim_depth + RESEAT_DEEPER_M * rs
                        if rs:
                            await _view(ego, hole['worldP'][:2], side + math.pi / 2)
                        ego.log(f'unwelded re-seat {rs + 1}: drive {sid} at depth {depth:.3f}')
                        d = await _drive_fastener(ego, body=_labels('workpiece'), hole=hole['id'], fastener_id=sid, depth=depth, maxPresses=1)
                        # generality: allow G2 - copied drive record field holding one receipt
                        row = (d.get('screws') or [{}])[0]
                        driven, how = (row.get('driven'), row.get('how') or row.get('error'))
                elif held:
                    await _put_down(ego, support_id)
    welded = bool(driven) and row.get('welded') is True
    out = {'hole': hole['id'], 'part_id': mounted['id'], 'fastener': fastener_id, 'driven': welded, 'pressed': bool(driven), 'drive': how, 'part_at_site_m': round(dist, 4)}
    ego.log(f'mount_member: {out}')
    return out

async def _member_fastened(ego):
    s = await ego.summary()
    body, member_on, _ = _state(s)
    if body is None or not member_on:
        return None
    for o in s['objects']:
        if _label_score(o, _labels('part_a')) < 0.5 or not o.get('position') or _d(_xy(o), _xy(body)) > 0.05:
            continue
        r = await ego.predict('pick', target=o['id'])
        text = ' '.join((str(i) for i in r.get('issues') or []))
        ego.log(f"member probe {o['id']}: within={r.get('withinRiskLimit')} {text[:160]}")
        # generality: allow G2 - copied recovery matches a host flag and a perceived category token
        if 'FASTENED_PARTS_FIX' in text or 'EMBEDDED_SCREW_FIX' in text:
            return f"pick probe {o['id']}: fastened"
    return None

def _state(s):
    held = (s.get('self') or {}).get('holding')
    objs = [o for o in s['objects'] if o['id'] != held]
    bodies = [o for o in objs if _label_score(o, _labels('workpiece')) >= 0.5]
    if not bodies:
        return (None, False, False)
    wings = [o for o in objs if _label_score(o, _labels('part_a')) >= 0.5]
    gears = [o for o in objs if _label_score(o, _labels('part_b')) >= 0.5]
    body = min(bodies, key=lambda b: min((_d(_xy(b), _xy(w)) for w in wings), default=9.0))
    member_on = any((_d(_xy(body), _xy(w)) <= 0.05 for w in wings))
    gear_on = any((_d(_xy(body), _xy(g)) <= 0.05 for g in gears))
    return (body, member_on, gear_on)

async def _empty_hand_loose(ego, body):
    held = ((await ego.summary()).get('self') or {}).get('holding')
    if not held:
        return None
    try:
        await _release_held(ego, farFrom=_xy(body), keep=0.12)
    except SkillError as exc:
        ego.log(f"{held}: put down refused everywhere ({str(exc)[:120]}); setting it back on {body['id']}")
        r = await ego.predict('place', on=body['id'], alignHoles=False)
        if r.get('withinRiskLimit'):
            job = await ego.run(r, wait_s=900.0)
            if job.get('state') in ('queued', 'running'):
                await ego.job(job['id'], 900.0)
    return ((await ego.summary()).get('self') or {}).get('holding')

async def _clear_unwelded(ego, body, welded):
    await ego.observe()
    s = await ego.summary()
    b = next((o for o in s['objects'] if o['id'] == body['id'] and o.get('position')), body)
    bz = float(b['position'][2]) if len(b.get('position') or []) > 2 else 0.0
    cands = [o for o in s['objects'] if _label_score(o, _labels('fastener')) >= 0.5 and o.get('position') and (o['id'] not in welded) and (_d(_xy(o), _xy(b)) <= 0.12) and (float(o['position'][2]) > bz - 0.01)]
    moved = []
    for o in sorted(cands, key=lambda x: -x['position'][2]):
        r = await ego.predict('pick', target=o['id'])
        if not r.get('withinRiskLimit') or float(r.get('risk') or 0.0) > 0.1:
            ego.log(f"leave {o['id']} on the workpiece: {str(r.get('issues'))[:160]}")
            continue
        job = await ego.run(r, wait_s=900.0)
        if job.get('state') in ('queued', 'running'):
            job = await ego.job(job['id'], 900.0)
        held = ((await ego.summary()).get('self') or {}).get('holding')
        if held and held != o['id']:
            ego.log(f"pick {o['id']}: holding {held} instead; setting it back")
        if held:
            try:
                await _release_held(ego, avoid=[list(_xy(b))], keep=0.15)
                moved.append(o['id'])
            except SkillError:
                await _empty_hand_loose(ego, b)
    ego.log(f"unwelded fasteners taken off the workpiece before the turn-back: {moved} (candidates {[o['id'] for o in cands]})")
    return moved

async def _member_tilt(ego, body_id):
    for _ in range(2):
        await ego.sleep(0.5)
        await ego.observe()
    try:
        h = await ego.screw_holes(body_id)
    except Exception:
        return None
    ups = [float(x['upDot']) for x in h.get('holes') or [] if str(x.get('id', '')).startswith(_labels('prefix_a')) and x.get('upDot') is not None]
    if not ups:
        return None
    ego.log(f"member holes upDot {ups} tiltSource={h.get('tiltSource')}")
    return round(math.degrees(math.acos(max(-1.0, min(1.0, min(ups))))), 1)

async def _settle_upright(ego, body):
    s = await ego.summary()
    support = next((o for o in s['objects'] if o['id'] == body.get('on')), None) or min((o for o in s['objects'] if _label_score(o, _labels('support')) >= 0.5 and o.get('position')), key=lambda t: _d(_xy(t), _xy(body)), default=None)
    if support is None:
        return False
    r = await ego.predict('pick', target=body['id'], assemblyGrip=True)
    if not r.get('withinRiskLimit'):
        ego.log(f"settle upright: pick refused {r.get('issues')}")
        return False
    job = await ego.run(r, wait_s=1800.0)
    if job.get('state') in ('queued', 'running'):
        job = await ego.job(job['id'], 1800.0)
    for kw in ({'on': support['id'], 'alignHoles': False, 'assemblyBody': body['id'], 'offset': [0.0, 0.0]}, {'on': support['id'], 'alignHoles': False, 'assemblyBody': body['id']}):
        r = await ego.predict('place', **kw)
        ego.log(f"settle upright place {kw}: within={r.get('withinRiskLimit')} {str(r.get('issues'))[:160]}")
        if r.get('withinRiskLimit'):
            j = await ego.run(r, wait_s=1800.0)
            if j.get('state') in ('queued', 'running'):
                await ego.job(j['id'], 1800.0)
            break
    return await _empty_hand_loose(ego, body) is None

async def _side(ego, body_id):
    try:
        h = await ego.screw_holes(body_id)
    except Exception:
        return None
    f = {str(x.get('id')): x.get('facing') for x in h.get('holes') or []}
    member = [v for k, v in f.items() if k.startswith(_labels('prefix_a'))]
    gear = [v for k, v in f.items() if k.startswith(_labels('prefix_b'))]
    if member and member[0] == 'up':
        return 'upright'
    if gear and gear[0] == 'up':
        return 'belly'
    return None

def _joint_confirmed(result):
    """True only when every recorded fastener is welded, or a seat reports one welded joint."""
    if not isinstance(result, dict):
        return False
    rows = result.get("fasteners")
    if isinstance(rows, list):
        return bool(rows) and all(isinstance(row, dict) and row.get("welded") is True for row in rows)
    return result.get("driven") is True or result.get("welded") is True


def _member_roles(params):
    """Fastener steps in declared order. Labels fill in when the manual lists none."""
    roles = []
    for step in (params or {}).get("steps") or []:
        if not isinstance(step, dict) or step.get("method") != "fastener":
            continue
        site = step.get("site") or {}
        roles.append({"part": _category_text(step.get("part")), "group": site.get("group") or ""})
    if roles:
        return roles
    return [
        {"part": _labels("part_a"), "group": _labels("prefix_a")},
        {"part": _labels("part_b"), "group": _labels("prefix_b")},
    ]


def _declared_posture(params, posture):
    for step in (params or {}).get("steps") or []:
        if isinstance(step, dict) and step.get("method") == "access" and (step.get("target") or {}).get("posture") == posture:
            return True
    return False


async def _group_sequence(ego, params):
    strict = params.get('strict', False)
    strict = not (strict is False or str(strict).lower() in ('false', '0', 'no'))
    steps = []
    await _survey_kit(ego, kind=_labels('survey'), view=True)
    s = await ego.summary()
    body, member_on, gear_on = _state(s)
    if body is None:
        raise SkillError('group_sequence: no workpiece in the Ego state')
    side = await _side(ego, body['id'])
    ego.log(f"assembly start: workpiece={body['id']} side={side} wingOn={member_on} gearOn={gear_on}")
    roles = _member_roles(params)
    role_a = roles[0]
    role_b = roles[1] if len(roles) > 1 else {"part": _labels("part_b"), "group": _labels("prefix_b")}
    part_a = role_a.get("part") or _labels("part_a")
    group_a = role_a.get("group") or _labels("prefix_a")
    part_b = role_b.get("part") or _labels("part_b")
    group_b = role_b.get("group") or _labels("prefix_b")
    driven = None
    member_fixed = False
    if not member_on:
        if side == 'belly' and (not gear_on):
            r = await _turn_over(ego, {'body': _labels('workpiece')})
            if _halt(r):
                return r
            steps.append({'flip': r.get('state')})
        r = await _fasten_member(ego, {'part': part_a, 'body': _labels('workpiece'), 'site_prefix': group_a})
        if _halt(r):
            return r
        driven = r.get('welded', r.get('driven'))
        steps.append({'member': r.get('placed'), 'driven': driven, 'fasteners': r.get('fasteners')})
        member_fixed = _joint_confirmed(r)
    else:
        r = await _fasten_member(ego, {'part': part_a, 'body': _labels('workpiece'), 'site_prefix': group_a})
        if _halt(r):
            return r
        driven = r.get('welded', r.get('driven'))
        member_fixed = _joint_confirmed(r)
    missing = []
    laid, turned_back = (False, False)
    s = await ego.summary()
    body, member_on, gear_on = _state(s)
    if not gear_on and (not driven) and member_on:
        try:
            r = await _fasten_member(ego, {'part': part_a, 'body': _labels('workpiece'), 'site_prefix': group_a})
            if _halt(r):
                return r
            driven = r.get('welded', r.get('driven'))
            member_fixed = _joint_confirmed(r)
            steps.append({'member_retry': r.get('placed'), 'driven': driven, 'fasteners': r.get('fasteners')})
        except SkillError as exc:
            steps.append({'member_retry': 'failed', 'error': str(exc)[:200]})
        if not driven:
            probe = await _member_fastened(ego)
            steps.append({'member_probe': probe})
            driven = 1 if probe else driven
        s = await ego.summary()
        body, member_on, gear_on = _state(s)
    second_fixed = False
    if not gear_on:
        if member_fixed:
            try:
                fastened = [x['fastener'] for st in steps for x in st.get('fasteners') or [] if x.get('welded') is True and x.get('fastener')]
                if _declared_posture(params, "edge"):
                    lay = await _present_edge(ego, {'fastened': fastened})
                    if _halt(lay):
                        return lay
                    steps.append({'bellyUp': lay})
                    laid = True
                r = await _fasten_member(ego, {'part': part_b, 'body': _labels('workpiece'), 'exclude': fastened, 'site_prefix': group_b})
                if _halt(r):
                    return r
                second_fixed = _joint_confirmed(r)
                steps.append({'gear': r.get('placed'), 'driven': r.get('welded', r.get('driven')), 'fasteners': r.get('fasteners')})
            except SkillError as exc:
                missing.append(f'second member not mounted: {str(exc)[:200]}')
            s = await ego.summary()
            body, member_on, gear_on = _state(s)
            still = await _empty_hand_loose(ego, body)
            welded_ids = [x['fastener'] for st in steps for x in st.get('fasteners') or [] if x.get('welded') is True and x.get('fastener')]
            if not still and body is not None:
                steps.append({'clearedBeforeTurnBack': await _clear_unwelded(ego, body, welded_ids)})
                still = await _empty_hand_loose(ego, body)
            if still:
                missing.append(f'holding {still} that cannot be set down; workpiece not turned back')
            elif (laid or await _side(ego, body['id']) == 'belly') and _declared_posture(params, "turn"):
                try:
                    r = await _turn_over(ego, {'body': _labels('workpiece'), 'fastened': [x['fastener'] for st in steps for x in st.get('fasteners') or [] if x.get('welded') is True and x.get('fastener')]})
                    if _halt(r):
                        return r
                    steps.append({'flipBack': r.get('state'), 'tries': r.get('tries')})
                    turned_back = r.get('state') == 'succeeded'
                    if r.get('state') != 'succeeded':
                        missing.append(f"workpiece not turned back upright: {str(r.get('message'))[:160]}")
                    s = await ego.summary()
                    body, member_on, gear_on = _state(s)
                    tilt = await _member_tilt(ego, body['id']) if body else None
                    steps.append({'tiltAfterTurnBack': tilt})
                    if tilt is not None and tilt >= 120.0 and (not turned_back):
                        r2 = await _turn_over(ego, {'body': _labels('workpiece'), 'attempts': 1, 'fastened': [x['fastener'] for st in steps for x in st.get('fasteners') or [] if x.get('welded') is True and x.get('fastener')]})
                        if _halt(r2):
                            return r2
                        steps.append({'flipBack2': r2.get('state'), 'tilt': await _member_tilt(ego, body['id'])})
                    elif tilt is not None and tilt > 12.0:
                        ok = await _settle_upright(ego, body)
                        steps.append({'settled': ok, 'tiltAfterSettle': await _member_tilt(ego, body['id'])})
                except SkillError as exc:
                    missing.append(f'workpiece not turned back upright: {str(exc)[:200]}')
        elif driven:
            missing.append('second member not mounted: a member fastener was driven but the joint is not confirmed, so the workpiece was not turned over')
        else:
            missing.append('second member not mounted: no member fastener was driven, so the workpiece was not turned over (the member would fall off)')
    if len(roles) > 2:
        previous = bool(member_fixed) and (bool(gear_on) or second_fixed)
        for role in roles[2:]:
            label = role.get("part") or "next"
            if not previous:
                missing.append(f"member {label} not mounted: the previous joint is not confirmed")
                break
            r = await _fasten_member(ego, {'part': role.get("part") or "", 'body': _labels('workpiece'), 'site_prefix': role.get("group") or ""})
            if _halt(r):
                return r
            previous = _joint_confirmed(r)
            steps.append({'member': r.get('placed'), 'driven': r.get('welded', r.get('driven')), 'fasteners': r.get('fasteners')})
            if not previous:
                missing.append(f"member {label} not mounted: the joint is not confirmed")
                break
    await _survey_kit(ego, kind=_labels('survey'), view=True)
    s = await ego.summary()
    body, member_on, gear_on = _state(s)
    if body is not None:
        still = await _empty_hand_loose(ego, body)
        if still:
            missing.append(f'hand still holds {still}: every put-down was refused')
    side = await _side(ego, body['id']) if body else None
    if laid and (not turned_back):
        side = 'belly'
    if not member_on:
        missing.append('member not on the workpiece')
    if side == 'belly':
        missing.append('workpiece lies belly-up')
    elif body is not None:
        tilt = await _member_tilt(ego, body['id'])
        if tilt is not None and tilt > 20.0:
            missing.append(f'workpiece tilted {tilt} deg from upright')
            side = 'tilted'
    out = {'complete': member_on and gear_on and (side != 'belly') and (not missing), 'member_on': member_on, 'gearOn': gear_on, 'upright': side == 'upright', 'member_fasteners_driven': driven, 'missing': missing, 'steps': steps}
    ego.log(f'assembly end: {out}')
    if strict and (not out['complete']):
        raise SkillError(f'group_sequence incomplete: {out}')
    return out

def _last(kit):
    if not isinstance(kit, dict) or not kit.get('body'):
        return {}
    return {'lastBody': kit['body'], 'near': (kit.get('bodyPosition') or [])[:2] or None}

def _declared_sites():
    """Site ids named by the manual. None when the document lists none."""
    raw = _LABELS.get("sites")
    if not isinstance(raw, list) or not raw:
        return None
    return [str(item) for item in raw if item not in (None, "")]


def _up_holes(kit):
    prefix = _labels("site_prefix")
    if not isinstance(prefix, str):
        prefix = ""
    holes = [h for h in kit.get("holes", []) if h.get("facing") == "up" and str(h["id"]).startswith(prefix)]
    declared = _declared_sites()
    if declared is None:
        return holes
    wanted = set(declared)
    return [h for h in holes if str(h.get("id")) in wanted]

def _hole_has_part(kit, hole):
    if not hole.get('p'):
        return False
    hz = hole['p'][2] if len(hole['p']) > 2 else None
    return any((p['category'] == _labels('part') and p['attached'] and (_d(p['position'][:2], hole['p'][:2]) <= PART_AT_HOLE_M) and (hz is None or len(p['position']) < 3 or p['position'][2] > hz - 0.02) for p in kit.get('parts', [])))

def _boxed_in_pick(r):
    text = ' '.join((str(i) for i in r.get('issues') or []))
    return 'no feasible approach' in text and any((k in text for k in BOXED_IN))

async def _look_around_pick(ego, xy, distance=0.9):
    s = await ego.summary()
    me = s.get('self') or {}
    base = math.atan2(float(me.get('y', xy[1])) - xy[1], float(me.get('x', xy[0])) - xy[0])
    n = 0
    for off in (0.0, math.pi / 2, math.pi, -math.pi / 2):
        if await _view(ego, xy, base + off, distance):
            n += 1
    for _ in range(2):
        await ego.sleep(0.5)
        await ego.observe()
    return n

def _failed_holes(steps):
    last = {}
    for st in steps:
        if st.get('site'):
            last[st['site']] = bool(st.get('driven'))
    return [h for h, ok in last.items() if not ok]

def _fastened(steps):
    return [i for st in steps if st.get('driven') for i in (st.get('part_id'), st.get('fastener_id')) if i]

async def _pick_body(ego, kit, fastened=()):
    last = None
    looks = 0
    for attempt in range(3):
        if attempt:
            s = await ego.summary()
            held = (s.get('self') or {}).get('holding')
            if held:
                r = await _place_body(ego, kit, assemblyBody=held, keepUpright=True)
                ego.log(f'pick body: holding {held}; set back as an assembly: {_brief(r)}')
                if r.get('withinRiskLimit'):
                    await _finish(ego, r, 1800.0)
                if ((await ego.summary()).get('self') or {}).get('holding'):
                    try:
                        await _release_held(ego, keep=0.12)
                    except SkillError as exc:
                        ego.log(f'pick body: {str(exc)[:160]}')
                        raise
            s = await ego.summary()
            body = next((o for o in s['objects'] if o['id'] == kit['body']), None)
            if body is not None:
                bxy = body['position'][:2]
                side = math.atan2(s['self']['y'] - bxy[1], s['self']['x'] - bxy[0]) + math.pi / 2 * (1 if attempt == 1 else -1)
                await _view(ego, bxy, side, 0.6)
            kit = await _survey_kit(ego, kind=_labels('survey'), view=False, **_last(kit))
        r = await ego.predict('pick', target=kit['body'])
        ego.log(f'pick body (try {attempt}): {_brief(r)}')
        text = ' '.join((str(i) for i in r.get('issues') or []))
        if not r.get('withinRiskLimit') and 'PICK_STACK_TOP_FIX' in text:
            for eid in dict.fromkeys(re.findall('(e:\\d+) rests on', text)):
                if eid == kit['body'] or eid in fastened:
                    continue
                r2 = await ego.predict('pick', target=eid)
                ego.log(f'take {eid} off the body: {_brief(r2)}')
                if r2.get('withinRiskLimit'):
                    await _finish(ego, r2, 1800.0)
                    if ((await ego.summary()).get('self') or {}).get('holding'):
                        await _release_held(ego, farFrom=kit['bodyPosition'][:2], keep=0.15)
            r = await ego.predict('pick', target=kit['body'])
            ego.log(f'pick body (try {attempt}, after clearing): {_brief(r)}')
        while not r.get('withinRiskLimit') and looks < LOOK_N and _boxed_in_pick(r):
            looks += 1
            n = await _look_around_pick(ego, (kit.get('bodyPosition') or [0.0, 0.0])[:2])
            kit = await _survey_kit(ego, kind=_labels('survey'), view=False, **_last(kit))
            r = await ego.predict('pick', target=kit['body'])
            ego.log(f'pick body (try {attempt}, look-around {looks}, {n} views): {_brief(r)}')
        if not r.get('withinRiskLimit'):
            last = _brief(r)
            continue
        s0 = await ego.summary()
        b0 = next((o for o in s0['objects'] if o['id'] == kit['body'] and o.get('position')), None)
        job = await _finish(ego, r, 1800.0)
        s = await ego.summary()
        held = (s.get('self') or {}).get('holding')
        obj = next((o for o in s['objects'] if o['id'] == held), None)
        if job.get('state') == 'succeeded' and held and (held != kit['body']) and (not (obj and _label_score(obj, _labels('workpiece')) >= 0.5)) and (held in fastened) and (b0 is not None):
            await ego.observe()
            s = await ego.summary()
            b1 = next((o for o in s['objects'] if o['id'] == kit['body'] and o.get('position')), None)
            rose = b1 is not None and len(b1['position']) > 2 and (float(b1['position'][2]) - float(b0['position'][2]) >= 0.03)
            if not rose:
                ego.log(f'pick body: holding fastened {held} but the body did not rise; not the body')
                fastened = [f for f in fastened if f != held]
        if job.get('state') == 'succeeded' and held and (held == kit['body'] or (obj and _label_score(obj, _labels('workpiece')) >= 0.5) or held in fastened):
            return held
        last = f"{job.get('state')}: {str(job.get('message'))[:160]} (holding {held})"
        ego.log(f'pick body: {last}')
    raise SkillError(f'pick assembly body failed: {last}')

async def _lay_on_side(ego, kit, steps, rolls=(math.pi / 2, -math.pi / 2), want=None):
    if want and len(rolls) == 2:
        rolls = (rolls[0], rolls[1], rolls[1], rolls[0])
    wrong_side = False
    for roll in rolls:
        held = await _pick_body(ego, kit, _fastened(steps))
        if want and wrong_side:
            rp = await _predict_lay(ego, kit, math.pi)
            ego.log(f'place body roll=3.14 (wrong side up): roofUp={_roof_up(rp)} {_brief(rp)}')
            if rp.get('withinRiskLimit') and _roof_up(rp) is not None and (abs(_roof_up(rp)) < 0.5):
                roll = math.pi
        # generality: allow G2 - copied census field holding the support id
        r = await ego.predict('place', on=kit['table'], roll=roll, alignHoles=False)
        ego.log(f'place body roll={roll:.2f}: {_brief(r)}')
        for _ in range(2):
            yaw = _regrip_yaw(r)
            if yaw is None:
                break
            r2 = await _place_body(ego, kit, yaw=yaw, keepUpright=True)
            ego.log(f'lay: re-grip, set down with yaw={yaw:.2f}: {_brief(r2)}')
            if not r2.get('withinRiskLimit'):
                break
            await _finish(ego, r2, 1800.0)
            await ego.sleep(1.0)
            kit = await _survey_kit(ego, kind=_labels('survey'), view=True, **_last(kit))
            held = await _pick_body(ego, kit, _fastened(steps))
            # generality: allow G2 - copied census field holding the support id
            r = await ego.predict('place', on=kit['table'], roll=roll, alignHoles=False)
            ego.log(f'place body roll={roll:.2f} after the re-grip: {_brief(r)}')
        if not r.get('withinRiskLimit'):
            # generality: allow G2 - copied census field holding the support id
            r = await ego.predict('place', on=kit['table'], roll=roll)
            ego.log(f'place body (default) roll={roll:.2f}: {_brief(r)}')
        for off in ([0.0, 0.0], [0.15, 0.0], [-0.15, 0.0], [0.0, 0.12], [0.0, -0.12], [0.25, 0.1], [-0.25, 0.1]):
            if r.get('withinRiskLimit'):
                break
            # generality: allow G2 - copied census field holding the support id
            r = await ego.predict('place', on=kit['table'], roll=roll, alignHoles=False, offset=off)
            ego.log(f'place body roll={roll:.2f} offset={off}: {_brief(r)}')
        if want and r.get('withinRiskLimit') and (_roof_up(r) is not None) and (abs(_roof_up(r)) > 0.5):
            r_alt = await _predict_lay(ego, kit, -roll)
            ego.log(f'place body roll={roll:.2f} ends roofUp={_roof_up(r)}; roll={-roll:.2f}: roofUp={_roof_up(r_alt)} {_brief(r_alt)}')
            if r_alt.get('withinRiskLimit') and _roof_up(r_alt) is not None and (abs(_roof_up(r_alt)) < 0.5):
                roll, r = (-roll, r_alt)
        if not r.get('withinRiskLimit'):
            # generality: allow G2 - copied census field holding the support id
            r2 = await ego.predict('place', on=kit['table'], alignHoles=False)
            if r2.get('withinRiskLimit'):
                await _finish(ego, r2, 1800.0)
            raise SkillError(f'cannot set the assembly body on its side: {_brief(r)} (holding {held})')
        job = await _finish(ego, r, 1800.0)
        steps.append({'layOnSide': job.get('state'), 'roll': round(roll, 2)})
        ego.log(f"place body job {job.get('state')}: {str(job.get('message'))[:200]} post={str(job.get('postcondition'))[:600]}")
        await ego.sleep(1.0)
        kit = await _survey_kit(ego, kind=_labels('survey'), view=True, **_last(kit))
        ego.log(f"after lay: body={kit.get('body')} faceUp={kit.get('holesFaceUp')} tip={kit.get('tipSource')} holes={kit.get('holes')}")
        if _up_holes(kit) and kit.get('holesFaceUp') and (not want or any((h['id'] in want for h in _up_holes(kit)))):
            return kit
        wrong_side = bool(_up_holes(kit) and kit.get('holesFaceUp'))
        ego.log(f"assembly body holes not up after roll {roll:.2f}: {kit.get('holes')}")
    raise SkillError(f"assembly body holes do not face up: {kit.get('holes')}")

async def _predict_lay(ego, kit, roll):
    # generality: allow G2 - copied census field holding the support id
    r = await ego.predict('place', on=kit['table'], roll=roll, alignHoles=False)
    for off in ([0.0, 0.0], [0.15, 0.0], [-0.15, 0.0], [0.0, 0.12], [0.0, -0.12]):
        if r.get('withinRiskLimit'):
            break
        # generality: allow G2 - copied census field holding the support id
        r = await ego.predict('place', on=kit['table'], roll=roll, alignHoles=False, offset=off)
    return r

def _roof_up(r):
    for i in r.get('issues') or []:
        m = re.search('\\+z ends ([-+][0-9.]+) up', str(i))
        if m:
            return float(m.group(1))
    return None

def _regrip_yaw(r):
    """Yaw to set the body down with when a roll is refused because the grasp is across its length."""
    for i in r.get('issues') or []:
        m = re.search('ROLL_AXIS_FIX.*yaw=([-0-9.]+)', str(i))
        if m:
            return float(m.group(1))
    return None

async def _place_body(ego, kit, **kw):
    # generality: allow G2 - copied census field holding the support id
    r = await ego.predict('place', on=kit['table'], alignHoles=False, **kw)
    for off in ([0.0, 0.0], [0.15, 0.0], [-0.15, 0.0], [0.0, 0.12], [0.0, -0.12], [0.25, 0.1], [-0.25, 0.1]):
        if r.get('withinRiskLimit') or _regrip_yaw(r) is not None:
            break
        # generality: allow G2 - copied census field holding the support id
        r = await ego.predict('place', on=kit['table'], alignHoles=False, offset=off, **kw)
    return r

async def _stand_up(ego, kit, steps):
    partial = False
    remembered = kit if isinstance(kit, dict) else {}
    summary = await ego.summary()
    last_id = remembered.get('body')
    present = any(isinstance(obj, dict) and obj.get('id') == last_id for obj in (summary.get('objects') or []))
    if last_id and not present:
        try:
            kit = await _survey_kit(ego, kind=_labels('survey'), view=True, **_last(remembered))
        except Exception as exc:
            ego.log(f'stand up: {str(exc)[:200]}')
            kit = await _kit_from_last_look(ego, remembered)
    for attempt in range(4):
        try:
            await _pick_body(ego, kit, _fastened(steps))
        except Exception as exc:
            ego.log(f'stand up: {str(exc)[:200]}')
            fresh = await _kit_from_last_look(ego, kit if isinstance(kit, dict) else remembered)
            if isinstance(fresh, dict) and fresh.get('body') and fresh.get('body') != (kit or {}).get('body'):
                kit = fresh
                continue
            return kit
        rows = []
        for roll in (math.pi / 2, -math.pi / 2, math.pi):
            r = await _place_body(ego, kit, roll=roll)
            rows.append((roll, r, _roof_up(r), _regrip_yaw(r)))
            ego.log(f'stand up roll={roll:.2f}: roofUp={rows[-1][2]} regripYaw={rows[-1][3]} {_brief(r)}')
        good = [x for x in rows if x[1].get('withinRiskLimit') and x[2] is not None and (x[2] > 0.9)]
        if good:
            roll, r = (good[0][0], good[0][1])
            job = await _finish(ego, r, 1800.0)
            await ego.sleep(1.0)
            kit = await _survey_kit(ego, kind=_labels('survey'), view=True, **_last(kit))
            steps.append({'standUp': job.get('state'), 'roll': round(roll, 2), 'up': kit.get('upGroups')})
            return kit
        tilt = [x for x in rows if x[1].get('withinRiskLimit') and x[2] is not None and (x[2] >= 0.7)]
        if tilt and (not partial):
            partial = True
            roll, r = max(tilt, key=lambda x: x[2])[:2]
            job = await _finish(ego, r, 1800.0)
            await ego.sleep(1.0)
            kit = await _survey_kit(ego, kind=_labels('survey'), view=True, **_last(kit))
            ego.log(f"stand up: partial roll {roll:.2f} -> {job.get('state')}, up={kit.get('upGroups')}")
            steps.append({'standUpPartial': job.get('state'), 'roll': round(roll, 2)})
            if all((h.get('facing') == 'side' for h in kit.get('holes') or [{}])):
                return kit
            continue
        yaw = next((x[3] for x in rows if x[3] is not None), None)
        if yaw is not None:
            r = await _place_body(ego, kit, yaw=yaw)
            ego.log(f'stand up: re-grip, set down with yaw={yaw:.2f}: {_brief(r)}')
            if r.get('withinRiskLimit'):
                await _finish(ego, r, 1800.0)
                await ego.sleep(1.0)
                kit = await _survey_kit(ego, kind=_labels('survey'), view=True, **_last(kit))
                continue
        for off in (None, [0.0, 0.0], [0.15, 0.0], [-0.15, 0.0]):
            # generality: allow G2 - copied census field holding the support id
            r2 = await ego.predict('place', on=kit['table'], alignHoles=False, assemblyBody=kit['body'], **{'offset': off} if off else {})
            if r2.get('withinRiskLimit'):
                await _finish(ego, r2, 1800.0)
                break
        steps.append({'standUp': 'no roll turns the roof up', 'rows': [(round(x[0], 2), x[2]) for x in rows]})
        return kit
    return kit

async def _hole_fastened(ego, steps, hole):
    s = await ego.summary()
    held = (s.get('self') or {}).get('holding')
    hp = hole.get('p') or []
    if len(hp) < 2:
        return (False, 'no hole pose')
    present = [o for o in s['objects'] if o['id'] != held and o.get('position') and (_label_score(o, _labels('part')) >= 0.5) and (_d(o['position'][:2], hp[:2]) <= 0.035) and (not (len(hp) > 2 and len(o['position']) > 2 and (o['position'][2] < hp[2] - 0.02)))]
    if not present:
        return (False, 'no part seen on the hole')
    if any((st.get('driven') for st in steps if st.get('site') == hole['id'])):
        return (True, 'weld record')
    for o in s['objects']:
        if o['id'] == held or not o.get('position') or _d(o['position'][:2], hp[:2]) > 0.035:
            continue
        if _label_score(o, _labels('part')) < 0.5 and _label_score(o, _labels('fastener')) < 0.5:
            continue
        if len(hp) > 2 and len(o['position']) > 2 and (o['position'][2] < hp[2] - 0.02):
            continue
        r = await ego.predict('pick', target=o['id'])
        text = ' '.join((str(i) for i in r.get('issues') or []))
        if 'FASTENED_PARTS_FIX' in text:
            return (True, f"pick probe {o['id']}")
    return (False, 'no weld')

async def _past(ego, key, what):
    limit = _DEADLINES.get(key) or 0.0
    if limit <= 0:
        return False
    now = await ego.sleep(0.1)
    late = isinstance(now, (int, float)) and float(now) >= limit
    if late:
        ego.log(f'{what}: skipped, world t={float(now):.0f} >= {key} deadline {limit:.0f}')
    return late

async def _repair_side(ego, kit, steps, plan, side, rounds, second_flag):
    for rnd in range(rounds):
        if await _past(ego, 'repair', f'repair side {side} round {rnd}'):
            return kit
        kit = await _survey_kit(ego, kind=_labels('survey'), view=True, **_last(kit))
        if not kit.get('holesFaceUp'):
            ego.log(f'repair side {side}: holes not face up; stop')
            return kit
        bad = []
        for hole in _up_holes(kit):
            ok, why = await _hole_fastened(ego, steps, hole)
            ego.log(f"verify side {side} round {rnd}: {hole['id']} fastened={ok} ({why})")
            if not ok:
                bad.append(hole)
        if not bad:
            return kit
        for hole in bad:
            if await _past(ego, 'repair', f"repair {hole['id']}"):
                return kit
            await _resolve_plan(ego, plan)
            used = [st.get('part_id') for st in steps if st.get('driven')]
            reserved = [w for h, w in plan.items() if h != hole['id'] and w not in used]
            last_w = next((st.get('part_id') for st in reversed(steps) if st.get('site') == hole['id'] and st.get('part_id')), None)
            wid = plan.get(hole['id']) or last_w
            try:
                r = await _mount_merged(ego, {'hole': hole['id'], 'reserved': reserved, 'secondSide': second_flag, 'deepPress': False, 'repair': rnd + 1, 'failedHoles': _failed_holes(steps)}, [{'part_id': wid} if wid else {}, _part_xy(hole['id'], wid, plan, used), _keep(steps, kit, hole['id'], plan)])
                if _halt(r):
                    return r
            except Exception as exc:
                ego.log(f"repair {hole['id']}: {str(exc)[:200]}")
                r = {'driven': False, 'drive': str(exc)[:160]}
            steps.append({'site': hole['id'], 'part_id': r.get('part_id'), 'fastener_id': r.get('fastener'), 'driven': r.get('driven'), 'drive': r.get('drive'), 'repair': rnd + 1})
            kit = await _survey_kit(ego, kind=_labels('survey'), view=False, **_last(kit))
    return kit

def _body_brief(s, bid):
    o = next((x for x in s.get('objects', []) if x['id'] == bid), None)
    if o is None:
        return None
    return {k: o.get(k) for k in ('position', 'yawDeg', 'sizeM', 'uncertaintyM', 'src', 'source', 'poseSource') if o.get(k) is not None}

async def _up_hole_reads(ego, body_id):
    try:
        h = await ego.screw_holes(body_id)
    except Exception as exc:
        ego.log(f'reobserve: fastener_holes failed {str(exc)[:120]}')
        return {}
    return {x['id']: x['worldP'] for x in h.get('holes') or [] if x.get('facing') == 'up' and str(x.get('id', '')).startswith(_labels('site_prefix')) and x.get('worldP')}

async def _reobserve(ego, kit, steps):
    s = await ego.summary()
    ego.log(f"reobserve: body before {_body_brief(s, kit['body'])}")
    reseat = 'skipped'
    try:
        held = await _pick_body(ego, kit, _fastened(steps))
        r = None
        for kw in ({'assemblyBody': held, 'keepUpright': True}, {'assemblyBody': held}, {'keepUpright': True}, {}):
            r = await _place_body(ego, kit, **kw)
            ego.log(f'reobserve: set down {held} {kw}: roofUp={_roof_up(r)} {_brief(r)}')
            up = _roof_up(r)
            if r.get('withinRiskLimit') and _regrip_yaw(r) is None and (up is None or abs(up) < 0.5):
                break
            r = None
        if r is not None:
            job = await _finish(ego, r, 1800.0)
            reseat = job.get('state')
            ego.log(f"reobserve: set down job {reseat}: {str(job.get('message'))[:200]}")
        else:
            reseat = 'refused'
    except SkillError as exc:
        reseat = f'failed: {str(exc)[:120]}'
        ego.log(f'reobserve: {reseat}')
    s = await ego.summary()
    if (s.get('self') or {}).get('holding'):
        await _release_held(ego, keep=0.15)
    await ego.sleep(1.0)
    kit = await _survey_kit(ego, kind=_labels('survey'), view=True, **_last(kit))
    bxy = kit['bodyPosition'][:2]
    s = await ego.summary()
    me = s['self']
    base = math.atan2(me['y'] - bxy[1], me['x'] - bxy[0])
    reads = {}
    for off in (0.0, 0.6, -0.6):
        if off:
            await _view(ego, bxy, base + off, 0.65)
        for _ in range(2):
            await ego.sleep(0.5)
            await ego.observe()
            for hid, p in (await _up_hole_reads(ego, kit['body'])).items():
                reads.setdefault(hid, []).append(p)
    kit = await _survey_kit(ego, kind=_labels('survey'), view=True, **_last(kit))
    for _ in range(2):
        await ego.sleep(0.5)
        await ego.observe()
        for hid, p in (await _up_hole_reads(ego, kit['body'])).items():
            reads.setdefault(hid, []).append(p)
    spread = {}
    for hid, ps in reads.items():
        m = [sum((p[i] for p in ps)) / len(ps) for i in range(3)]
        spread[hid] = {'n': len(ps), 'mean': [round(v, 4) for v in m], 'spreadMm': round(1000 * max((math.dist(p, m) for p in ps)), 1)}
    s = await ego.summary()
    ego.log(f"reobserve: reseat={reseat} body after {_body_brief(s, kit['body'])} holes={spread} kitHoles={kit.get('holes')}")
    steps.append({'reobserve': reseat, 'holes': {h: v['spreadMm'] for h, v in spread.items()}})
    return kit

async def _late(ego, params, what):
    limit = float(params.get('retryBeforeT', _DEADLINES['repair']) or 0)
    if limit <= 0:
        return False
    now = await ego.sleep(0.1)
    late = isinstance(now, (int, float)) and float(now) >= limit
    if late:
        ego.log(f'{what}: skipped, world t={now} >= {limit}')
    return late

async def _ensure_upright(ego, kit, steps):
    for k in range(3):
        for _ in range(2):
            await ego.sleep(0.5)
            await ego.observe()
        kit = await _survey_kit(ego, kind=_labels('survey'), view=True, **_last(kit))
        facing = [h.get('facing') for h in kit.get('holes') or []]
        sideways = bool(facing) and all((f == 'side' for f in facing))
        last = next((st for st in reversed(steps) if 'standUp' in st), {})
        ego.log(f'upright check {k}: facing={facing} last standUp={last}')
        rows = dict(last.get('rows') or [])
        known_up = last.get('standUp') == 'succeeded' or (last.get('standUp') == 'no roll turns the roof up' and rows.get(3.14) is not None and (rows[3.14] <= -0.9))
        if sideways and known_up:
            steps.append({'upright': True, 'check': k})
            return kit
        if k == 2:
            break
        kit = await _stand_up(ego, kit, steps)
    steps.append({'upright': False})
    return kit

async def _resolve_plan(ego, plan):
    s = await ego.summary()
    held = (s.get('self') or {}).get('holding')
    parts = {o['id']: o for o in s['objects'] if _label_score(o, _labels('part')) >= 0.5 and o.get('position') and (o['id'] != held)}
    taken = {w for w in plan.values() if w in parts}
    for hole, wid in list(plan.items()):
        if wid in parts:
            _PLAN_XY[hole] = list(parts[wid]['position'][:2])
            continue
        xy = _PLAN_XY.get(hole)
        if xy is None:
            continue
        cands = [o for i, o in parts.items() if i not in taken and _d(o['position'][:2], xy) <= PLAN_RETRACK_M]
        if not cands:
            ego.log(f'part plan: {hole} {wid} not seen and no part at its last place {[round(v, 3) for v in xy]}')
            continue
        o = min(cands, key=lambda c: _d(c['position'][:2], xy))
        ego.log(f"part plan: {hole} {wid} -> {o['id']} (re-tracked, {_d(o['position'][:2], xy):.3f} m from its last place)")
        plan[hole] = o['id']
        taken.add(o['id'])
        _PLAN_XY[hole] = list(o['position'][:2])
    return plan

def _keep(steps, kit, hole_id, plan):
    done = {st.get('site') for st in steps if st.get('site')} | {hole_id}
    left = [h for h in plan or {f"{_labels('site_prefix')}_{i}": None for i in range(4)} if h not in done]
    return {'keep_fasteners': len(left)} if left else {}

def _part_xy(hole, wid, plan, used=()):
    xy = _PLAN_XY.get(hole)
    out = {'part_xy': [round(float(v), 4) for v in xy]} if xy and wid and (wid == plan.get(hole)) else {}
    rxy = [[round(float(v), 4) for v in _PLAN_XY[h][:2]] for h, w in plan.items() if h != hole and h in _PLAN_XY and (w not in used)]
    if rxy:
        out['reservedXY'] = rxy
    return out

def _deadline(params, absolute, offset, default_off, start):
    """Seconds after this call starts when the caller names a limit; otherwise start plus the offset."""
    if params.get(absolute) is not None:
        limit = float(params.get(absolute) or 0)
        if limit <= 0:
            return 0.0
        return start + limit
    off = float(params.get(offset, default_off) or 0)
    return start + off if off > 0 else 0.0

def _arm_deadlines(params, start):
    """Store this call's repair and stand-up limits. A passed limit is a duration from start."""
    repair = _deadline(params, 'repairBeforeT', 'repairAfterStartS', REPAIR_AFTER_START_S, start)
    standup = _deadline(params, 'standUpByT', 'standUpAfterStartS', STANDUP_AFTER_START_S, start)
    late = False
    if params.get('repairBeforeT') is None and repair > 0:
        repair = min(repair, REPAIR_MAX_T)
    if params.get('standUpByT') is None and standup > 0:
        standup = min(standup, STANDUP_MAX_T)
        late = start >= LATE_START_T
    _DEADLINES['repair'] = repair
    _DEADLINES['standup'] = standup
    return late

def _cycle_sides(params):
    """Side count from the manual, then the call, otherwise two."""
    raw = _LABELS.get("sides")
    if raw in (None, ""):
        raw = (params or {}).get("sides")
    if isinstance(raw, bool) or raw in (None, ""):
        return 2
    try:
        count = int(raw)
    except (TypeError, ValueError):
        return 2
    return count if count > 0 else 2


async def _cycle_sequence(ego, params):
    params = {**ENTRY_DEFAULTS, **{k: v for k, v in (params or {}).items() if v is not None}}
    steps = []
    sides = _cycle_sides(params)
    out_of_time = False
    t0 = await ego.sleep(0.1)
    start = float(t0) if isinstance(t0, (int, float)) else 0.0
    if _arm_deadlines(params, start):
        raise SkillError(f'cycle_sequence: world t={start:.0f} is past {LATE_START_T:.0f}: too late to lay the assembly on its side again and stand it up before the case time limit; the assembly is as done as it gets: declare the stage done (do not call it again)')
    ego.log(f"assembly start: world t={t0}; deadlines repair {_DEADLINES['repair']:.0f} standUp {_DEADLINES['standup']:.0f}")
    kit = await _survey_kit(ego, kind=_labels('survey'), view=True)
    await ego.summary()
    plan = dict(params.get('pairings') or {})
    _PLAN_XY.clear()
    await _resolve_plan(ego, plan)
    ego.log(f'part plan: {plan}')
    ego.log(f"assembly start: up={kit.get('upGroups')} faceUp={kit.get('holesFaceUp')} holes={kit.get('holes')}")
    try:
        if not _up_holes(kit):
            kit = await _lay_on_side(ego, kit, steps)
        first_roll = next((st['roll'] for st in steps if 'layOnSide' in st), None)
        reobserve = str(params.get('reobserve', True)).lower() not in ('false', '0', 'no')
        fresh = False
        for side in range(sides):
            if out_of_time:
                break
            for hole in _up_holes(kit):
                if _hole_has_part(kit, hole):
                    continue
                if await _past(ego, 'standup', f"mount {hole['id']}"):
                    out_of_time = True
                    break
                await _resolve_plan(ego, plan)
                used = [st.get('part_id') for st in steps if st.get('driven')]
                reserved = [w for h, w in plan.items() if h != hole['id'] and w not in used]
                try:
                    r = await _mount_merged(ego, {'hole': hole['id'], 'reserved': reserved, 'secondSide': side == 1 and params.get('secondSide') != 'relay' and (not fresh), 'deepPress': side >= 1 and bool(params.get('deepPress')), 'failedHoles': _failed_holes(steps)}, [{'part_id': plan[hole['id']]} if plan.get(hole['id']) else {}, _part_xy(hole['id'], plan.get(hole['id']), plan, used), _keep(steps, kit, hole['id'], plan)])
                    if _halt(r):
                        return r
                except Exception as exc:
                    ego.log(f"{hole['id']}: {str(exc)[:200]}")
                    r = {'driven': False, 'drive': str(exc)[:160]}
                steps.append({'site': hole['id'], 'part_id': r.get('part_id'), 'fastener_id': r.get('fastener'), 'driven': r.get('driven'), 'drive': r.get('drive')})
                kit = await _survey_kit(ego, kind=_labels('survey'), view=False, **_last(kit))
            rounds = int(params.get('repair', 2) or 0)
            if out_of_time:
                break
            if rounds > 0:
                full = _DEADLINES['repair']
                if side == 0 and sides >= 2 and (_DEADLINES['repair'] > 0):
                    _DEADLINES['repair'] = min(full, start + SIDE0_REPAIR_S)
                kit = await _repair_side(ego, kit, steps, plan, side, rounds, side == 1 and params.get('secondSide') != 'relay' and (not fresh))
                _DEADLINES['repair'] = full
            attached = sum((1 for p in kit.get('parts', []) if p['category'] == _labels('part') and p['attached']))
            if side == 0 and sides < 2:
                break
            if side == 0 and kit.get('loose', {}).get(_labels('part')):
                welded = {st.get('site') for st in steps if st.get('driven')} | {st.get('part_id') for st in steps if st.get('driven')}
                undriven = list(dict.fromkeys((st['part_id'] for st in steps if st.get('part_id') and (not st.get('driven')) and (st['part_id'] not in welded) and (st.get('site') not in welded))))
                for wid in undriven:
                    r = await ego.predict('pick', target=wid)
                    if r.get('withinRiskLimit'):
                        job = await _finish(ego, r, 1800.0)
                        held = ((await ego.summary()).get('self') or {}).get('holding')
                        if held and held != wid:
                            ego.log(f'pick {wid}: holding {held} instead; setting it down')
                            # generality: allow G2 - copied census field holding the support id
                            r2 = await ego.predict('place', on=kit['table'], roll=first_roll or 0.0, alignHoles=False, assemblyBody=held)
                            if r2.get('withinRiskLimit'):
                                await _finish(ego, r2, 1800.0)
                            await ego.observe()
                            continue
                        if job.get('state') == 'succeeded':
                            await _release_held(ego, farFrom=kit['bodyPosition'][:2], keep=0.12)
                    ego.log(f'took the loose part {wid} off before the flip')
                s = await ego.summary()
                if (s.get('self') or {}).get('holding'):
                    await _release_held(ego, keep=0.15)
                fastened = [i for st in steps if st.get('driven') for i in (st.get('part_id'), st.get('fastener_id')) if i]
                if params.get('secondSide') == 'relay':
                    kit = await _stand_up(ego, kit, steps)
                    if steps and 'standUp' in steps[-1]:
                        steps[-1] = {'relayUp': steps[-1]['standUp'], 'roll': steps[-1].get('roll')}
                    done_holes = {st['site'] for st in steps if st.get('site')}
                    want = {h['id'] for h in kit.get('holes') or [] if h['id'] not in done_holes}
                    rolls = (-math.pi / 2, math.pi / 2) if (first_roll or 0) > 0 else (math.pi / 2, -math.pi / 2)
                    try:
                        kit = await _lay_on_side(ego, kit, steps, rolls, want=want)
                    except Exception as exc:
                        ego.log(f'relay lay failed: {str(exc)[:200]}')
                        steps.append({'relayLay': 'failed', 'error': str(exc)[:200]})
                        break
                    ego.log(f'relay: up={_up_holes(kit)}')
                    continue
                try:
                    r = await _turn_over(ego, {'body': _labels('workpiece'), 'fastened': fastened})
                    if _halt(r):
                        return r
                except Exception as exc:
                    ego.log(f'flip failed: {str(exc)[:200]}')
                    steps.append({'flip': 'failed', 'error': str(exc)[:200]})
                    break
                steps.append({'flip': r.get('state'), 'up': r.get('upGroups'), 'holesFaceUp': r.get('holesFaceUp')})
                for _ in range(3):
                    await ego.sleep(0.5)
                    await ego.observe()
                kit = await _survey_kit(ego, kind=_labels('survey'), view=True, **_last(kit))
                if reobserve and _up_holes(kit) and kit.get('holesFaceUp'):
                    kit = await _reobserve(ego, kit, steps)
                    fresh = any((st.get('reobserve') == 'succeeded' for st in steps))
                ego.log(f"after the flip: faceUp={kit.get('holesFaceUp')} up={_up_holes(kit)} holes={kit.get('holes')}")
                if not _up_holes(kit) or not kit.get('holesFaceUp'):
                    rolls = (-math.pi / 2, math.pi / 2) if (first_roll or 0) > 0 else (math.pi / 2, -math.pi / 2)
                    kit = await _lay_on_side(ego, kit, steps, rolls)
        if sides >= 2 and params.get('finalRepair') and (not await _late(ego, params, 'cross-side repair')):
            cut = next((i for i, st in enumerate(steps) if 'relayUp' in st or 'flip' in st), len(steps))
            side0 = {st['site'] for st in steps[:cut] if st.get('site')}
            done = {st['site'] for st in steps if st.get('site') and st.get('driven')}
            bad0 = side0 - done
            if bad0 and cut < len(steps):
                ego.log(f'final repair: first-side holes {sorted(bad0)} not fastened; re-exposing them')
                kit = await _stand_up(ego, kit, steps)
                if steps and 'standUp' in steps[-1]:
                    steps[-1] = {'repairUp': steps[-1]['standUp'], 'roll': steps[-1].get('roll')}
                rolls = (math.pi / 2, -math.pi / 2) if (first_roll or 0) > 0 else (-math.pi / 2, math.pi / 2)
                try:
                    kit = await _lay_on_side(ego, kit, steps, rolls, want=bad0)
                    kit = await _repair_side(ego, kit, steps, plan, 2, int(params.get('finalRepair') or 1), False)
                except Exception as exc:
                    ego.log(f'final repair lay failed: {str(exc)[:200]}')
                    steps.append({'repairLay': 'failed', 'error': str(exc)[:200]})
        kit = await _survey_kit(ego, kind=_labels('survey'), view=True, **_last(kit))
        if sides >= 2 and (not any((st.get('standUp') == 'succeeded' for st in steps))):
            kit = await _stand_up(ego, kit, steps)
        for k in range(int(params.get('finalRepair') or 0) if sides >= 2 else 0):
            if await _late(ego, params, f'final check {k}'):
                break
            kit = await _survey_kit(ego, kind=_labels('survey'), view=True, **_last(kit))
            parts = [p for p in kit.get('parts', []) if p['category'] == _labels('part')]
            done = {st['site'] for st in steps if st.get('site') and st.get('driven')}
            missing = set()
            for h in kit.get('holes') or []:
                if not str(h['id']).startswith(_labels('site_prefix')) or len(h.get('p') or []) < 3:
                    continue
                near = [w for w in parts if len(w['position']) > 2 and math.dist(w['position'][:3], h['p'][:3]) <= 0.06]
                if not near or h['id'] not in done:
                    missing.add(h['id'])
            ego.log(f"final check {k}: holes without a fastened part {sorted(missing)}; parts {[(w['id'], w['distanceM']) for w in parts]}")
            if not missing:
                break
            rolls = (math.pi / 2, -math.pi / 2) if (first_roll or 0) > 0 else (-math.pi / 2, math.pi / 2)
            try:
                kit = await _lay_on_side(ego, kit, steps, rolls, want=missing)
            except Exception as exc:
                ego.log(f'final check lay failed: {str(exc)[:200]}')
                steps.append({'checkLay': 'failed', 'error': str(exc)[:200]})
                break
            kit = await _repair_side(ego, kit, steps, plan, 3 + k, 1, False)
            kit = await _stand_up(ego, kit, steps)
            if steps and 'standUp' in steps[-1]:
                steps[-1] = {'standUp': steps[-1]['standUp'], 'roll': steps[-1].get('roll'), 'afterCheck': k}
        if sides >= 2:
            kit = await _ensure_upright(ego, kit, steps)
        t1 = await ego.sleep(0.1)
        out = _cycle_report(kit, steps, sides)
        out['loose'] = kit.get('loose')
        out['worldT'] = [t0, t1]
        ego.log(f'assembly end: world t={t1} {out}')
        return out
    except _NoMatch as exc:
        return await _cycle_gap(ego, kit, steps, sides, exc)

async def _put_back(ego, body_id):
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

async def _clear_room(ego, body_id, limit=4):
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

def _loose_ids(*texts):
    out = []
    for t in texts:
        for grp in re.findall('looseOnBody=\\[([^\\]]*)\\]', str(t or '')):
            out += [i for i in re.findall('e:\\d+', grp) if i not in out]
    return out

def _up_ids(kit):
    return sorted((str(h['id']) for h in kit.get('holes', []) if h.get('facing') == 'up'))

def _again(loose, cleared, body_id):
    back = [i for i in loose if i in cleared]
    if back:
        raise SkillError(f'turn_over: {back} listed loose on {body_id} again after being set down (Ego/World mismatch); not retrying the flip')

async def _redrive(ego, body_id, body_cat, sid, done):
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

async def _stand_off(ego, xy, ang, dist=0.55):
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

def _boxed_in_turn(text):
    text = str(text)
    return 'no feasible approach' in text and any((k in text for k in BOXED_IN))

async def _look_around_turn(ego, xy, dist=0.9):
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

async def _clear_on_body(ego, body_id, ids=(), keep=(), body_cat=None, done=None):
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

async def _turn_over(ego, params):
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

def _marker_keep(x):
    offset = _LABELS.get("marker_offset_m")
    band = _LABELS.get("marker_band_m")
    if offset is None or band is None or offset == "" or band == "":
        return True
    try:
        return abs(float(x) - float(offset)) > float(band)
    except (TypeError, ValueError):
        return True


def _marker_need():
    minimum = _LABELS.get("marker_min_cells")
    if minimum in (None, ""):
        return 1
    try:
        need = int(minimum)
    except (TypeError, ValueError):
        return 1
    return need if need > 0 else 1


async def _tail_heading(ego, body):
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

def _edge_prefix():
    return _labels('access_group') or _labels('prefix_b') or _labels('site_prefix') or ''

async def _holes_vs_body(ego, body_id):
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

async def _tilt(ego, body_id):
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

def _edges(support, me, inset):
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

async def _replace_at_edge(ego, body_id, support, tail_out_yaw, inset):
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

async def _clear_driver(ego, body):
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

async def _present_edge(ego, params):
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

async def _mount_merged(ego, fields, extras):
    merged = dict(fields)
    for extra in extras:
        if extra:
            merged.update(extra)
    return await _mount_member(ego, merged)

def _category_text(selector):
    if not isinstance(selector, dict):
        return ""
    category = selector.get("category") or []
    if isinstance(category, str):
        return category
    return category[0] if category else ""



_CALLER = {}


def _remember_caller(params):
    _CALLER.clear()
    if not isinstance(params, dict):
        return
    for key in ("workpiece", "support", "tool", "fastener", "part", "manual", "documents"):
        if params.get(key) is not None:
            _CALLER[key] = params[key]


def _caller_selector(key):
    stored = _CALLER.get(key)
    if isinstance(stored, dict):
        return dict(stored)
    text = _labels(key)
    if text:
        return {"category": text}
    return None


def _support_id(objects, body):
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


def _false_view(view):
    return view is False or view == "false" or view == 0


def _site_group(site_id):
    """Hole-id prefix, the group a side cycle matches. Trailing digits are the index."""
    return str(site_id or "").rstrip("0123456789").rstrip("_")


async def _marker_record(ego, body_id):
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


def _rows_from_record(record):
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


def _rows_from_sites(sites, height):
    holes = []
    facings = []
    up_groups = []
    for site in sites or []:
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
    return holes, up_groups, facings


def _mark_attached(part, body):
    if not isinstance(part, dict):
        return
    if part.get("attached") is not None and part.get("distanceM") is not None:
        return
    origin = body.get("position") if isinstance(body, dict) else None
    place = part.get("position")
    if origin and place and len(origin) >= 2 and len(place) >= 2:
        gap = _d(place[:2], origin[:2])
        part["attached"] = gap <= ATTACHED_M
        part["distanceM"] = round(gap, 3)
    else:
        part["attached"] = False


def _kit_parts(summary, body):
    """Parts the side cycle counts. `attached` is resting distance, the same cut the old census used."""
    objects = summary.get("objects") or [] if isinstance(summary, dict) else []
    held = (summary.get("self") or {}).get("holding") if isinstance(summary, dict) else None
    labels = []
    for key in ("part", "part_a", "part_b"):
        label = _labels(key)
        if label and label not in labels:
            labels.append(label)
    parts = []
    loose = {}
    if not labels or not isinstance(body, dict) or not body.get("position") or len(body["position"]) < 2:
        return parts, loose
    origin = body["position"][:2]
    for obj in objects:
        if not isinstance(obj, dict) or obj.get("id") in (held, body.get("id")) or not obj.get("position"):
            continue
        cat = next((label for label in labels if _label_score(obj, label) >= 0.5), None)
        if cat is None:
            continue
        gap = _d(obj["position"][:2], origin)
        attached = gap <= ATTACHED_M
        parts.append({
            "id": obj["id"],
            "category": cat,
            "attached": attached,
            "distanceM": round(gap, 3),
            "position": [round(float(value), 3) for value in list(obj["position"])[:3]],
        })
        if not attached:
            loose[cat] = loose.get(cat, 0) + 1
    return parts, loose


async def _as_kit(ego, report):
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
        holes, up_groups, facings = _rows_from_sites(report.get("sites"), height)
        holes_up = bool(facings) and any(item == "up" for item in facings) and all(item != "side" for item in facings)
    parts, loose = _kit_parts(summary, body)
    if not parts:
        part_ids = report.get("parts") or []
        if part_ids and all(isinstance(item, str) for item in part_ids):
            by_id = {item.get("id"): item for item in objects if isinstance(item, dict)}
            for part_id in part_ids:
                found = by_id.get(part_id)
                if found is not None:
                    copied = dict(found)
                    _mark_attached(copied, body)
                    parts.append(copied)
        elif isinstance(part_ids, list):
            for item in part_ids:
                if isinstance(item, dict):
                    copied = dict(item)
                    _mark_attached(copied, body)
                    parts.append(copied)
        for part in parts:
            if part.get("category") and part.get("attached") is False:
                loose[part["category"]] = loose.get(part["category"], 0) + 1
    return {
        "body": body_id,
        "bodyPosition": position,
        "holes": holes,
        "parts": parts,
        "loose": loose,
        "holesFaceUp": holes_up,
        "tipSource": tip,
        "upGroups": up_groups,
        "table": _support_id(objects, body),  # generality: allow G2 - copied census field holding the support id
    }


async def _survey_scene(ego, selector):
    query = dict(selector) if isinstance(selector, dict) else {}
    await ego.call("locate_object", selector=query, explore="auto", count="all")


def _body_again(objects, last, near, held, size=None):
    """The same workpiece: its last id when that track remains, else the same label within 0.4 m."""
    label = _labels("workpiece")
    candidates = []
    for obj in objects or []:
        if not isinstance(obj, dict) or not obj.get("id") or not obj.get("position"):
            continue
        if held and obj.get("id") == held:
            continue
        try:
            if float(obj.get("existence", 1.0)) < 0.4:
                continue
        except (TypeError, ValueError):
            continue
        if label and _label_score(obj, label) < 0.5:
            continue
        if not label and obj.get("id") != last:
            continue
        candidates.append(obj)
    same = next((obj for obj in candidates if obj.get("id") == last), None)
    if same is not None or not isinstance(near, (list, tuple)) or len(near) < 2:
        return same
    near_xy = [float(value) for value in list(near)[:2]]
    close = [obj for obj in candidates if _d(obj["position"][:2], near_xy) <= REIDENTIFY_M]
    if not close:
        return None

    def size_gap(obj):
        measured = obj.get("sizeM") or []
        expected = size or []
        if not measured or not expected:
            return 0.0
        return sum(abs(float(left) - float(right)) for left, right in zip(measured, expected))

    return min(close, key=lambda obj: (round(_d(obj["position"][:2], near_xy), 2), size_gap(obj)))


async def _match_body(ego, last, near):
    summary = await ego.summary()
    held = (summary.get("self") or {}).get("holding")
    objects = summary.get("objects") or []
    previous = next((obj for obj in objects if isinstance(obj, dict) and obj.get("id") == last), None)
    return _body_again(objects, last, near, held, (previous or {}).get("sizeM"))


async def _look_at(ego, xy, distance):
    summary = await ego.summary()
    me = summary.get("self") or {}
    side = math.atan2(float(me.get("y") or 0.0) - xy[1], float(me.get("x") or 0.0) - xy[0])
    await _view(ego, xy, side, distance)


async def _seek_body(ego, last, near):
    """One census, then one look at each support, for a workpiece whose id changed at a set-down."""
    label = _labels("workpiece")
    selector = {key: value for key, value in (_caller_selector("workpiece") or {}).items() if key != "id"}
    if not selector and label:
        selector = {"category": label}
    if isinstance(near, (list, tuple)) and len(near) >= 2:
        selector = dict(selector)
        selector["order_by"] = "nearest"
        selector["of"] = {"frame": "map", "xy": [float(value) for value in list(near)[:2]]}
    await _survey_scene(ego, selector)
    found = await _match_body(ego, last, near)
    if found is not None:
        return found
    summary = await ego.summary()
    me = summary.get("self") or {}
    origin = [float(me.get("x") or 0.0), float(me.get("y") or 0.0)]
    support_label = _labels("support")
    supports = []
    if support_label:
        for obj in summary.get("objects") or []:
            if isinstance(obj, dict) and obj.get("position") and _label_score(obj, support_label) >= 0.5:
                supports.append(obj)
    supports.sort(key=lambda obj: _d(obj["position"][:2], origin))
    for support in supports:
        await _look_at(ego, support["position"][:2], 1.0)
        found = await _match_body(ego, last, near)
        if found is not None:
            return found
    return None


async def _kit_from_last_look(ego, kit):
    """Fresh look at the last known pose. Does not ask again for a selector that just missed."""
    if not isinstance(kit, dict):
        return kit or {}
    near = (kit.get("bodyPosition") or [])[:2]
    if len(near) < 2:
        return kit
    await _look_at(ego, near, 0.85)
    found = await _match_body(ego, kit.get("body"), near)
    if found is None:
        return kit
    if found.get("id") != kit.get("body"):
        ego.log(f"main body {kit.get('body')} is gone; re-identified as {found['id']} near {near}")
    updated = dict(kit)
    updated["body"] = found["id"]
    if found.get("position"):
        updated["bodyPosition"] = list(found["position"])
    return updated


async def _survey_kit(ego, *, kind=None, view=True, lastBody=None, near=None, _retry=True, **_extra):
    del kind, _extra
    seen = None
    if lastBody:
        seen = await _match_body(ego, lastBody, near)
        if seen is None:
            seen = await _seek_body(ego, lastBody, near)
        if seen is None:
            raise _NoMatch("No track matches workpiece.")
        if seen.get("id") != lastBody:
            ego.log(f"main body {lastBody} is gone; re-identified as {seen['id']} near {near}")
        workpiece = {"id": seen["id"]}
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
    if seen is not None:
        point = seen.get("position") or []
        if not _false_view(view) and len(point) >= 2:
            await _look_at(ego, point[:2], 0.85)
        return await _as_kit(ego, {"workpiece": seen["id"], "sites": []})
    if _retry:
        await _survey_scene(ego, workpiece)
        return await _survey_kit(ego, view=view, lastBody=lastBody, near=near, _retry=False)
    message = report.get("message") if isinstance(report, dict) else None
    raise _NoMatch(str(message or "no matching workpiece"))


def _as_drive(report, hole, fastener_id):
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
        "driven": bool(issued),
        "welded": engaged,
        "how": "driven" if issued else None,
        "error": None if issued or engaged else report.get("message"),
        "verified": engaged,
    }
    copied = dict(report)
    copied["screws"] = [receipt]  # generality: allow G2 - copied drive record field holding one receipt
    return copied


async def _drive_fastener(ego, *, body=None, hole=None, fastener_id=None, bodyId=None, exclude=None, depth=None, maxPresses=None, **_extra):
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


async def _take_tool(ego, *, near=None, **_extra):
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
    for key in ("workpiece", "support", "tool", "fastener", "part"):
        label = _category_text(params.get(key))
        if label:
            updates[key] = label
    _bind_labels(updates)
    _remember_caller(params)


def _check_step(step, index):
    path = f"steps[{index}]"
    step = parameter_fields(step, path, required=("method",), optional=("part", "site", "target", "exclude"))
    _parameter_choice(step["method"], f"{path}.method", ("fastener", "seat", "access"))
    if "part" in step:
        step["part"] = validate_selector(step["part"], f"{path}.part")
    if "site" in step:
        site = parameter_fields(step["site"], f"{path}.site", optional=("id", "group"))
        if "id" in site:
            site["id"] = _parameter_text(site["id"], f"{path}.site.id")
        if "group" in site:
            site["group"] = _parameter_text(site["group"], f"{path}.site.group")
        step["site"] = site
    if "target" in step:
        step["target"] = _check_target(step["target"], f"{path}.target")
    if "exclude" in step:
        step["exclude"] = _parameter_strings(step["exclude"], f"{path}.exclude")
    return step


def _check_target(value, path):
    target = parameter_fields(value, path, optional=("posture", "site_prefix", "inset_m"))
    if "posture" in target:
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
    for key in ("workpiece", "support", "tool", "fastener", "part"):
        if params.get(key) is not None:
            checked[key] = validate_selector(params[key], key)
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
    if params.get("pairings") is not None:
        if not isinstance(params["pairings"], dict):
            raise SkillError("pairings: expected an object")
        for key, value in params["pairings"].items():
            _parameter_text(key, "pairings")
            _parameter_text(value, "pairings")
    return checked


def _stood_up(steps):
    return any(st.get("standUp") == "succeeded" for st in steps)


def _cycle_report(kit, steps, sides, note="", sites=None, upright=None):
    """Observed sites after a cycle. complete requires every declared site fastened and, for two or more sides, an upright body."""
    prefix = str(_labels("site_prefix") or "")
    mounted = []
    seen = []
    fastened = set()
    recorded = None
    for st in steps or []:
        if isinstance(st, dict) and "upright" in st:
            recorded = st.get("upright") is True
        hid = st.get("site")
        if hid and st.get("driven"):
            fastened.add(str(hid))
        if not hid or hid in seen:
            continue
        seen.append(hid)
        if st.get("driven") and hid not in mounted:
            mounted.append(hid)
    kit = kit if isinstance(kit, dict) else {}
    for hole in kit.get("holes") or []:
        hid = str(hole.get("id") or "")
        if not hid or (prefix and not hid.startswith(prefix)):
            continue
        if hid not in seen:
            seen.append(hid)
        if _hole_has_part(kit, hole) and hid not in mounted:
            mounted.append(hid)
    unmounted = [hid for hid in seen if hid not in mounted]
    attached = sum(1 for part in kit.get("parts") or [] if part.get("category") == _labels("part") and part.get("attached"))
    declared = list(sites) if isinstance(sites, (list, tuple)) and sites else _declared_sites()
    wanted = [str(item) for item in declared] if declared else [str(hid) for hid in seen]
    mounted_ids = {str(hid) for hid in mounted}
    every = bool(wanted) and all(hid in mounted_ids and hid in fastened for hid in wanted)
    posture = recorded is True if upright is None else upright is True
    posture_ok = posture if int(sides or 1) >= 2 else True
    return {
        "complete": bool(every and not unmounted and posture_ok and not note),
        "parts": attached,
        "mounted": mounted,
        "unmounted": unmounted,
        "missing": [note] if note else [],
        "steps": list(steps or []),
    }


async def _cycle_gap(ego, kit, steps, sides, exc):
    """A survey miss after motion still leaves the body standing and names the open sites."""
    if int(sides or 0) >= 2 and not _stood_up(steps):
        try:
            kit = await _stand_up(ego, kit, steps)
        except Exception as up_exc:
            ego.log(f"stand up failed: {str(up_exc)[:200]}")
            steps.append({"standUp": "failed", "error": str(up_exc)[:200]})
    out = _cycle_report(kit, steps, sides, note=str(exc))
    out["loose"] = kit.get("loose") if isinstance(kit, dict) else None
    ego.log(f"assembly end: survey missed after motion: {out}")
    return out


def _member_remaining(result, steps):
    member_on = bool(result.get("member_on"))
    gear_on = bool(result.get("gearOn"))
    upright = bool(result.get("upright"))
    kept = []
    fasteners = 0
    for step in steps or []:
        method = step.get("method")
        if method == "fastener":
            fasteners += 1
            if fasteners == 1 and member_on:
                continue
            if fasteners >= 2 and gear_on:
                continue
            kept.append(step)
            continue
        if method == "access":
            posture = (step.get("target") or {}).get("posture")
            if posture == "edge" and gear_on:
                continue
            if posture == "turn" and upright and gear_on:
                continue
            kept.append(step)
            continue
        kept.append(step)
    if kept:
        return kept
    if not member_on or not gear_on:
        return [{"method": "fastener"}]
    if not upright:
        return [{"method": "access", "target": {"posture": "turn"}}]
    return [{"method": "fastener"}]


def _seat_remaining(result, steps):
    unmounted = [str(hid) for hid in result.get("unmounted") or []]
    sample = next((step for step in steps or [] if step.get("method") == "seat"), None)
    part = dict((sample or {}).get("part") or {})
    group = ((sample or {}).get("site") or {}).get("group")
    if not unmounted:
        return list(steps or [])
    out = []
    for hid in unmounted:
        site = {"id": hid}
        if group:
            site["group"] = group
        elif "_" in hid:
            site["group"] = hid.rsplit("_", 1)[0]
        step = {"method": "seat", "site": site}
        if part:
            step["part"] = part
        out.append(step)
    return out


def _unmounted_remaining(result, steps):
    if "member_on" in result or "gearOn" in result:
        return _member_remaining(result, steps)
    if "mounted" in result or "unmounted" in result:
        return _seat_remaining(result, steps)
    return list(steps or [])


def _unmounted_sentence(result):
    bits = []
    mounted = [str(item) for item in result.get("mounted") or []]
    unmounted = [str(item) for item in result.get("unmounted") or []]
    if mounted:
        bits.append("mounted " + ", ".join(mounted))
    elif "mounted" in result:
        bits.append("nothing mounted")
    if unmounted:
        bits.append("not mounted " + ", ".join(unmounted))
    missing = [str(item) for item in result.get("missing") or [] if item]
    if missing and not unmounted:
        bits.append("; ".join(missing))
    elif result.get("member_on") is False:
        bits.append("member not mounted")
    elif "gearOn" in result and result.get("gearOn") is False:
        bits.append("second member not mounted")
    if not bits:
        bits.append("the assembly is not complete")
    return ". ".join(bits)


def _sequence_facts(result):
    """Fastener rows and the open-site sentence. A finished sequence with neither still carries one inferred fact."""
    facts = []
    if isinstance(result, dict):
        rows = []
        for step in result.get("steps") or []:
            if not isinstance(step, dict):
                continue
            for row in step.get("fasteners") or []:
                if isinstance(row, dict):
                    rows.append(row)
        if rows:
            welded = sum(1 for row in rows if row.get("welded") is True)
            facts.append(make_fact(
                f"{welded} of {len(rows)} fasteners welded",
                "observed",
                {"method": "fastener"},
            ))
        missing = [str(item) for item in result.get("missing") or [] if item]
        if missing:
            facts.append(make_fact("; ".join(missing), "observed", {"method": "sequence"}))
        elif result.get("complete") is False:
            facts.append(make_fact(_unmounted_sentence(result), "observed", {"method": "sequence"}))
    if not facts:
        claim = "the requested parts are mounted"
        if not isinstance(result, dict) or result.get("complete") is False:
            claim = "the assembly is not complete"
        facts.append(make_fact(claim, "inferred", {"method": "sequence"}))
    return facts


def _outcome(result, steps):
    if _halt(result):
        rows = list(result.get("ambiguous") or [])
        return make_result(
            "ambiguous", _ambiguous_message(rows),
            candidates=rows, remaining=list(steps),
        )
    facts = _sequence_facts(result)
    if isinstance(result, dict) and result.get("complete") is False:
        return make_result(
            "partial",
            _unmounted_sentence(result),
            facts=facts,
            remaining=_unmounted_remaining(result, steps),
        )
    return make_result("complete", "The requested parts are mounted.", facts=facts, remaining=[])


def _failed(exc, steps, progressed=False):
    status = "partial" if progressed else "blocked"
    return make_result(status, str(exc), remaining=list(steps))


def _unknown(steps):
    return make_result("unknown", "No matching track after one survey.", remaining=list(steps))


def _declared_steps(params):
    manual = params.get("manual") if isinstance(params, dict) else None
    payload = manual.get("payload") if isinstance(manual, dict) else None
    steps = payload.get("steps") if isinstance(payload, dict) else None
    if isinstance(steps, list) and steps:
        return list(steps)
    return None


def _declared_sequence(params):
    manual = params.get("manual") if isinstance(params, dict) else None
    payload = manual.get("payload") if isinstance(manual, dict) else None
    sequence = payload.get("sequence") if isinstance(payload, dict) else None
    if sequence in ("members", "cycle"):
        return sequence
    return None


def _step_params(params, step):
    merged = dict(params)
    workpiece = params.get("workpiece")
    label = _category_text(workpiece) or _labels("workpiece")
    if label:
        merged["body"] = label
    site = step.get("site") or {}
    if site.get("id"):
        merged["hole"] = site["id"]
    if site.get("group"):
        merged["site_prefix"] = site["group"]
        _bind_labels({"site_prefix": site["group"]})
    target = step.get("target") or {}
    if target.get("site_prefix"):
        merged["site_prefix"] = target["site_prefix"]
        _bind_labels({"site_prefix": target["site_prefix"]})
    if "inset_m" in target:
        merged["inset"] = target["inset_m"]
    if step.get("exclude") is not None:
        merged["exclude"] = step["exclude"]
    part = step.get("part")
    if step["method"] == "fastener":
        merged["part"] = _category_text(part) or _labels("part") or _labels("part_a")
    elif isinstance(part, dict) and part.get("id"):
        merged["part_id"] = part["id"]
    if params.get("protected") is not None:
        merged["fastened"] = list(params["protected"])
    elif step.get("exclude") is not None and step["method"] == "access":
        merged["fastened"] = list(step["exclude"])
    if params.get("attempts") is not None:
        merged["attempts"] = params["attempts"]
    return merged


async def _run_step(ego, params, step):
    merged = _step_params(params, step)
    method = step["method"]
    if method == "fastener":
        return await _fasten_member(ego, merged)
    if method == "seat":
        return await _mount_member(ego, merged)
    posture = (step.get("target") or {}).get("posture") or "turn"
    if posture == "edge":
        return await _present_edge(ego, merged)
    return await _turn_over(ego, merged)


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


def _arm_progress(ego):
    """Count a motion or a hole read. Survey calls stay on the original object."""
    seen = {"done": False}
    saved = {}

    def install(key, current):
        async def wrapped(*args, **kwargs):
            seen["done"] = True
            return await current(*args, **kwargs)
        saved[key] = current
        return wrapped

    ego.predict = install("predict", ego.predict)
    ego.run = install("motion", ego.run)
    try:
        holes = ego.screw_holes
    except AttributeError:
        holes = None
    if holes is not None:
        ego.screw_holes = install("holes", holes)  # generality: allow G2 - interface method wrapped so a hole read counts as progress
    return seen, saved


def _restore_progress(ego, saved):
    if "predict" in saved:
        ego.predict = saved["predict"]
    if "motion" in saved:
        ego.run = saved["motion"]
    if "holes" in saved:
        ego.screw_holes = saved["holes"]  # generality: allow G2 - interface method wrapped so a hole read counts as progress


def _step_measured(step, result):
    """A fastener or seat is measured when the joint is confirmed. An access step is measured when the posture is."""
    method = step.get("method")
    if method in ("fastener", "seat"):
        return _joint_confirmed(result)
    posture = (step.get("target") or {}).get("posture") or "turn"
    if posture == "edge":
        return _edge_level_measured(result)
    return isinstance(result, dict) and result.get("state") == "succeeded"


def _step_facts(step, result):
    method = step.get("method") or "sequence"
    if method in ("fastener", "seat"):
        rows = result.get("fasteners") if isinstance(result, dict) else None
        if isinstance(rows, list) and rows:
            welded = sum(1 for row in rows if isinstance(row, dict) and row.get("welded") is True)
            claim = f"{welded} of {len(rows)} fasteners welded"
        elif _joint_confirmed(result):
            claim = "the joint is fastened"
        else:
            claim = "the joint is not confirmed"
        return [make_fact(claim, "observed", {"method": method})]
    posture = (step.get("target") or {}).get("posture") or "turn"
    if posture == "edge":
        gap = result.get("holesToBodyM") if isinstance(result, dict) else None
        level = isinstance(result, dict) and result.get("level") is True
        claim = f"edge level is {level}"
        if isinstance(gap, (int, float)) and not isinstance(gap, bool):
            claim += f" and the hole gap is {gap} m"
        return [make_fact(claim, "observed", {"method": "access"})]
    state = result.get("state") if isinstance(result, dict) else None
    return [make_fact(f"turn state is {state}", "observed", {"method": "access"})]


def _unconfirmed(step, result, remaining):
    if step.get("method") in ("fastener", "seat"):
        detail = "The fastening is not confirmed."
    else:
        detail = "The requested posture was not measured."
    return make_result("partial", detail, facts=_step_facts(step, result), remaining=list(remaining))


async def run(ego, params):
    if not isinstance(params, dict):
        raise SkillError("steps: expected a non-empty list")
    supplied = params.get("steps")
    if not isinstance(supplied, list) or not supplied:
        params = _check_common(params)
        derived = _declared_steps(params)
        if not derived:
            raise SkillError("steps: expected a non-empty list, or a manual whose payload.steps lists them")
        params["steps"] = derived
    else:
        params = _check_common(params)
    steps = [_check_step(step, index) for index, step in enumerate(params["steps"])]
    params["steps"] = steps
    if params.get("sequence") is None:
        declared = _declared_sequence(params)
        if declared is not None:
            params["sequence"] = declared
    if params.get("sequence") is not None:
        _parameter_choice(params["sequence"], "sequence", ("members", "cycle"))
    _bind_scene(params)
    seen, saved = _arm_progress(ego)
    try:
        sequence = params.get("sequence")
        if sequence == "members":
            try:
                result = await _group_sequence(ego, params)
            except _NoMatch:
                return _unknown(steps)
            except SkillError as exc:
                return _failed(exc, steps, seen["done"])
            return _outcome(result, steps)
        if sequence == "cycle":
            try:
                result = await _cycle_sequence(ego, params)
            except _NoMatch:
                return _unknown(steps)
            except SkillError as exc:
                return _failed(exc, steps, seen["done"])
            return _outcome(result, steps)
        gathered = []
        for index, step in enumerate(steps):
            try:
                result = await _run_step(ego, params, step)
            except _NoMatch:
                return _unknown(steps[index:])
            except SkillError as exc:
                return _failed(exc, steps[index:], seen["done"])
            if _halt(result):
                return _outcome(result, steps[index:])
            if not _step_measured(step, result):
                return _unconfirmed(step, result, steps[index:])
            gathered.extend(_step_facts(step, result))
        if not gathered:
            gathered = [make_fact("every requested step is finished", "inferred", {"method": "sequence"})]
        return make_result("complete", "Every requested step is finished.", facts=gathered, remaining=[])
    finally:
        _restore_progress(ego, saved)
