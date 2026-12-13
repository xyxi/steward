"""Toy assembly approach and prediction receipts. Uses math, SkillError, and _finish."""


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


def _brief(r):
    return (f"feasible={r.get('feasible')} risk={r.get('risk')} within={r.get('withinRiskLimit')} "
            f"issues={[str(i)[:220] for i in (r.get('issues') or [])[:3]]}")
