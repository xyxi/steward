"""Selector validation and resolution. Requires math, SkillError, and validation helpers."""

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
