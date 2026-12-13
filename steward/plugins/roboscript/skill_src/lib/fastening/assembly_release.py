"""Shared release and survey answers for part attachment.

Uses the host skill's label table.
"""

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
