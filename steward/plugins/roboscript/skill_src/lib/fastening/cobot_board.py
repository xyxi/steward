"""Cobot track rebinding for the fastener-board and hole-boss prototype.

The prototype footprint is 0.28 × 0.20 m with a 0.004 m tolerance per side.
Uses math, SkillError, FRESH_S, _LOGQ, _REF, _d, and _alias.
Requires the following sibling definitions:
_board: _board_like, _count_bosses, _flat_board_sized, _is, _proto_box
_board_like: _is
_count_bosses: _bossy
_is: _bossy, _is0
_named_board: _board, _is
"""


def _board(objects, cat):
    """The holed board, re-identified by geometry: depth perception drops and re-makes the board's track
    (a new id, sometimes another name), so among the board-like objects (named ``cat`` and board-sized,
    or flat, board-sized, with measured holes or some ``cat`` score) it prefers the one within 12 cm of
    where the board was last identified, then the last id, then a freshly seen one, then measured holes."""
    _count_bosses(objects)
    cands = [o for o in objects if o.get("position") is not None and _board_like(o, cat)]
    if not cands:
        # SAM can label the board as a puzzle_piece before it sees any holes or bosses.
        # Use the flat, board-sized part on the support in that case.
        sized = [o for o in objects if o.get("position") is not None and _flat_board_sized(o)
                 and not _is(o, LABELS["support"]) and not _is(o, LABELS["kit_fastener"]) and not _is(o, LABELS["powered_tool"])]
        if len(sized) != 1:
            return None
        cands = sized
    ref = _REF.get("xy")

    def rank(o):
        d = _d(o["position"], ref) if ref else 0.0
        fresh = float(o.get("lastSeenAgoS") or 0.0) <= FRESH_S
        size_ok = True
        if _REF.get("size"):
            s, r = o.get("sizeM") or [0, 0, 0], _REF["size"]
            size_ok = abs(max(s[0], s[1]) - max(r[0], r[1])) <= 0.08
        # Prefer a registered prototype box only near the last board position; a distant
        # phantom track would move every hole away from the board.
        return (_proto_box(o) and (not ref or d <= 0.20), d <= 0.12, o["id"] == _REF.get("id"), fresh and size_ok, bool(o.get("screwHoles")), _is(o, cat),
                float((o.get("categories") or {}).get(cat, 0.0)), -d)
    best = max(cands, key=rank)
    if _REF.get("id") and best["id"] != _REF["id"]:
        _LOGQ.append(f"board re-identified: {_REF['id']} -> {best['id']} ({best.get('category')}) at "
                     f"{[round(v, 3) for v in best['position'][:2]]}, last {_REF.get('xy')}")
    _REF.update(id=best["id"], xy=[float(best["position"][0]), float(best["position"][1])],
                size=list(best.get("sizeM") or [0, 0, 0]))
    return best


def _board_like(o, cat):
    s = o.get("sizeM") or [0.0, 0.0, 0.0]
    long_, short = max(s[0], s[1]), min(s[0], s[1])
    if _is(o, cat):  # board-sized: a fastener track that absorbed the board can carry its name
        # Reject parts too small to be the board: SAM can label the driver as the board.
        return long_ >= 0.19 and short >= 0.11
    score = float((o.get("categories") or {}).get(cat, 0.0))
    if 0.19 <= long_ <= 0.45 and short >= 0.11 and s[2] <= 0.06 and bool(o.get("screwHoles") or score >= 0.15):
        return True
    # Under SAM the board can be a puzzle_piece/flatware with no board score: board-sized, flat and with
    # hole bosses segmented on it.
    return 0.24 <= long_ <= 0.37 and 0.16 <= short <= 0.28 and s[2] <= 0.05 and int(o.get("_bosses") or 0) >= 2


def _bossy(o):
    """A hole boss of the board, not a fastener: with robot-side segmentation (phase1-sam) each dark boss is
    a flat track of its own (5 x 5 cm, under 2 cm tall; kit fastener, manual or picture to perception). A real
    fastener stands 6.5 cm, or lies 4.5 x 2.4 x 2.4 cm."""
    e = o.get("extentM")
    if e:
        # Use the measured extent: padding a 2 × 1.6 × 3 cm fastener to 6 × 6 × 3 cm
        # makes it look like a hole boss.
        long_, short = max(e[0], e[1]), min(e[0], e[1])
        return e[2] <= 0.012 or (e[2] < 0.035 and short >= 0.033 and long_ <= 0.07)
    s = o.get("sizeM") or [0.0, 0.0, 1.0]
    long_, short = max(s[0], s[1]), min(s[0], s[1])
    return s[2] <= 0.02 or (s[2] < 0.035 and short >= 0.07 and long_ <= 0.09)


def _count_bosses(objects):
    """Mark each flat board-sized object with how many boss-shaped tracks lie on it (``_bosses``)."""
    bosses = [o for o in objects if o.get("position") is not None and _bossy(o)
              and max((o.get("sizeM") or [1, 1])[:2]) <= 0.09]
    for o in objects:
        s = o.get("sizeM") or [0.0, 0.0, 0.0]
        if o.get("position") is None or max(s[0], s[1]) < 0.19 or s[2] > 0.06:
            continue
        yaw = math.radians(o.get("yawDeg") or 0.0)
        c, sn = math.cos(yaw), math.sin(yaw)
        n = 0
        for b in bosses:
            dx, dy = b["position"][0] - o["position"][0], b["position"][1] - o["position"][1]
            u, v = c * dx + sn * dy, -sn * dx + c * dy
            if abs(u) <= s[0] / 2 + 0.02 and abs(v) <= s[1] / 2 + 0.02:
                n += 1
        o["_bosses"] = n


def _flat_board_sized(o):
    s = o.get("extentM") or o.get("sizeM") or [0.0, 0.0, 0.0]
    long_, short = max(s[0], s[1]), min(s[0], s[1])
    return 0.22 <= long_ <= 0.37 and 0.16 <= short <= 0.30 and s[2] <= 0.05


def _is(o, cat):
    if cat == LABELS["kit_fastener"] and _bossy(o):
        return False
    return _is0(o, cat)


def _is0(o, cat):
    if o.get("category") == cat or _alias(o.get("category"), cat):
        return True
    return float((o.get("categories") or {}).get(cat, 0.0)) >= 0.5


async def _named_board(ego, objects, cat):
    """``_board``, named ``cat`` in the Ego state when perception called it something else, so its
    fastener holes (from the ``cat`` prior) and Steward's own insert and drive find it."""
    board = _board(objects, cat)
    while _LOGQ:
        ego.log(_LOGQ.pop(0))
    if board is not None and not _is(board, cat):
        try:
            await ego.annotate(board["id"], label=cat)
            ego.log(f"named {board['id']} ({board.get('category')}) {cat}")
            board = next((o for o in (await ego.summary())["objects"] if o["id"] == board["id"]), board)
        except SkillError:
            raise
        except Exception as exc:
            if "InfraError" in repr(type(exc)):
                raise
            ego.log(f"could not name {board['id']} {cat}: {str(exc)[:100]}")
    return board


def _proto_box(o):
    """The board box the Ego registered to its hole bosses (prototype footprint 0.28 x 0.20 m)."""
    s = o.get("extentM") or o.get("sizeM") or [0.0, 0.0, 0.0]
    return abs(max(s[0], s[1]) - 0.28) <= 0.004 and abs(min(s[0], s[1]) - 0.20) <= 0.004


def _set_board_ref(near):
    """A caller's board position (the recipe passes where it last identified the board)."""
    if near and len(near) >= 2:
        if not _REF.get("xy") or _d(_REF["xy"], near) > 0.02:
            _REF.pop("id", None)
        _REF["xy"] = [float(near[0]), float(near[1])]
