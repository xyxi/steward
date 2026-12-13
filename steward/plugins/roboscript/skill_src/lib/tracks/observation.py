"""Observation waits and exploration. Uses _await_running from the calling skill."""


async def _sleep(ego, seconds):
    """Let world time pass; a clock wait that times out while a slow keyframe holds the world is
    not a failure of the skill (the world simply has not moved on yet)."""
    try:
        await ego.sleep(seconds)
    except Exception as exc:  # noqa: BLE001 - advisory wait
        ego.log(f"sleep {seconds} s cut short: {str(exc)[:100]}")


async def _observe(ego):
    """Take a fresh look; a look that times out on a slow segmenter is skipped, since the
    keyframe taken on coming to rest already shows the same view."""
    try:
        await ego.observe()
    except Exception as exc:  # noqa: BLE001 - advisory: the Ego state is refreshed by keyframes anyway
        ego.log(f"observe skipped: {str(exc)[:100]}")


async def _explore(ego):
    """Look around in place and wait for the look to end: with robot-side segmentation a look
    takes many minutes of wall time, longer than one explore wait. A look already running (the
    agent's own) is waited for instead of starting another."""
    job = await _await_running(ego)
    if job is not None and job.get("skill") == "look_around":
        return job
    job = await ego.explore(wait_s=1800.0)
    for _ in range(12):
        if job.get("state") != "running":
            break
        job = await ego.job(job["id"], 300.0)
    return job
