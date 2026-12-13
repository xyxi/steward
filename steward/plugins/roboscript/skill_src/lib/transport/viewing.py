"""Close-view searches. Requires math and the transport wait helpers."""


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


def transport_remember_boxes(objects):
    """Keep, per track id, the largest box seen (a split track shrinks the box it is left with)."""
    store = transport_box_store()
    for box in transport_support_boxes(objects):
        old = store.get(box[0])
        if old is None or box[4] * box[5] >= old[4] * old[5]:
            store[box[0]] = box
    return list(store.values())


def transport_gap(box, x, y):
    """Distance from (x, y) to a yaw-oriented box (0 inside)."""
    _, cx, cy, yaw, hx, hy = box
    c, s = math.cos(-yaw), math.sin(-yaw)
    lx, ly = c * (x - cx) - s * (y - cy), s * (x - cx) + c * (y - cy)
    return math.hypot(max(abs(lx) - hx, 0.0), max(abs(ly) - hy, 0.0))


def transport_clear_of(boxes, x, y, margin):
    return all(transport_gap(box, x, y) >= margin for box in boxes)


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


async def transport_view_point(ego, summary, xy, distance, side=None, scan="approach", looks=None, margin=0.55, absolute=False):
    """Face a map point with the same search used for a track."""
    obj = {"id": "place", "position": [xy[0], xy[1], 0.0]}
    obj["extentM"] = [0.0, 0.0, 0.0]
    obj["sizeM"] = list(obj["extentM"])
    if scan == "clearance":
        return await transport_view_clearance(ego, summary, obj, distance, side, looks, margin)
    return await transport_view_approach(ego, summary, obj, distance, side, absolute)
