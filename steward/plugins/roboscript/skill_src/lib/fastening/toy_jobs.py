"""Toy car assembly and wheel mounting jobs with a 1,800 s default wait and up to four further polls."""


async def _finish(ego, receipt, wait=1800.0):
    job = await ego.run(receipt, wait_s=wait)
    n = 0
    while job.get("state") == "running" and n < 4:
        job = await ego.job(job["id"], wait)
        n += 1
    return job
