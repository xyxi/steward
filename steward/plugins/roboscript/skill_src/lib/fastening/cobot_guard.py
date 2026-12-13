"""Cobot Ego adapters for stale tracks and refused operations. Uses SkillError.

Requires _conv for _Guard and _Stale for _conv and _safe.
"""


class _Stale(SkillError):
    """An Ego API refusal (an id no longer tracked, ...): a SkillError the recipe handles."""


async def _conv(co):
    try:
        return await co
    except SkillError:
        raise
    except Exception as exc:
        if "InfraError" in repr(type(exc)):
            raise
        raise _Stale(str(exc)[:300]) from None


class _Guard:
    """The Ego API with its refusals (e.g. "unknown object" for a vanished track) raised as SkillError,
    so a stale id ends one step, not the whole recipe."""

    def __init__(self, ego):
        self.api = ego

    def log(self, message):
        return self.api.log(message)

    async def summary(self):
        return await _conv(self.api.summary())

    async def query(self, *a, **k):
        return await _conv(self.api.query(*a, **k))

    async def observe(self):
        return await _conv(self.api.observe())

    async def inspect(self, *a, **k):
        return await _conv(self.api.inspect(*a, **k))

    async def screw_holes(self, entity):
        return await _conv(self.api.screw_holes(entity))

    async def gripper_pose(self):
        return await _conv(self.api.gripper_pose())

    async def annotate(self, *a, **k):
        return await _conv(self.api.annotate(*a, **k))

    async def sleep(self, seconds):
        return await _conv(self.api.sleep(seconds))

    async def predict(self, skill, **params):
        return await _conv(self.api.predict(skill, **params))

    async def run(self, receipt, wait_s=600.0):
        return await _conv(self.api.run(receipt, wait_s=wait_s))

    async def explore(self, wait_s=300.0):
        # A SAM look-around can outlast 300 s. Ego refuses motion while it is still running.
        job = await _conv(self.api.explore(wait_s=wait_s))
        for _ in range(12):
            if not isinstance(job, dict) or job.get("state") != "running" or not job.get("id"):
                break
            job = await _conv(self.api.job(job["id"], 300.0))
        return job

    async def settle(self):
        """Wait for a motion still running (a look started before this call)."""
        cur = (await _conv(self.api.summary())).get("currentSkill") or {}
        for _ in range(12):
            if cur.get("state") != "running" or not cur.get("id"):
                break
            self.api.log(f"waiting for the running {cur.get('skill')} ({cur['id']}) to end")
            cur = await _conv(self.api.job(cur["id"], 300.0))

    async def job(self, job_id, wait_s=0.0):
        return await _conv(self.api.job(job_id, wait_s=wait_s))

    async def stop(self):
        return await _conv(self.api.stop())

    async def call(self, name, **params):
        return await _conv(self.api.call(name, **params))


async def _safe(coro_fn, *args):
    try:
        return await coro_fn(*args)
    except _Stale as exc:
        return {"error": str(exc)[:200]}
    except SkillError:
        raise
    except Exception as exc:
        if "InfraError" in repr(type(exc)):
            raise
        return {"error": str(exc)[:200]}
