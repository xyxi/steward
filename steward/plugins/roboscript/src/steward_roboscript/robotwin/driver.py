"""Single-episode driver connecting Steward's ``robotwin_port.py`` to RoboScript's Agent Host.

Lifecycle:
  1. Launch ``steward/benchmarks/robot_ports/robotwin_port.py`` for ``(task, key)``.
  2. Read ONLY episode prompt metadata (``instruction``, ``step_lim``, ``seed``) from the
     initial ``eval.json`` line written at startup (never exposing ``success`` to the agent).
  3. Drive RoboScript's ``AgentHost`` RPC (``reset`` -> loop{``observe``/``submit``/``poll``/
     ``execute_batch``/``report``} -> ``end``) strictly via Steward's HTTP robot-port endpoints.
  4. Stop ``robotwin_port.py``, read the final official ``eval.json`` verdict, report it to
     ``AgentHost.end()``, clean up transient episode blobs, and write ``episode_result.json``.
"""

from __future__ import annotations

import argparse
import functools
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import anyio
import httpx
from pydantic import SecretStr

from roboscript import rpc
from roboscript.blobs import LocalBlobStore
from roboscript.contracts.host import INFRA_ENDS, AgentHost, OfficialOutcome
from roboscript.contracts.ids import ManifestId, TaskName
from roboscript.settings import read_secret
from roboscript_robotwin.benchmark import ROBOTWIN
from roboscript_robotwin.frames import observation as build_observation

from .port_client import RoboTwinPortClient

log = logging.getLogger(__name__)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _read_eval_json(eval_path: Path) -> dict[str, Any]:
    """Read the latest JSON record from ``robotwin_port.py``'s ``eval.json``."""
    if not eval_path.exists():
        return {}
    text = eval_path.read_text(encoding="utf-8").strip()
    if not text:
        return {}
    # eval.json may be a single JSON object (rewritten in place) or JSONL
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line:
                return json.loads(line)
    return {}


def _terminate_proc_group(proc: subprocess.Popen[Any], grace_s: float = 5.0) -> None:
    if proc.poll() is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.2)
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=3.0)
    except subprocess.TimeoutExpired:
        pass


def _wait_port_ready(
    proc: subprocess.Popen[Any],
    port_url: str,
    port_log: Path,
    timeout_s: float,
) -> None:
    deadline = time.monotonic() + timeout_s
    with httpx.Client(base_url=port_url, timeout=5.0, trust_env=False) as client:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                tail = ""
                if port_log.exists():
                    tail = "\n".join(port_log.read_text(encoding="utf-8", errors="replace").splitlines()[-30:])
                raise RuntimeError(
                    f"robotwin_port.py exited with code {proc.returncode} before becoming ready.\n{tail}"
                )
            try:
                resp = client.get("/identity")
                if resp.status_code == 200:
                    return
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.5)
    raise TimeoutError(f"robotwin_port.py at {port_url} did not become ready within {timeout_s}s")


def _collect_blob_refs(obs: Any) -> list[str]:
    refs: list[str] = []
    for cam in getattr(obs, "cameras", {}).values():
        for attr in ("rgb", "depth"):
            ref = getattr(cam, attr, None)
            if ref is not None and getattr(ref, "sha256", None):
                refs.append(ref.sha256)
    return refs


def _cleanup_blobs(blob_dir: Path, hashes: list[str]) -> None:
    for h in hashes:
        for candidate in (blob_dir / h, blob_dir / h[:2] / h):
            try:
                if candidate.is_file():
                    candidate.unlink()
            except OSError:
                pass


async def run_episode(
    *,
    task: str,
    key: int,
    out_dir: Path,
    robotwin_port_script: Path,
    sim_python: Path,
    robotwin_root: Path,
    body_yaml: Path,
    host_url: str,
    host_token: SecretStr,
    manifest_id: str,
    blob_dir: Path,
    gpu: int,
    task_config: str = "demo_clean",
    instruction_type: str = "unseen",
    seeds_spec: str = "check",
    seed_group: int = 0,
    seed_recheck: str = "auto",
    renderer: str = "native",
    port_ready_timeout_s: float = 420.0,
    wall_timeout_s: float = 900.0,
    poll_interval_s: float = 0.25,
    rpc_timeout_s: float = 60.0,
    cleanup_episode_blobs: bool = True,
) -> dict[str, Any]:
    """Run one official Steward RoboTwin episode driven by RoboScript Agent Host."""
    out_dir.mkdir(parents=True, exist_ok=True)
    port_log = out_dir / "port.log"
    eval_json_path = out_dir / "eval.json"
    port = _free_port()
    port_url = f"http://127.0.0.1:{port}"
    slot = f"{task}.{task_config}.k{key}.{int(time.time() * 1000) % 100000}"

    env = os.environ.copy()
    env.update(
        {
            "PYTHONUNBUFFERED": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "CUDA_VISIBLE_DEVICES": str(gpu),
            "OMP_NUM_THREADS": "4",
            "OPENBLAS_NUM_THREADS": "4",
            "MKL_NUM_THREADS": "4",
            "RT_ROBOTWIN_ROOT": str(robotwin_root),
            "RT_BODY_YAML": str(body_yaml),
            "STEWARD_PROFILE_PATH": str(body_yaml),
            "RT_TASK_CONFIG": task_config,
            "RT_INSTRUCTION_TYPE": instruction_type,
            "RT_SEEDS": seeds_spec,
            "RT_SEED_GROUP": str(seed_group),
            "RT_SEED_RECHECK": seed_recheck,
            "RT_FRAMES": "0",
            "STEWARD_BENCH_RENDERER": renderer,
        }
    )

    cmd = [
        str(sim_python),
        "-u",
        str(robotwin_port_script),
        "--task",
        task,
        "--key",
        str(key),
        "--port",
        str(port),
        "--out",
        str(out_dir),
    ]

    t_start = time.monotonic()
    log_fp = port_log.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        cmd,
        cwd=str(robotwin_port_script.parent),
        env=env,
        stdout=log_fp,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )

    blobs = LocalBlobStore(blob_dir)
    created_blobs: list[str] = []
    profile = ROBOTWIN.profile()
    reset_ok = False
    failed_calls = 0
    done_reason: str | None = None
    infra_error: str | None = None
    turns = 0
    batches = 0

    host: Any = None
    try:
        await anyio.to_thread.run_sync(_wait_port_ready, proc, port_url, port_log, port_ready_timeout_s)
        init_eval = _read_eval_json(eval_json_path)
        instruction = init_eval.get("instruction")
        step_lim = init_eval.get("step_lim")
        seed = init_eval.get("seed")
        setup_s = init_eval.get("setup_s")

        log.info(
            "[%s k=%d gpu=%d] port up (seed=%s, step_lim=%s, setup=%.1fs)",
            task,
            key,
            gpu,
            seed,
            step_lim,
            float(setup_s or 0.0),
        )

        host = rpc.client(
            AgentHost,  # type: ignore[type-abstract]
            host_url,
            token=host_token,
            timeout=rpc_timeout_s,
        )
        await host.reset(slot, TaskName(task), ManifestId(manifest_id))
        reset_ok = True

        deadline = time.monotonic() + wall_timeout_s
        with RoboTwinPortClient(
            port_url,
            profile,
            instruction=instruction,
            step_limit=step_lim,
            timeout_s=120.0,
        ) as port_client:
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    infra_error = f"robotwin_port exited mid-episode (code {proc.returncode})"
                    failed_calls += 1
                    break

                turns += 1
                obs_pack = await anyio.to_thread.run_sync(port_client.observe)
                encode = functools.partial(
                    build_observation,
                    obs_pack.frames,
                    obs_pack.robot,
                    obs_pack.instruction,
                    blobs,
                )
                observation = await anyio.to_thread.run_sync(encode)
                created_blobs.extend(_collect_blob_refs(observation))

                await host.submit(slot, observation)

                poll_res = await host.poll(slot)
                while poll_res.status == "pending":
                    if time.monotonic() >= deadline:
                        done_reason = "wall_timeout"
                        break
                    if proc.poll() is not None:
                        infra_error = f"robotwin_port exited while polling (code {proc.returncode})"
                        failed_calls += 1
                        break
                    await anyio.sleep(poll_interval_s)
                    poll_res = await host.poll(slot)

                if done_reason or infra_error:
                    break

                if poll_res.status == "batch":
                    if poll_res.batch is None:
                        infra_error = "AgentHost returned status='batch' with batch=None"
                        failed_calls += 1
                        break
                    batches += 1
                    exec_res = await anyio.to_thread.run_sync(port_client.execute_batch, poll_res.batch)
                    await host.report(slot, exec_res)
                    if exec_res.stopped == "error":
                        infra_error = exec_res.error or "execute_batch error"
                        failed_calls += 1
                        break
                    if port_client.episode_ended:
                        done_reason = "episode_ended"
                        break
                elif poll_res.status == "done":
                    done_reason = poll_res.reason or "done"
                    if done_reason in INFRA_ENDS or done_reason.startswith("config_error"):
                        infra_error = f"agent_host infra end: {done_reason}"
                        failed_calls += 1
                    break
                else:
                    infra_error = f"unexpected poll status: {poll_res.status!r}"
                    failed_calls += 1
                    break
            else:
                done_reason = "wall_timeout"

    except Exception as exc:  # noqa: BLE001
        log.exception("[%s k=%d gpu=%d] driver error", task, key, gpu)
        infra_error = f"{type(exc).__name__}: {exc}"
        failed_calls += 1
    finally:
        _terminate_proc_group(proc)
        log_fp.close()

    final_eval = _read_eval_json(eval_json_path)
    success = bool(final_eval.get("success", False))
    taken = int(final_eval.get("take_action_cnt", 0))
    step_lim_final = final_eval.get("step_lim")
    official_comparable = bool(final_eval.get("official_comparable", False))

    # A latched official success stands even if cleanup/late-turn infra occurred.
    is_infra_loss = bool(infra_error) and not success

    if host is not None:
        try:
            if reset_ok:
                outcome = OfficialOutcome(
                    success=success,
                    steps=taken,
                    step_limit=step_lim_final,
                    failed_calls=failed_calls,
                )
                await host.end(slot, outcome)
        except Exception as exc:  # noqa: BLE001
            log.warning("[%s k=%d] host.end failed: %s", task, key, exc)
        finally:
            try:
                await rpc.aclose(host)
            except Exception:  # noqa: BLE001
                pass

    if cleanup_episode_blobs and created_blobs:
        _cleanup_blobs(blob_dir, created_blobs)

    wall_s = round(time.monotonic() - t_start, 2)
    result: dict[str, Any] = {
        "benchmark": "robotwin2",
        "chain": "steward_robotwin_port",
        "task": task,
        "key": key,
        "seed": final_eval.get("seed"),
        "task_config": task_config,
        "instruction_type": instruction_type,
        "instruction": final_eval.get("instruction"),
        "success": success,
        "take_action_cnt": taken,
        "step_lim": step_lim_final,
        "n_commands": final_eval.get("n_commands", 0),
        "n_refused": final_eval.get("n_refused", 0),
        "official_comparable": official_comparable,
        "turns": turns,
        "batches": batches,
        "done_reason": done_reason,
        "infra_error": infra_error,
        "infra_loss": is_infra_loss,
        "gpu": gpu,
        "setup_s": final_eval.get("setup_s"),
        "wall_s": wall_s,
        "slot": slot,
        "out_dir": str(out_dir),
    }
    tmp_path = out_dir / "episode_result.json.tmp"
    final_path = out_dir / "episode_result.json"
    tmp_path.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp_path.replace(final_path)
    return result


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Run one Steward robotwin_port episode via RoboScript AgentHost")
    p.add_argument("--task", required=True)
    p.add_argument("--key", type=int, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--robotwin-port-script", type=Path, required=True)
    p.add_argument("--sim-python", type=Path, required=True)
    p.add_argument("--robotwin-root", type=Path, required=True)
    p.add_argument("--body-yaml", type=Path, required=True)
    p.add_argument("--host-url", required=True)
    p.add_argument("--host-token-file", type=Path, required=True)
    p.add_argument("--manifest-id", required=True)
    p.add_argument("--blob-dir", type=Path, required=True)
    p.add_argument("--gpu", type=int, default=0)
    p.add_argument("--task-config", default="demo_clean")
    p.add_argument("--instruction-type", default="unseen")
    p.add_argument("--seeds-spec", default="check")
    p.add_argument("--seed-group", type=int, default=0)
    p.add_argument("--seed-recheck", default="auto")
    p.add_argument("--renderer", default="native")
    p.add_argument("--port-ready-timeout", type=float, default=300.0)
    p.add_argument("--wall-timeout", type=float, default=900.0)
    p.add_argument("--keep-blobs", action="store_true")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    args = _parse_args(argv)
    token = read_secret(args.host_token_file)
    res = anyio.run(
        functools.partial(
            run_episode,
            task=args.task,
            key=args.key,
            out_dir=args.out,
            robotwin_port_script=args.robotwin_port_script,
            sim_python=args.sim_python,
            robotwin_root=args.robotwin_root,
            body_yaml=args.body_yaml,
            host_url=args.host_url,
            host_token=token,
            manifest_id=args.manifest_id,
            blob_dir=args.blob_dir,
            gpu=args.gpu,
            task_config=args.task_config,
            instruction_type=args.instruction_type,
            seeds_spec=args.seeds_spec,
            seed_group=args.seed_group,
            seed_recheck=args.seed_recheck,
            renderer=args.renderer,
            port_ready_timeout_s=args.port_ready_timeout,
            wall_timeout_s=args.wall_timeout,
            cleanup_episode_blobs=not args.keep_blobs,
        )
    )
    print(json.dumps(res, ensure_ascii=False))
    return 0 if not res["infra_loss"] else 2


if __name__ == "__main__":
    sys.exit(main())
