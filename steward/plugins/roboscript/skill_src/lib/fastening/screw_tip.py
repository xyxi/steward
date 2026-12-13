"""Fastener tip observations and orientation checks. Uses _safe."""


async def _confirm_screw(ego, screw_id):
    "True when the fastener's tip is camera-observed pointing down."
    for k in range(4):
        rec = await _safe(ego.screw_holes, screw_id)
        if rec.get("tipSource") == "observed":
            tips = [h for h in rec.get("holes") or [] if h.get("facing")]
            return (not tips) or tips[0].get("facing") == "down"
        await ego.sleep(1.0)
        await ego.observe()
    return False


async def _confirm_tip(ego, held):
    for k in range(5):
        rec = await _safe(ego.screw_holes, held)
        if rec.get("tipSource") == "observed":
            return True
        await ego.sleep(1.0)
        await ego.observe()
    return False


async def _tip_deg(ego, sid):
    '|tipRollDeg| of a fastener when the camera observed it, else None.'
    rec = await _safe(ego.screw_holes, sid)
    if rec.get("tipSource") != "observed" or rec.get("tipRollDeg") is None:
        return None
    return abs(float(rec["tipRollDeg"]))


async def _upright(ego, screw):
    """False only when a camera-observed tip points somewhere other than down."""
    for k in range(3):
        rec = await _safe(ego.screw_holes, screw["id"])
        if rec.get("tipSource") == "observed":
            tips = [h for h in rec.get("holes") or [] if h.get("facing")]
            return (not tips) or tips[0].get("facing") == "down"
        await ego.sleep(1.0)
        await ego.observe()
    size = screw.get("sizeM") or [0.0, 0.0, 0.0]
    return size[2] >= 0.6 * max(size[0], size[1])
