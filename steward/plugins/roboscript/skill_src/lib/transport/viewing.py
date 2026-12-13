"""Close-view searches. Requires math and the transport wait helpers."""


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


def transport_remember_boxes(objects, exclude_ids=()):
    """Keep, per track id, the largest box seen (a split track shrinks the box it is left with)."""
    skip = set(exclude_ids or ())
    store = transport_box_store()
    for box in transport_support_boxes(objects, exclude_ids=skip):
        old = store.get(box[0])
        if old is None or box[4] * box[5] >= old[4] * old[5]:
            store[box[0]] = box
    return [box for box in store.values() if box[0] not in skip]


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


async def transport_view_point(ego, summary, xy, distance, side=None, scan="approach", looks=None, margin=0.55, absolute=False):
    """Face a map point with the same search used for a track."""
    obj = {"id": "place", "position": [xy[0], xy[1], 0.0]}
    obj["extentM"] = [0.0, 0.0, 0.0]
    obj["sizeM"] = list(obj["extentM"])
    if scan == "clearance":
        return await transport_view_clearance(ego, summary, obj, distance, side, looks, margin)
    return await transport_view_approach(ego, summary, obj, distance, side, absolute)
