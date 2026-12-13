"""Shared waits, binding and geometry for transport skills. Requires json, math, and SkillError."""


def transport_held(summary):
    """The held track id, None when the hand is empty, or unknown when the pose is missing."""
    self = summary.get("self")
    if not isinstance(self, dict) or "holding" not in self:
        return "unknown"
    return self.get("holding")


def transport_fail_store():
    """Per-track refusal counts for the reach-strip release. One process, one store."""
    try:
        store = transport_fail_store.values
    except AttributeError:
        transport_fail_store.values = store = {}
    return store


def transport_box_store():
    """Largest support box seen by the clearance scan, keyed by track id."""
    try:
        store = transport_box_store.values
    except AttributeError:
        transport_box_store.values = store = {}
    return store


async def transport_sleep(ego, seconds, advisory=True):
    """Let world time pass. An advisory wait that times out is not a skill failure."""
    if not advisory:
        await ego.sleep(seconds)
        return
    try:
        await ego.sleep(seconds)
    except Exception as exc:  # noqa: BLE001 - advisory wait
        ego.log(f"sleep {seconds} s cut short: {str(exc)[:100]}")


async def transport_observe(ego, advisory=True):
    """Take a fresh look. An advisory look that times out is skipped."""
    if not advisory:
        await ego.observe()
        return
    try:
        await ego.observe()
    except Exception as exc:  # noqa: BLE001 - the state is refreshed by keyframes anyway
        ego.log(f"observe skipped: {str(exc)[:100]}")


async def transport_finish(ego, receipt, wait, polls, job_wait):
    """Run a receipt and poll while it is still running."""
    job = await ego.run(receipt, wait_s=wait)
    for _ in range(polls):
        if job.get("state") != "running":
            break
        job = await ego.job(job["id"], job_wait)
    return job


async def transport_await(ego):
    """Wait for a motion that is still running before starting another."""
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


async def transport_safe(ego, method, *args):
    """Call an advisory ego method. Infrastructure failures still propagate."""
    try:
        return await method(*args)
    except SkillError:
        raise
    except Exception as exc:  # noqa: BLE001 - a vanished track is reported, not fatal
        if "InfraError" in repr(type(exc)):
            raise
        return {"error": str(exc)[:200]}


def transport_distance(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])


def transport_wrap(angle):
    return math.atan2(math.sin(angle), math.cos(angle))


def transport_footprint(obj):
    size = (obj or {}).get("extentM") or (obj or {}).get("sizeM") or [0.0, 0.0]
    return float(max(size[:2])) if size else 0.0


def transport_size(obj):
    return (obj or {}).get("extentM") or (obj or {}).get("sizeM") or [0.0, 0.0, 0.0]


def transport_dump(value):
    """Serialize one pending item so it can be passed back as a parameter."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def transport_short(receipt):
    return (f"feasible={receipt.get('feasible')} risk={float(receipt.get('risk') or 0.0):.2f} "
            f"issues={[str(item)[:100] for item in (receipt.get('issues') or [])[:2]]}")


def transport_describe(obj):
    if obj is None:
        return None
    return {
        "category": obj.get("role") or obj.get("category"),
        "color": obj.get("color"),
        "footprint": round(transport_footprint(obj), 3),
        "position": obj.get("position"),
    }


def transport_budget_issue(started, now, budget):
    """A reason the caller budget cannot be met, or None while time remains."""
    try:
        started_f = float(started)
        now_f = float(now)
        budget_f = float(budget)
    except (TypeError, ValueError):
        return "The time budget cannot be checked because the clock is missing."
    if not math.isfinite(started_f) or not math.isfinite(now_f) or not math.isfinite(budget_f):
        return "The time budget cannot be checked because the clock is missing."
    if now_f - started_f > budget_f:
        return "The time budget was exceeded before the release."
    return None


def transport_upright_issue(summary, *, roll=None, held_roll=0.0, held_standing=False):
    """A reason the held track cannot stay upright, or None when it can."""
    if held_standing or abs(float(held_roll or 0.0)) > 0.2 or (roll is not None and abs(float(roll)) > 0.2):
        return "The held track is not upright."
    held = transport_held(summary)
    obj = next((row for row in summary.get("objects") or [] if row.get("id") == held), None)
    if not isinstance(obj, dict) or not obj.get("position"):
        return "The held track has no pose, so upright handling cannot be checked."
    orientation = obj.get("orientation")
    if isinstance(orientation, str) and orientation.strip():
        if orientation.strip().lower() not in ("upright", "vertical"):
            return "The held track is not upright."
        return None
    size = obj.get("extentM") or obj.get("sizeM")
    if not isinstance(size, (list, tuple)) or len(size) < 3:
        return "The held track has no pose, so upright handling cannot be checked."
    try:
        wide = max(float(size[0]), float(size[1]))
        tall = float(size[2])
    except (TypeError, ValueError):
        return "The held track has no pose, so upright handling cannot be checked."
    if not math.isfinite(wide) or not math.isfinite(tall) or wide > tall:
        return "The held track is not upright."
    return None
