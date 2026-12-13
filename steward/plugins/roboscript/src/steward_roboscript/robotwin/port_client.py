"""HTTP client translating Steward's unmodified ``robotwin_port.py`` into RoboScript's
agent-plane contracts (``Frame``, ``RobotState``, ``ExecuteResult``).

This module speaks only Steward's robot-port HTTP endpoints (``/identity``, ``/sensors``,
``/sensors/rgbd``, ``/sensors/proprioception``, ``/command``). It never reads simulator
ground truth or evaluation success flags.
"""

from __future__ import annotations

import io
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

import httpx
import numpy as np
from numpy.typing import NDArray

from roboscript.contracts.action import ActionBatch, ExecuteResult, StepState
from roboscript.contracts.geometry import Pose
from roboscript.contracts.robot import Arm, ArmState, RobotState
from roboscript.embodiments import EmbodimentProfile
from roboscript_robotwin.frames import Frame

log = logging.getLogger(__name__)

_ARM_TO_GRIP_ALIAS: dict[str, str] = {"left": "L", "right": "R"}


@dataclass(frozen=True)
class PortObservation:
    """One camera + proprioception snapshot fetched from ``robotwin_port.py``."""

    frames: dict[str, Frame]
    robot: RobotState
    instruction: str | None


def depth_mm_to_m(millimetres: NDArray[Any]) -> NDArray[np.float32]:
    """Convert RoboTwin uint16/float depth in millimetres to float32 metres (0 where invalid)."""
    depth = np.asarray(millimetres, dtype=np.float64) / 1000.0
    return np.where(np.isfinite(depth) & (depth > 0), depth, 0.0).astype(np.float32)


def extrinsic_to_cam2world(extrinsic_cv: Any) -> NDArray[np.float64]:
    """Invert a 3x4 OpenCV world-to-camera matrix into a 4x4 camera-to-world matrix."""
    ext = np.asarray(extrinsic_cv, dtype=np.float64)
    if ext.shape == (3, 4):
        world2cam = np.vstack([ext, [0.0, 0.0, 0.0, 1.0]])
    elif ext.shape == (4, 4):
        world2cam = ext
    else:
        raise ValueError(f"unexpected extrinsic_cv shape {ext.shape}")
    return np.linalg.inv(world2cam)


def ee_to_tcp_pose(ee: Pose, offset: tuple[float, float, float]) -> Pose:
    """Compute TCP pose from EE pose and EE-frame offset (``tcp = ee + R_ee @ offset``)."""
    mat = ee.matrix()
    p = (mat[:3, :3] @ np.asarray(offset, dtype=np.float64) + mat[:3, 3]).tolist()
    return Pose(p=(float(p[0]), float(p[1]), float(p[2])), q=ee.q)


def build_robot_state(
    prop: dict[str, Any],
    profile: EmbodimentProfile,
    *,
    step: int,
    step_limit: int | None,
) -> RobotState:
    """Translate Steward ``/sensors/proprioception`` JSON into RoboScript ``RobotState``."""
    joints_map: dict[str, float] = prop["joints"]
    cmd_vec = [float(v) for v in prop["jointAction"]["vector"]]
    endpose: dict[str, list[float]] = prop["endpose"]
    arms: dict[Arm, ArmState] = {}

    for arm_name, spec in profile.arms.items():
        a0, a1 = spec.action
        ee_pose = Pose.from_list(endpose[arm_name])
        tcp_pose = ee_to_tcp_pose(ee_pose, spec.ee_to_tcp)
        measured = [float(joints_map[j]) for j in spec.joints]
        cmd_joints = [float(v) for v in cmd_vec[a0:a1]]
        finger_val = float(joints_map[spec.gripper.joint])
        arms[arm_name] = ArmState(
            ee=ee_pose,
            tcp=tcp_pose,
            joints=measured,
            joints_cmd=cmd_joints,
            gripper=float(spec.gripper.opening(finger_val)),
            gripper_cmd=float(cmd_vec[spec.gripper_index]),
        )

    return RobotState(
        step=step,
        step_limit=step_limit,
        arms=arms,
        qpos_cmd=cmd_vec,
    )


def qpos_to_command(qpos: list[float], profile: EmbodimentProfile) -> dict[str, Any]:
    """Translate RoboScript's 14-DoF ``qpos`` vector into Steward ``POST /command`` JSON."""
    joints: dict[str, float] = {}
    gripper: dict[str, float] = {}
    for arm_name, spec in profile.arms.items():
        a0, a1 = spec.action
        for name, val in zip(spec.joints, qpos[a0:a1], strict=True):
            joints[name] = float(val)
        gripper[_ARM_TO_GRIP_ALIAS[arm_name]] = float(qpos[spec.gripper_index])
    return {"joints": joints, "gripper": gripper}


def _closing_arms(qpos: list[float], profile: EmbodimentProfile) -> list[Arm]:
    return [a for a, s in profile.arms.items() if qpos[s.gripper_index] < s.gripper.open]


def _openings(state: RobotState, arms: list[Arm]) -> NDArray[np.float64]:
    return np.array([state.arms[a].gripper for a in arms], dtype=np.float64)


class RoboTwinPortClient:
    """Synchronous HTTP client for one running Steward ``robotwin_port.py`` episode."""

    def __init__(
        self,
        port_url: str,
        profile: EmbodimentProfile,
        *,
        instruction: str | None = None,
        step_limit: int | None = None,
        timeout_s: float = 120.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.port_url = port_url.rstrip("/")
        self.profile = profile
        self.instruction = instruction
        self.step_limit = step_limit
        self.steps_taken = 0
        self.episode_ended = False
        self._client = httpx.Client(
            base_url=self.port_url,
            timeout=timeout_s,
            trust_env=False,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> RoboTwinPortClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def identity(self) -> dict[str, Any]:
        resp = self._client.get("/identity")
        resp.raise_for_status()
        return resp.json()

    def proprioception(self) -> RobotState:
        resp = self._client.get("/sensors/proprioception")
        resp.raise_for_status()
        return build_robot_state(
            resp.json(),
            self.profile,
            step=self.steps_taken,
            step_limit=self.step_limit,
        )

    def observe(self, cameras: list[str] | None = None) -> PortObservation:
        """Fetch sensor calibration, RGB-D frames for all cameras, and proprioception."""
        cam_list = list(cameras) if cameras is not None else list(self.profile.cameras)
        sensors_resp = self._client.get("/sensors")
        sensors_resp.raise_for_status()
        sensors = sensors_resp.json()
        cam_meta = {c["id"]: c for c in sensors["cameras"]}

        frames: dict[str, Frame] = {}
        for cid in cam_list:
            if cid not in cam_meta:
                raise KeyError(f"camera {cid!r} missing from /sensors ({sorted(cam_meta)})")
            meta = cam_meta[cid]
            rgbd_resp = self._client.get("/sensors/rgbd", params={"camera": cid})
            rgbd_resp.raise_for_status()
            with np.load(io.BytesIO(rgbd_resp.content)) as npz:
                rgb = np.ascontiguousarray(npz["rgb"])
                depth = depth_mm_to_m(npz["depth"])
            frames[cid] = Frame(
                K=np.asarray(meta["intrinsic_cv"], dtype=np.float64),
                cam2world=extrinsic_to_cam2world(meta["extrinsic_cv"]),
                rgb=rgb,
                depth=depth,
            )

        robot = build_robot_state(
            sensors,
            self.profile,
            step=self.steps_taken,
            step_limit=self.step_limit,
        )
        return PortObservation(frames=frames, robot=robot, instruction=self.instruction)

    def execute_batch(
        self,
        batch: ActionBatch,
        *,
        stop: Callable[[], bool] | None = None,
    ) -> ExecuteResult:
        """Execute ``batch`` against Steward's ``POST /command`` endpoint one step at a time.

        Mirrors ``roboscript_robotwin.sim.shim.run_batch`` without touching RoboTwin internals:
        - Stops immediately when Steward reports ``{"ok": false}`` (episode ended by RoboTwin's
          official success latch or ``step_lim``).
        - Handles ``until_gripper_stable`` repeats by monitoring finger opening changes.
        """
        states: list[StepState] = []

        def _make(
            stopped: Literal["completed", "success", "step_limit", "error"],
            error: str | None = None,
        ) -> ExecuteResult:
            return ExecuteResult(
                batch_id=batch.batch_id,
                states=states,
                executed=len(states),
                stopped=stopped,
                error=error,
            )

        if self.episode_ended:
            return _make("step_limit")

        for index, step in enumerate(batch.steps):
            watched = _closing_arms(step.qpos, self.profile)
            max_tries = 1 + (step.max_repeats if step.until_gripper_stable else 0)
            payload = qpos_to_command(step.qpos, self.profile)

            for _ in range(max_tries):
                if stop is not None and stop():
                    return _make("error", "episode driver is shutting down")
                if self.step_limit is not None and self.steps_taken >= self.step_limit:
                    self.episode_ended = True
                    return _make("step_limit")

                previous = states[-1].robot if states else self.proprioception()
                try:
                    resp = self._client.post("/command", json=payload)
                    resp.raise_for_status()
                    body = resp.json()
                except Exception as exc:  # noqa: BLE001
                    log.exception("POST /command failed (batch %s, step %d)", batch.batch_id, index)
                    return _make("error", f"robotwin_port /command failed: {type(exc).__name__}: {exc}")

                if not body.get("ok", False):
                    self.episode_ended = True
                    # Do not peek at eval.json success from inside the agent loop: report
                    # step_limit so the driver checks the official evaluator channel at episode end.
                    return _make("step_limit")

                self.steps_taken += 1
                try:
                    state = self.proprioception()
                except Exception as exc:  # noqa: BLE001
                    log.exception("GET /sensors/proprioception failed after /command")
                    return _make("error", f"robotwin_port proprioception failed: {type(exc).__name__}: {exc}")

                states.append(StepState(index=index, robot=state))
                moved = np.abs(_openings(state, watched) - _openings(previous, watched))
                if np.max(moved, initial=0.0) < 1e-4:
                    break

        return _make("completed")
