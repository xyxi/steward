"""Job-scoped execution on an explicitly installed Ego server.

These routes sit beside Steward's native Ego routes and reach a few runtime internals.
README.md, "Steward internals this plugin relies on", lists them; the tests in
tests/test_roboscript_dispatch.py exercise them against the real SkillExecutor.
"""
from threading import Lock
from uuid import UUID

from steward.net import HttpError

DISPATCH = ("POST", "/ego/roboscript/dispatch")
CANCEL = ("POST", "/ego/roboscript/cancel")


def guarded(runtime, route, fn):
    """Map errors as steward.ego.server.ego_api does for its own routes."""
    def wrapped(query, body):
        try:
            return fn(query, body or {})
        except HttpError:
            raise
        except KeyError as exc:
            raise HttpError(404, str(exc).strip("'")) from None
        except (PermissionError, RuntimeError, ValueError) as exc:
            raise HttpError(409, str(exc)) from None
        except Exception as exc:  # noqa: BLE001 - reported to the operator, then to the caller as 500
            alert = getattr(runtime, "alert", None)
            if alert is not None:
                alert(f"Ego API {route[0]} {route[1]} 出现异常：{type(exc).__name__}: {exc}", "api")
            raise HttpError(500, f"{type(exc).__name__}: {exc}") from None
    return wrapped


def install_dispatch(server, runtime):
    if DISPATCH in server.routes:
        return
    # The native route is already guarded and recorded by ego_api, so its errors are HttpError.
    native_run = server.routes.get(("POST", "/skill/run"))
    executor = getattr(runtime, "executor", None)
    if native_run is None or not hasattr(executor, "_lock") or not hasattr(executor, "current"):
        # Refuse here, before any route is added, instead of failing at the first cancel.
        raise RuntimeError(
            "steward-roboscript cannot add its routes to this Ego server: it needs the native "
            "POST /skill/run route and SkillExecutor._lock and .current. See README.md, "
            '"Steward internals this plugin relies on".')
    # One entry per ticket, kept for this server's lifetime:
    #   ("cancelled",)                        the cancel reached the server first
    #   ("job", prediction, job_id)           the native dispatch started this job
    #   ("failed", prediction, status, text)  the native dispatch refused; a retry gets the same answer
    # The lock is held across the native call, so a retry or cancel of the same ticket waits for
    # its outcome instead of seeing an unfinished dispatch. The executor runs one skill at a time,
    # and every recorded request already queues on the runtime's input lock.
    tickets = {}
    lock = Lock()

    def ticket(body):
        try:
            return UUID(body["ticket"])
        except (KeyError, TypeError, ValueError, AttributeError):
            raise HttpError(400, "Expected a UUID dispatch ticket") from None

    def dispatch(query, body):
        key = ticket(body)
        prediction = body.get("receipt")
        if not isinstance(prediction, str) or not prediction:
            raise HttpError(400, "Expected a prediction receipt")
        with lock:
            entry = tickets.get(key)
            if entry is None:
                try:
                    job = native_run({}, {"receipt": prediction})
                except HttpError as exc:
                    tickets[key] = ("failed", prediction, exc.status, str(exc))
                    raise
                tickets[key] = ("job", prediction, job["id"])
                return job
        if entry[0] == "cancelled":
            raise HttpError(409, "Dispatch ticket was cancelled")
        if entry[1] != prediction:
            raise HttpError(409, "Dispatch ticket was already used for another prediction")
        if entry[0] == "failed":
            raise HttpError(entry[2], entry[3])
        return runtime.job(entry[2])

    def cancel(query, body):
        key = ticket(body)
        with lock:
            entry = tickets.setdefault(key, ("cancelled",))
        if entry[0] != "job":
            return {"stopped": None}
        _, prediction, jid = entry
        record = {"method": "GET", "path": "/skill/status", "query": {"job": jid}, "body": None}

        def stop_if_current():
            # The same lock protects SkillExecutor.start() when it replaces current.
            executor = runtime.executor
            with executor._lock:
                job = executor.current
                if not job or job.id != jid or job.receipt != prediction or job.state != "running":
                    return {"stopped": None}
                # Record a native stop only if this call really stops its own job.
                record.update(method="POST", path="/skill/stop", query={}, body={})
                return runtime.stop_motion()

        return runtime.apply(record, stop_if_current)

    server.routes[DISPATCH] = guarded(runtime, DISPATCH, dispatch)
    server.routes[CANCEL] = guarded(runtime, CANCEL, cancel)
