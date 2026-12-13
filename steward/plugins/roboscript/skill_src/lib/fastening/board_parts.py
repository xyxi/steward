"""Board selection and fastener and driver identification. Uses _is and SkillError."""


def _board(objects, cat):
    boards = [o for o in objects if _is(o, cat)]
    with_holes = [o for o in boards if o.get("screwHoles")]
    pool = with_holes or boards
    return pool[0] if pool else None


async def _name_parts(ego, board_cat):
    """Depth-camera perception renames tracks it re-creates (a fastener becomes pill_bottle, the board
    flatware): name the board, fasteners and driver by shape again before looking them up by category."""
    try:
        await ego.call("name_screw_parts", board=board_cat)
    except SkillError as exc:
        ego.log(f"name_screw_parts: {str(exc)[:120]}")


def _driver_category(value):
    """Return the driver category, using the default when the input is empty or an Ego id."""
    v = str(value or "").strip()
    return LABELS["powered_tool"] if not v or (len(v) > 2 and v[1] == ":" and v[2:].isdigit()) else v
