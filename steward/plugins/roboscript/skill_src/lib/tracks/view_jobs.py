"""Carry and close-view job polling with a 600 s initial wait and up to six 300 s polls."""


async def _finish(ego, receipt):
    job = await ego.run(receipt, wait_s=600.0)
    for _ in range(6):
        if job.get("state") != "running":
            break
        job = await ego.job(job["id"], 300.0)
    return job
