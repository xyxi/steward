"""One deployed-tier RGB-D sample. Strip simulator labels before crossing the Ego API."""
import io
import json
import math

import numpy as np

from steward.ego.kinematics import reference_to_odometry
from steward.ego.perception import decode_rgbd
from steward.net import Binary

from .dispatch import guarded, install_dispatch

RGBD = ("GET", "/ego/roboscript/rgbd")


def head_frame(runtime):
    frame = decode_rgbd(runtime.link.rgbd("head_camera"))
    if frame["camera"] != "head_camera":
        raise ValueError("Expected the calibrated head_camera")
    rgb, depth = frame["rgb"], frame["depth"]
    h, w = depth.shape
    if rgb.shape != (h, w, 3) or not 0 < frame["fovy"] < 180:
        raise ValueError("Invalid RGB-D dimensions or field of view")
    header = frame["header"]
    sample = {"odometry": header["odometry"], "joint_encoders": header["joints"]}
    cam = reference_to_odometry(runtime.estimator.robot_model, sample)
    focal = h / (2 * math.tan(math.radians(frame["fovy"]) / 2))
    info = {"camera": "head_camera", "frame": "odometry", "stamp": header["stamp"],
            "joints": header["joints"], "grippers": {link: {"state": g["state"], "holding": g["holding"]}
                                                     for link, g in header["grippers"].items()}}
    buf = io.BytesIO()
    np.savez_compressed(buf, rgb=rgb, depth=depth, cam2world=cam,
                        K=[[focal, 0, (w-1)/2], [0, focal, (h-1)/2], [0, 0, 1]],
                        metadata=json.dumps(info))
    return Binary(buf.getvalue(), "application/octet-stream")


def _identity_prefix(server) -> str | None:
    """Return ``/instance/<id>`` if this Ego server advertises an upstream EgoIdentity."""
    handler = server.routes.get(("GET", "/ego/identity"))
    if handler is None:
        return None
    info = handler({}, {})
    instance = info.get("instance") if isinstance(info, dict) else None
    if not isinstance(instance, str) or not instance or "/" in instance:
        raise RuntimeError(f"steward-roboscript: invalid GET /ego/identity payload: {info!r}")
    return f"/instance/{instance}"


def install(server, runtime):
    """Install the sensor and scoped dispatch routes on this Ego server only."""
    install_dispatch(server, runtime)
    server.routes[RGBD] = guarded(runtime, RGBD, lambda query, body: head_frame(runtime))
    prefix = _identity_prefix(server)
    if prefix:
        from .dispatch import CANCEL, DISPATCH

        for method, path in (DISPATCH, CANCEL, RGBD):
            server.routes[(method, f"{prefix}{path}")] = server.routes[(method, path)]
