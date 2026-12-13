"""Tool pickup and set-down receipts and polling with a 900 s default wait and up to three further polls."""


def _brief(r):
    return (f"within={r.get('withinRiskLimit')} issues={[str(i)[:160] for i in (r.get('issues') or [])[:2]]}")


async def _finish(ego, receipt, wait=900.0):
    job = await ego.run(receipt, wait_s=wait)
    n = 0
    while job.get("state") == "running" and n < 3:
        job = await ego.job(job["id"], wait)
        n += 1
    return job
