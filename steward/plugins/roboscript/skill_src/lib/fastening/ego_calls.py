"""Ego calls for fastening and Cobot body identification. Uses SkillError.

_on_cobot identifies the twin-arm Cobot by the _link6 gripper-link suffix
(L_link6 or R_link6). The single-arm body names its link gripper.
"""


async def _now(ego):
    """World time: what ego.sleep returns (None when the stub or the world does not say)."""
    try:
        return float(await ego.sleep(0.0))
    except (SkillError, TypeError, ValueError):
        return None


async def _on_cobot(ego):
    """True on the twin-arm Cobot Magic: its working gripper is a Piper arm's link6 (L_link6 / R_link6);
    the one-arm steward-bot's is called ``gripper``."""
    try:
        link = str((await ego.gripper_pose()).get("gripper_link") or "")
    except Exception as exc:
        if "InfraError" in repr(type(exc)):
            raise
        return False
    return link.endswith("_link6")


async def _safe(coro_fn, *args):
    try:
        return await coro_fn(*args)
    except SkillError:
        raise
    except Exception as exc:
        if "InfraError" in repr(type(exc)):
            raise
        return {"error": str(exc)[:200]}
