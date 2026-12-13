"""Planar fits from observed holes. Uses math, np, _d, and the skill's _safe call wrapper."""


def _board_y_axis(world, body):
    """World direction of the board's +y axis, fitted from holes known in both frames."""
    ids = sorted(body)
    sx = sy = 0.0
    for i in range(len(ids)):
        for j in range(i + 1, len(ids)):
            a, b = ids[i], ids[j]
            bx, by = body[b][0] - body[a][0], body[b][1] - body[a][1]
            wx, wy = world[b][0] - world[a][0], world[b][1] - world[a][1]
            if math.hypot(bx, by) < 0.02:
                continue
            ang = math.atan2(wy, wx) - math.atan2(by, bx)
            sx += math.cos(ang)
            sy += math.sin(ang)
    if sx == 0.0 and sy == 0.0:
        return None
    rot = math.atan2(sy, sx)
    return (-math.sin(rot), math.cos(rot))


async def _fit_all(ego, board_id, first, reads=3):
    """Every hole's world xy from one rigid planar fit of bodyP->worldP over several screw_holes reads."""
    recs = [first]
    for k in range(reads - 1):
        await ego.sleep(0.5)
        recs.append(await _safe(ego.screw_holes, board_id))
    pairs = [(h["id"], h["bodyP"][:2], h["worldP"][:2]) for r in recs for h in r.get("holes") or []
             if h.get("bodyP") and h.get("worldP")]
    if len(pairs) < 2:
        return {}
    bx = sum(p[1][0] for p in pairs) / len(pairs)
    by = sum(p[1][1] for p in pairs) / len(pairs)
    wx = sum(p[2][0] for p in pairs) / len(pairs)
    wy = sum(p[2][1] for p in pairs) / len(pairs)
    h00 = sum((p[1][0] - bx) * (p[2][0] - wx) for p in pairs)
    h01 = sum((p[1][0] - bx) * (p[2][1] - wy) for p in pairs)
    h10 = sum((p[1][1] - by) * (p[2][0] - wx) for p in pairs)
    h11 = sum((p[1][1] - by) * (p[2][1] - wy) for p in pairs)
    ang = math.atan2(h01 - h10, h00 + h11)
    c, s = math.cos(ang), math.sin(ang)
    out = {}
    for hid, b, _ in pairs:
        out[hid] = [c * (b[0] - bx) - s * (b[1] - by) + wx, s * (b[0] - bx) + c * (b[1] - by) + wy]
    return out


async def _fit_hole(ego, board_id, hole, reads=3):
    """World xy of ``hole`` from one rigid planar fit of every hole's bodyP->worldP over several reads."""
    body, world, raw = [], [], []
    for k in range(reads):
        rec = await _safe(ego.screw_holes, board_id)
        for h in rec.get("holes") or []:
            if h.get("bodyP") and h.get("worldP"):
                body.append(h["bodyP"][:2])
                world.append(h["worldP"][:2])
                if h.get("id") == hole:
                    raw.append(h["worldP"][:2])
                    target_body = h["bodyP"][:2]
        if k + 1 < reads:
            await ego.sleep(0.5)
    if not raw:
        return None, None
    b = np.array(body, dtype=float)
    w = np.array(world, dtype=float)
    bc, wc = b.mean(axis=0), w.mean(axis=0)
    h = (b - bc).T @ (w - wc)
    ang = math.atan2(h[0, 1] - h[1, 0], h[0, 0] + h[1, 1])
    rot = np.array([[math.cos(ang), -math.sin(ang)], [math.sin(ang), math.cos(ang)]])
    fit = rot @ (np.array(target_body, dtype=float) - bc) + wc
    spread = float(max(_d(r, fit) for r in raw))
    return [float(fit[0]), float(fit[1])], round(spread, 4)
