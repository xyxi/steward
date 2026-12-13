"""Polling for running and newly started Ego jobs. Uses built-ins only.

_await_running polls up to twelve times for 300 s per poll. _finish uses a
1,200 s default wait and up to three further polls. finish waits 600 s and
polls up to six more times for 300 s per poll.
"""


async def _await_running(ego):
    """Wait for a motion the robot is still running (a look the agent started whose tool call
    returned before it ended): a new motion is refused until it ends."""
    current = (await ego.summary()).get("currentSkill") or {}
    if current.get("state") == "running" and current.get("id"):
        ego.log(f"waiting for the running {current.get('skill')} ({current['id']}) to end")
        job = current
        for _ in range(12):
            job = await ego.job(job["id"], 300.0)
            if job.get("state") != "running":
                break
        return job
    return None


async def _finish(ego, receipt, wait=1200.0):
    job = await ego.run(receipt, wait_s=wait)
    n = 0
    while job.get("state") == "running" and n < 3:
        job = await ego.job(job["id"], wait)
        n += 1
    return job


async def finish(ego, receipt):
    job = await ego.run(receipt, wait_s=600.0)
    for _ in range(6):
        if job.get("state") != "running":
            break
        job = await ego.job(job["id"], 300.0)
    return job
