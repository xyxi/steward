"""Toy fastening and reorientation jobs with a 2,400 s default wait and up to four further polls."""


async def _finish(ego, receipt, wait=2400.0):
    job = await ego.run(receipt, wait_s=wait)
    n = 0
    while job.get("state") == "running" and n < 4:
        job = await ego.job(job["id"], wait)
        n += 1
    return job
