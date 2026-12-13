"""Multi-GPU RoboTwin 2.0 evaluation orchestrator over Steward's ``robotwin_port.py``.

Starts and supervises per-GPU RoboScript services (1 central Aliyun DeepSeek gateway +
1 cuRobo motion service, 1 GroundingDINO+SAM3 vision service, and 1 WICL AgentHost per GPU),
optionally pre-walks official RoboTwin seed lists, and runs all ``tasks x episodes`` jobs with
GPU VRAM guards (staying below 46.5 GiB/GPU), resume support, and live Markdown/JSON reporting.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import logging
import os
import secrets
import signal
import socket
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import httpx
import yaml

log = logging.getLogger(__name__)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _gpu_used_mib() -> dict[int, int]:
    try:
        out = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=index,memory.used",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            timeout=10,
        )
    except Exception:  # noqa: BLE001
        return {}
    res: dict[int, int] = {}
    for line in out.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            res[int(parts[0])] = int(parts[1])
    return res


def _stop_group(proc: subprocess.Popen[Any], grace_s: float = 8.0) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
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


def _wait_readyz(url: str, proc: subprocess.Popen[Any], log_path: Path, name: str, timeout_s: float) -> None:
    t0 = time.monotonic()
    deadline = t0 + timeout_s
    last_beat = t0
    with httpx.Client(timeout=5.0, trust_env=False) as client:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                tail = ""
                if log_path.exists():
                    tail = "\n".join(log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-40:])
                raise RuntimeError(f"service {name} exited early (code {proc.returncode}):\n{tail}")
            try:
                r = client.get(f"{url.rstrip('/')}/readyz")
                if r.status_code == 200:
                    return
            except Exception:  # noqa: BLE001
                pass
            now = time.monotonic()
            if now - last_beat >= 30.0:
                log.info("Waiting for %s at %s (%.0fs elapsed)...", name, url, now - t0)
                last_beat = now
            time.sleep(1.0)
    raise TimeoutError(f"service {name} at {url} did not become ready within {timeout_s}s")


def _write_yaml(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")


def _build_gateway_config(
    *,
    port: int,
    model_id: str,
    max_inflight: int,
    min_inflight: int,
    reasoning_effort: str,
) -> dict[str, Any]:
    return {
        "schema": "rs-gateway/v1",
        "listen": f"127.0.0.1:{port}",
        "endpoints": {
            "primary": {
                "url_env": "RS_GW_EP1_URL",
                "key_env": "RS_GW_EP1_KEY",
                "protocols": ["responses", "chat"],
                "stream_only": False,
                "tool_output_images": True,
            }
        },
        "models": {
            model_id: {
                "deployments": [
                    {
                        "endpoint": "primary",
                        "upstream": model_id,
                        "max_inflight": max_inflight,
                        "min_inflight": min_inflight,
                    }
                ],
                "default_reasoning_effort": reasoning_effort,
            }
        },
        "aliases": {
            "brain-default": model_id,
            "reviser": model_id,
            "grounder": model_id,
        },
        "policy": "default",
        "queue_timeout_s": 600,
        "pin_wait_s": 30,
        "stats_window_s": 300,
        "cooldown_s": 2,
        "retry_after_cap_s": 15,
        "aimd_cut": "failure_share",
        "aimd_cut_failure_share": 0.334,
        "aimd_cut_min_calls": 8,
        "aimd_cut_window_s": 60,
        "aimd_increase_after": 2,
        "aimd_recover_s": 15,
        "aimd_recover_factor": 2,
        "health_min_calls": 999999,
        "health_failure_rate": 0.99,
        "health_cooldown_max_s": 5,
        "first_byte_timeout_s": 360,
        "connect_timeout_s": 30,
    }


def _build_motion_config(embodiment_yaml: Path) -> dict[str, Any]:
    return {
        "embodiment": str(embodiment_yaml),
        "assets_root": None,
        "device": "cuda:0",
        "batch_size": 10,
        "warmup": True,
        "planner_profile": {
            "table": {"size": [0.7, 2.0, 0.04], "top_z": 0.74},
            "yaw_rad": {"left": -0.02, "right": -0.01},
        },
        "arms": {"left": {}, "right": {}},
    }


def _build_vision_config(
    *,
    hf_cache_dir: Path,
    sam3_dir: Path,
    gdino_model: str = "IDEA-Research/grounding-dino-base",
    gdino_revision: str = "12bdfa3120f3e7ec7b434d90674b3396eccf88eb",
    max_pending: int = 12,
) -> dict[str, Any]:
    return {
        "blob_dir": None,
        "cache_dir": str(hf_cache_dir),
        "hf_endpoint": None,
        "offline": True,
        "cpu_threads": 4,
        "max_pending": max_pending,
        "grounding_dino": {
            "model": gdino_model,
            "revision": gdino_revision,
        },
        "sam3": {
            "model": str(sam3_dir),
            "revision": None,
        },
        "warmup": True,
    }


def _build_agent_host_config(
    *,
    port: int,
    manifest_path: Path,
    memory_store_root: Path,
    recipe_dir: Path,
    embodiment_yaml: Path,
    records_dir: Path,
    blob_dir: Path,
    motion_url: str,
    vision_url: str,
    model_id: str,
    reasoning_effort: str,
    memory_access: str,
    table_top_z: float,
) -> dict[str, Any]:
    table = {"xy_box": [-0.62, 0.62, -0.37, 0.37], "z_range": [0.60, 0.80]}
    pipeline = {
        "anchor": "head_camera",
        "scene_words": "tabletop",
        "anchor_words": "a robot's head camera",
        "camera_words": {
            "left_camera": "a camera on the robot's left wrist",
            "right_camera": "a camera on the robot's right wrist",
        },
        "table": table,
    }
    scene_cfg = {
        "planner": motion_url,
        "vision": vision_url,
        "pipeline": pipeline,
    }
    return {
        "manifest": str(manifest_path),
        "memory": {"name": "file", "options": {"root": str(memory_store_root)}},
        "memory_access": memory_access,
        "memory_library": {"index": None, "exclude": [], "exclude_own": False},
        "blob_dir": str(blob_dir),
        "port": port,
        "method": "wicl",
        "recipe": str(recipe_dir),
        "episodes": {
            "records": str(records_dir),
            "embodiment": str(embodiment_yaml),
            "guards": {"wall_clock_s_per_step": 10.0, "model_calls_per_step": 4.0},
            "max_format_errors": 3,
            "rules": None,
            "toolsets": None,
            "bridge": {"observe_timeout_s": 90, "report_timeout_s": 300},
        },
        "toolsets": [
            {"name": "sensing", "config": {}},
            {
                "name": "manipulation",
                "config": {
                    "planner": {"url": motion_url},
                    "table_top_z": table_top_z,
                    "table_perception": {"anchor": "head_camera", "table": table},
                },
                "skillsets": ["robotwin"],
            },
            {"name": "perception", "config": scene_cfg, "skillsets": ["robotwin"]},
            {"name": "geometry", "config": scene_cfg},
            {"name": "worldstate", "config": scene_cfg},
            {"name": "done", "config": scene_cfg},
        ],
        "hub": {},
        "brain": {
            "name": "responses",
            "config": {
                "model": "brain-default",
                "reasoning_effort": reasoning_effort,
                "context": {
                    "windows": {
                        "brain-default": 1000000,
                        "reviser": 1000000,
                        model_id: 1000000,
                        "gpt-6.1-sol": 1000000,
                    }
                },
            },
        },
        "identify": {"attempts": 3, "backoff_s": 2.0},
    }


def _seed_walk_script() -> str:
    return (
        "import json, os, sys; from pathlib import Path\n"
        "port_dir, task, n_ep, task_cfg, seed_group, out_json = sys.argv[1:7]\n"
        "os.chdir(os.environ['RT_ROBOTWIN_ROOT'])\n"
        "sys.path.insert(0, port_dir)\n"
        "import robotwin_port as rp\n"
        "rp._install_expert_planner_stub(os.environ['RT_ROBOTWIN_ROOT'])\n"
        "args = rp._load_task_args(task, task_cfg)\n"
        "env, walk = rp._walk_official_seeds(task, args, int(n_ep), int(seed_group))\n"
        "payload = {'procedure': rp.OFFICIAL_EVAL_SCRIPT, 'task': task, 'task_config': task_cfg, "
        "'seed_group': int(seed_group), **walk}\n"
        "Path(out_json).parent.mkdir(parents=True, exist_ok=True)\n"
        "tmp = Path(out_json + '.tmp')\n"
        "tmp.write_text(json.dumps(payload, indent=2) + '\\n', encoding='utf-8')\n"
        "tmp.replace(Path(out_json))\n"
        "print(f'OK {task}: {walk[\"seeds\"]}', flush=True)\n"
    )


async def _prepare_seed_lists(
    *,
    tasks: list[str],
    episodes: int,
    task_config: str,
    seed_group: int,
    seeds_dir: Path,
    sim_python: Path,
    robotwin_port_script: Path,
    robotwin_root: Path,
    gpus: list[int],
    concurrency: int,
) -> dict[str, Path]:
    seeds_dir.mkdir(parents=True, exist_ok=True)
    needed: list[str] = []
    paths: dict[str, Path] = {}
    for t in tasks:
        p = seeds_dir / f"{t}.{task_config}.g{seed_group}.n{episodes}.json"
        paths[t] = p
        if not p.exists():
            needed.append(t)
    if not needed:
        log.info("All %d official seed lists already cached in %s", len(tasks), seeds_dir)
        return paths

    log.info("Pre-walking official RoboTwin seeds for %d tasks (n=%d) with concurrency=%d", len(needed), episodes, concurrency)
    sem = asyncio.Semaphore(concurrency)
    code = _seed_walk_script()

    async def _one(idx: int, task: str) -> None:
        gpu = gpus[idx % len(gpus)]
        out_file = paths[task]
        log_file = seeds_dir / f"{task}.walk.log"
        async with sem:
            env = os.environ.copy()
            env.update(
                {
                    "CUDA_VISIBLE_DEVICES": str(gpu),
                    "RT_ROBOTWIN_ROOT": str(robotwin_root),
                    "OMP_NUM_THREADS": "4",
                    "OPENBLAS_NUM_THREADS": "4",
                    "MKL_NUM_THREADS": "4",
                    "PYTHONUNBUFFERED": "1",
                }
            )
            proc = await asyncio.create_subprocess_exec(
                str(sim_python),
                "-c",
                code,
                str(robotwin_port_script.parent),
                task,
                str(episodes),
                task_config,
                str(seed_group),
                str(out_file),
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            stdout, _ = await proc.communicate()
            log_file.write_bytes(stdout or b"")
            if proc.returncode != 0 or not out_file.exists():
                tail = (stdout or b"").decode("utf-8", errors="replace")[-600:]
                log.error("Seed walk failed for %s (rc=%s): %s", task, proc.returncode, tail)
            else:
                log.info("Seed walk done: %s", (stdout or b"").decode("utf-8", errors="replace").strip().splitlines()[-1])

    await asyncio.gather(*(_one(i, t) for i, t in enumerate(needed)))
    return paths


def _load_paper_index(manifest_path: Path) -> dict[str, Any]:
    idx_path = manifest_path.parent / "index.json"
    if not idx_path.exists():
        return {}
    try:
        return json.loads(idx_path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _task_complexity(task: str, paper_index: dict[str, Any]) -> tuple[int, int, str]:
    info = paper_index.get(task, {})
    mem = info.get("memory", {}) if isinstance(info, dict) else {}
    return (int(mem.get("workflow_steps", 0)), int(mem.get("params", 0)), task)


def _write_summary(
    *,
    out_dir: Path,
    tasks: list[str],
    episodes: int,
    model_id: str,
    task_config: str,
    memory_access: str,
    paper_index: dict[str, Any],
) -> dict[str, Any]:
    per_task: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for task in tasks:
        for key in range(episodes):
            ep_file = out_dir / "episodes" / task / f"k{key}" / "episode_result.json"
            if ep_file.exists():
                try:
                    rec = json.loads(ep_file.read_text(encoding="utf-8"))
                    per_task[task].append(rec)
                except Exception:  # noqa: BLE001
                    pass

    total_done = 0
    total_ok = 0
    total_infra = 0
    paper_weighted_ok = 0.0
    paper_weighted_den = 0
    task_rows: list[dict[str, Any]] = []
    for task in tasks:
        recs = [r for r in per_task.get(task, []) if not r.get("infra_loss")]
        infra = sum(1 for r in per_task.get(task, []) if r.get("infra_loss"))
        ok = sum(1 for r in recs if r.get("success"))
        done = len(recs)
        total_done += done
        total_ok += ok
        total_infra += infra
        p_info = paper_index.get(task, {})
        p_eval = p_info.get("eval_paper_10ep", {}) if isinstance(p_info, dict) else {}
        p_key = "clean" if "clean" in task_config else "randomized"
        p_str = p_eval.get(p_key, "-")
        p_rate = None
        if isinstance(p_str, str) and "/" in p_str:
            try:
                pn, pd = p_str.split("/")
                p_rate = int(pn) / int(pd)
                if done > 0:
                    paper_weighted_ok += p_rate * done
                    paper_weighted_den += done
            except Exception:  # noqa: BLE001
                pass
        wf_steps = int(p_info.get("memory", {}).get("workflow_steps", 0)) if isinstance(p_info, dict) else 0
        task_rows.append(
            {
                "task": task,
                "workflow_steps": wf_steps,
                "successes": ok,
                "done": done,
                "target": episodes,
                "infra_losses": infra,
                "rate": (ok / done) if done else None,
                "paper_10ep": p_str,
                "paper_rate": p_rate,
            }
        )

    summary = {
        "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "benchmark": "robotwin2",
        "chain": "steward_robotwin_port",
        "model": model_id,
        "task_config": task_config,
        "memory_access": memory_access,
        "tasks_total": len(tasks),
        "episodes_per_task": episodes,
        "episodes_target": len(tasks) * episodes,
        "episodes_done": total_done,
        "episodes_success": total_ok,
        "episodes_infra_loss": total_infra,
        "mean_success_rate": (total_ok / total_done) if total_done else 0.0,
        "paper_weighted_rate_on_done": (paper_weighted_ok / paper_weighted_den) if paper_weighted_den else None,
        "tasks": task_rows,
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # Markdown report
    paper_cmp = (
        f" | Paper `gpt-6.1-sol` on same slice: **{100.0 * summary['paper_weighted_rate_on_done']:.2f}%**"
        if summary["paper_weighted_rate_on_done"] is not None
        else ""
    )
    lines = [
        f"# Steward RoboTwin 2.0 Evaluation Report (`{model_id}`, `{task_config}`, `{memory_access}`)",
        "",
        f"- Updated: `{summary['updated_at']}`",
        f"- Progress: **{total_done}/{len(tasks) * episodes}** valid episodes (**{total_ok} PASS**, "
        f"**{100.0 * summary['mean_success_rate']:.2f}%**){paper_cmp}, infra losses: {total_infra}",
        "",
        "| Task | Steps | Pass | Done | Rate | Paper (10 ep) | Infra |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for r in task_rows:
        rate_str = f"{100.0 * r['rate']:.0f}%" if r["rate"] is not None else "-"
        lines.append(
            f"| `{r['task']}` | {r['workflow_steps']} | {r['successes']} | {r['done']}/{r['target']} | "
            f"{rate_str} | {r['paper_10ep']} | {r['infra_losses']} |"
        )
    (out_dir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return summary


async def run_suite(args: argparse.Namespace) -> int:
    out_dir: Path = args.out.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    cfg_dir = out_dir / "configs"
    log_dir = out_dir / "service_logs"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)

    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    manifest_id = manifest.get("id") or manifest["manifest_id"]
    paper_index = _load_paper_index(args.manifest)
    all_tasks = list(manifest["tasks"].keys())
    if args.tasks:
        wanted = [t.strip() for t in args.tasks.split(",") if t.strip()]
        unknown = [t for t in wanted if t not in manifest["tasks"]]
        if unknown:
            raise ValueError(f"Unknown tasks: {unknown}")
        tasks = wanted
    else:
        tasks = all_tasks

    gpus = [int(g.strip()) for g in args.gpus.split(",") if g.strip()]
    gw_token = secrets.token_hex(24)
    gw_admin_token = secrets.token_hex(24)
    host_token = secrets.token_hex(24)
    host_token_file = cfg_dir / "host.token"
    host_token_file.write_text(host_token + "\n", encoding="utf-8")
    os.chmod(host_token_file, 0o600)

    # .env.api for gateway (kept 0600 inside out_dir/configs, never committed)
    env_api_file = cfg_dir / ".env.api"
    env_api_file.write_text(
        f"RS_GW_EP1_URL={args.api_base_url}\nRS_GW_EP1_KEY={args.api_key}\n",
        encoding="utf-8",
    )
    os.chmod(env_api_file, 0o600)

    gw_port = _free_port()
    gw_url = f"http://127.0.0.1:{gw_port}"
    gw_cfg_path = cfg_dir / "gateway.yaml"
    _write_yaml(
        gw_cfg_path,
        _build_gateway_config(
            port=gw_port,
            model_id=args.model,
            max_inflight=args.gateway_max_inflight,
            min_inflight=max(4, args.gateway_max_inflight // 4),
            reasoning_effort=args.reasoning_effort,
        ),
    )

    embodiment_yaml = args.roboscript_root / "packages/benchmarks/robotwin/src/roboscript_robotwin/embodiments/aloha_agilex.yaml"
    recipe_dir = args.roboscript_root / "recipes/wicl"
    motion_cfg_path = cfg_dir / "motion.yaml"
    _write_yaml(motion_cfg_path, _build_motion_config(embodiment_yaml))
    vision_cfg_path = cfg_dir / "vision.yaml"
    _write_yaml(
        vision_cfg_path,
        _build_vision_config(
            hf_cache_dir=args.hf_cache_dir,
            sam3_dir=args.sam3_dir,
            max_pending=max(8, args.workers_per_gpu * 2),
        ),
    )

    sim_pythonpath = os.pathsep.join(
        [
            str(args.roboscript_root / "packages/core/src"),
            str(args.roboscript_root / "packages/benchmarks/robotwin/src"),
            str(args.roboscript_root / "packages/methods/src"),
        ]
    )
    vision_pythonpath = os.pathsep.join(
        [
            str(args.roboscript_root / "packages/core/src"),
            str(args.roboscript_root / "packages/vision/src"),
        ]
    )
    agent_pythonpath = os.pathsep.join(
        [
            str(args.plugin_src),
            str(args.roboscript_root / "packages/core/src"),
            str(args.roboscript_root / "packages/benchmarks/robotwin/src"),
            str(args.roboscript_root / "packages/methods/src"),
        ]
    )

    # Pre-walk official seeds before occupying GPUs with vision+motion (avoids unnecessary VRAM)
    seed_paths: dict[str, Path] = {}
    if args.prepare_seeds:
        seed_paths = await _prepare_seed_lists(
            tasks=tasks,
            episodes=args.episodes,
            task_config=args.task_config,
            seed_group=args.seed_group,
            seeds_dir=args.seeds_dir,
            sim_python=args.sim_python,
            robotwin_port_script=args.robotwin_port_script,
            robotwin_root=args.robotwin_root,
            gpus=gpus,
            concurrency=min(len(tasks), max(len(gpus) * 2, 16)),
        )

    procs: list[tuple[str, subprocess.Popen[Any], Any]] = []
    gpu_host_urls: dict[int, str] = {}
    gpu_blob_dirs: dict[int, Path] = {}

    def _spawn(name: str, cmd: list[str], env: dict[str, str], cwd: Path) -> tuple[subprocess.Popen[Any], Path]:
        lp = log_dir / f"{name}.log"
        fp = lp.open("w", encoding="utf-8")
        p = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=env,
            stdout=fp,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        procs.append((name, p, fp))
        return p, lp

    try:
        # 1. Start central gateway
        gw_env = os.environ.copy()
        gw_env.update(
            {
                "PYTHONUNBUFFERED": "1",
                "PYTHONPATH": agent_pythonpath,
                "RS_GATEWAY_TOKEN": gw_token,
                "RS_GATEWAY_ADMIN_TOKEN": gw_admin_token,
                "RS_ENV_API_FILE": str(env_api_file),
                "RS_REPO_ROOT": str(args.roboscript_root),
            }
        )
        gw_proc, gw_log = _spawn(
            "gateway",
            [str(args.agent_python), "-u", "-m", "roboscript.gateway", "--config", str(gw_cfg_path)],
            gw_env,
            args.roboscript_root,
        )
        _wait_readyz(gw_url, gw_proc, gw_log, "gateway", timeout_s=60.0)
        log.info("Gateway ready at %s (model=%s)", gw_url, args.model)

        # 2. Start per-GPU motion + vision services in parallel
        motion_specs: dict[int, tuple[str, subprocess.Popen[Any], Path]] = {}
        vision_specs: dict[int, tuple[str, subprocess.Popen[Any], Path]] = {}
        for g in gpus:
            bdir = args.blob_root / f"gpu{g}"
            bdir.mkdir(parents=True, exist_ok=True)
            gpu_blob_dirs[g] = bdir

            m_port = _free_port()
            m_url = f"http://127.0.0.1:{m_port}"
            m_env = os.environ.copy()
            m_env.update(
                {
                    "PYTHONUNBUFFERED": "1",
                    "CUDA_VISIBLE_DEVICES": str(g),
                    "PYTHONPATH": sim_pythonpath,
                    "ROBOTWIN_ROOT": str(args.robotwin_root),
                    "RS_REPO_ROOT": str(args.roboscript_root),
                    "OMP_NUM_THREADS": "4",
                    "OPENBLAS_NUM_THREADS": "4",
                }
            )
            m_proc, m_log = _spawn(
                f"motion-gpu{g}",
                [
                    str(args.sim_python),
                    "-u",
                    "-m",
                    "roboscript.motion",
                    "--config",
                    str(motion_cfg_path),
                    "--port",
                    str(m_port),
                ],
                m_env,
                args.roboscript_root,
            )
            motion_specs[g] = (m_url, m_proc, m_log)

            v_port = _free_port()
            v_url = f"http://127.0.0.1:{v_port}"
            v_env = os.environ.copy()
            v_env.update(
                {
                    "PYTHONUNBUFFERED": "1",
                    "CUDA_VISIBLE_DEVICES": str(g),
                    "PYTHONPATH": vision_pythonpath,
                    "RS_BLOB_DIR": str(bdir),
                    "RS_REPO_ROOT": str(args.roboscript_root),
                    "OMP_NUM_THREADS": "4",
                }
            )
            v_proc, v_log = _spawn(
                f"vision-gpu{g}",
                [
                    str(args.vision_python),
                    "-u",
                    "-m",
                    "roboscript_vision",
                    "--config",
                    str(vision_cfg_path),
                    "--port",
                    str(v_port),
                ],
                v_env,
                args.roboscript_root,
            )
            vision_specs[g] = (v_url, v_proc, v_log)

        for g in gpus:
            m_url, m_proc, m_log = motion_specs[g]
            _wait_readyz(m_url, m_proc, m_log, f"motion-gpu{g}", timeout_s=600.0)
            log.info("Motion ready on GPU %d at %s", g, m_url)

        for g in gpus:
            v_url, v_proc, v_log = vision_specs[g]
            _wait_readyz(v_url, v_proc, v_log, f"vision-gpu{g}", timeout_s=600.0)
            log.info("Vision ready on GPU %d at %s", g, v_url)

        # 3. Start per-GPU AgentHost services
        table_z = 0.74 if args.task_config == "demo_clean" else 0.71
        host_specs: dict[int, tuple[str, subprocess.Popen[Any], Path]] = {}
        for g in gpus:
            h_port = _free_port()
            h_url = f"http://127.0.0.1:{h_port}"
            gpu_host_urls[g] = h_url
            h_cfg_path = cfg_dir / f"agent_host_gpu{g}.yaml"
            _write_yaml(
                h_cfg_path,
                _build_agent_host_config(
                    port=h_port,
                    manifest_path=args.manifest,
                    memory_store_root=args.memory_store,
                    recipe_dir=recipe_dir,
                    embodiment_yaml=embodiment_yaml,
                    records_dir=out_dir / "host_records" / f"gpu{g}",
                    blob_dir=gpu_blob_dirs[g],
                    motion_url=motion_specs[g][0],
                    vision_url=vision_specs[g][0],
                    model_id=args.model,
                    reasoning_effort=args.reasoning_effort,
                    memory_access=args.memory_access,
                    table_top_z=table_z,
                ),
            )
            h_env = os.environ.copy()
            h_env.update(
                {
                    "PYTHONUNBUFFERED": "1",
                    "PYTHONPATH": agent_pythonpath,
                    "RS_GATEWAY_URL": f"{gw_url}/v1",
                    "RS_GATEWAY_TOKEN": gw_token,
                    "RS_BLOB_DIR": str(gpu_blob_dirs[g]),
                    "ROBOTWIN_ROOT": str(args.robotwin_root),
                    "RS_REPO_ROOT": str(args.roboscript_root),
                }
            )
            h_proc, h_log = _spawn(
                f"host-gpu{g}",
                [
                    str(args.agent_python),
                    "-u",
                    "-m",
                    "roboscript.learning.agent_host",
                    "--config",
                    str(h_cfg_path),
                    "--token-file",
                    str(host_token_file),
                ],
                h_env,
                args.roboscript_root,
            )
            host_specs[g] = (h_url, h_proc, h_log)

        for g in gpus:
            h_url, h_proc, h_log = host_specs[g]
            _wait_readyz(h_url, h_proc, h_log, f"host-gpu{g}", timeout_s=180.0)
            log.info("AgentHost ready on GPU %d at %s", g, h_url)

        # 4. Build job queue (skip already-completed valid episodes for seamless resume).
        # LPT (Longest Processing Time first): slice all 5 keys of complex/long tasks first across GPUs
        # so slow tasks never become long-tail stragglers; short tasks cleanly fill the tail.
        queue: asyncio.Queue[tuple[str, int, int]] = asyncio.Queue()
        pending = 0
        if args.task_order == "lpt":
            ordered_tasks = sorted(tasks, key=lambda t: _task_complexity(t, paper_index), reverse=True)
            pairs = [(task, key) for task in ordered_tasks for key in range(args.episodes)]
            log.info(
                "Using LPT task-sliced queue; first 8 heavy tasks: %s",
                [(t, _task_complexity(t, paper_index)[:2]) for t in ordered_tasks[:8]],
            )
        else:
            pairs = [(task, key) for key in range(args.episodes) for task in tasks]

        for task, key in pairs:
            ep_file = out_dir / "episodes" / task / f"k{key}" / "episode_result.json"
            if ep_file.exists():
                try:
                    prev = json.loads(ep_file.read_text(encoding="utf-8"))
                    is_wt = args.rerun_timeouts and (not prev.get("success")) and prev.get("done_reason") == "wall_timeout"
                    if not prev.get("infra_loss") and not is_wt:
                        continue
                except Exception:  # noqa: BLE001
                    pass
            queue.put_nowait((task, key, 0))
            pending += 1

        log.info("Enqueued %d pending episodes across %d GPUs (workers/gpu=%d)", pending, len(gpus), args.workers_per_gpu)
        summary_lock = asyncio.Lock()
        drain_file = out_dir / "DRAIN"

        async def _worker(gpu: int, worker_idx: int) -> None:
            while True:
                if drain_file.exists():
                    log.info("[GPU%d W%d] DRAIN file present; stopping worker cleanly", gpu, worker_idx)
                    return
                try:
                    task, key, attempt = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                try:
                    # VRAM safety guard: stay comfortably under 46.5 GiB (47616 MiB)
                    while True:
                        used = _gpu_used_mib().get(gpu, 0)
                        if used <= args.vram_guard_mib:
                            break
                        log.warning(
                            "GPU %d VRAM %d MiB > guard %d MiB; worker %d waiting 10s",
                            gpu,
                            used,
                            args.vram_guard_mib,
                            worker_idx,
                        )
                        await asyncio.sleep(10.0)

                    ep_dir = out_dir / "episodes" / task / f"k{key}"
                    ep_dir.mkdir(parents=True, exist_ok=True)
                    driver_log = ep_dir / "driver.log"
                    seeds_spec = str(seed_paths[task]) if (task in seed_paths and seed_paths[task].exists()) else "check"
                    # Tasks whose check_success() reads instance attributes initialized in play_once()
                    # need seed_recheck="auto"; other tasks use "0" to avoid stochastic cuRobo recheck flakes.
                    play_once_tasks = {"open_laptop", "place_object_scale", "put_object_cabinet"}
                    seed_recheck = "auto" if (seeds_spec == "check" or task in play_once_tasks) else "0"

                    env = os.environ.copy()
                    env.update(
                        {
                            "PYTHONUNBUFFERED": "1",
                            "PYTHONPATH": agent_pythonpath,
                            "ROBOTWIN_ROOT": str(args.robotwin_root),
                            "RS_REPO_ROOT": str(args.roboscript_root),
                            "RS_BLOB_DIR": str(gpu_blob_dirs[gpu]),
                        }
                    )
                    cmd = [
                        str(args.agent_python),
                        "-u",
                        "-m",
                        "steward_roboscript.robotwin.driver",
                        "--task",
                        task,
                        "--key",
                        str(key),
                        "--out",
                        str(ep_dir),
                        "--robotwin-port-script",
                        str(args.robotwin_port_script),
                        "--sim-python",
                        str(args.sim_python),
                        "--robotwin-root",
                        str(args.robotwin_root),
                        "--body-yaml",
                        str(args.body_yaml),
                        "--host-url",
                        gpu_host_urls[gpu],
                        "--host-token-file",
                        str(host_token_file),
                        "--manifest-id",
                        manifest_id,
                        "--blob-dir",
                        str(gpu_blob_dirs[gpu]),
                        "--gpu",
                        str(gpu),
                        "--task-config",
                        args.task_config,
                        "--instruction-type",
                        args.instruction_type,
                        "--seeds-spec",
                        seeds_spec,
                        "--seed-group",
                        str(args.seed_group),
                        "--seed-recheck",
                        seed_recheck,
                        "--renderer",
                        args.renderer,
                        "--wall-timeout",
                        str(args.wall_timeout),
                    ]
                    log.info("[GPU%d W%d] START %s k=%d (attempt %d)", gpu, worker_idx, task, key, attempt + 1)
                    with driver_log.open("w", encoding="utf-8") as dfp:
                        proc = await asyncio.create_subprocess_exec(
                            *cmd,
                            cwd=str(args.roboscript_root),
                            env=env,
                            stdout=dfp,
                            stderr=asyncio.subprocess.STDOUT,
                        )
                        await proc.wait()

                    ep_file = ep_dir / "episode_result.json"
                    rec = json.loads(ep_file.read_text(encoding="utf-8")) if ep_file.exists() else {"infra_loss": True}
                    if rec.get("infra_loss") and attempt < args.max_infra_retries:
                        log.warning(
                            "[GPU%d W%d] INFRA LOSS %s k=%d (%s); retrying (%d/%d)",
                            gpu,
                            worker_idx,
                            task,
                            key,
                            rec.get("infra_error"),
                            attempt + 1,
                            args.max_infra_retries,
                        )
                        queue.put_nowait((task, key, attempt + 1))
                    else:
                        async with summary_lock:
                            s = _write_summary(
                                out_dir=out_dir,
                                tasks=tasks,
                                episodes=args.episodes,
                                model_id=args.model,
                                task_config=args.task_config,
                                memory_access=args.memory_access,
                                paper_index=paper_index,
                            )
                        status = "PASS" if rec.get("success") else ("INFRA" if rec.get("infra_loss") else "FAIL")
                        log.info(
                            "[GPU%d W%d] %s %s k=%d (steps=%s/%s, wall=%ss) | Overall: %d/%d (%.1f%%)",
                            gpu,
                            worker_idx,
                            status,
                            task,
                            key,
                            rec.get("take_action_cnt"),
                            rec.get("step_lim"),
                            rec.get("wall_s"),
                            s["episodes_success"],
                            s["episodes_done"],
                            100.0 * s["mean_success_rate"],
                        )
                finally:
                    queue.task_done()

        workers: list[asyncio.Task[Any]] = []
        used_init = _gpu_used_mib()
        for g in gpus:
            # Cap worker count on cards where another user holds significant VRAM (e.g. GPU 2)
            other_mib = used_init.get(g, 0)
            n_w = args.workers_per_gpu
            if other_mib > 18000:
                n_w = min(n_w, max(2, (args.vram_guard_mib - other_mib) // 5500))
            for wi in range(n_w):
                workers.append(asyncio.create_task(_worker(g, wi)))

        await asyncio.gather(*workers)
        final_s = _write_summary(
            out_dir=out_dir,
            tasks=tasks,
            episodes=args.episodes,
            model_id=args.model,
            task_config=args.task_config,
            memory_access=args.memory_access,
            paper_index=paper_index,
        )
        log.info(
            "EVALUATION COMPLETE: %d/%d PASS (%.2f%%), infra_losses=%d",
            final_s["episodes_success"],
            final_s["episodes_done"],
            100.0 * final_s["mean_success_rate"],
            final_s["episodes_infra_loss"],
        )
        return 0
    finally:
        log.info("Shutting down %d services...", len(procs))
        for name, p, fp in reversed(procs):
            _stop_group(p)
            try:
                fp.close()
            except Exception:  # noqa: BLE001
                pass


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="8-GPU RoboTwin 2.0 eval over Steward robotwin_port.py")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--roboscript-root", type=Path, required=True)
    p.add_argument("--plugin-src", type=Path, required=True)
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--memory-store", type=Path, required=True)
    p.add_argument("--robotwin-port-script", type=Path, required=True)
    p.add_argument("--body-yaml", type=Path, required=True)
    p.add_argument("--robotwin-root", type=Path, required=True)
    p.add_argument("--agent-python", type=Path, required=True)
    p.add_argument("--sim-python", type=Path, required=True)
    p.add_argument("--vision-python", type=Path, required=True)
    p.add_argument("--hf-cache-dir", type=Path, required=True)
    p.add_argument("--sam3-dir", type=Path, required=True)
    p.add_argument("--blob-root", type=Path, default=Path("/dev/shm/rs-robotwin-blobs"))
    p.add_argument("--seeds-dir", type=Path, default=Path("/tmp/rs-robotwin-seeds"))
    p.add_argument("--api-base-url", required=True)
    p.add_argument("--api-key", required=True)
    p.add_argument("--model", default="deepseek-v4.1-flash")
    p.add_argument("--reasoning-effort", default="high")
    p.add_argument("--memory-access", choices=["library", "bound"], default="library")
    p.add_argument("--task-config", default="demo_clean")
    p.add_argument("--instruction-type", default="unseen")
    p.add_argument("--seed-group", type=int, default=0)
    p.add_argument("--renderer", default="native")
    p.add_argument("--tasks", default="", help="Comma-separated subset of tasks; empty = all 50")
    p.add_argument("--episodes", type=int, default=5)
    p.add_argument("--gpus", default="0,1,2,3,4,5,6,7")
    p.add_argument("--workers-per-gpu", type=int, default=3)
    p.add_argument("--gateway-max-inflight", type=int, default=48)
    p.add_argument("--vram-guard-mib", type=int, default=41000, help="Pause new spawns above this MiB (<46.5 GiB)")
    p.add_argument("--wall-timeout", type=float, default=900.0)
    p.add_argument("--max-infra-retries", type=int, default=2)
    p.add_argument("--prepare-seeds", action="store_true")
    p.add_argument("--task-order", choices=["lpt", "roundrobin"], default="lpt")
    p.add_argument("--rerun-timeouts", action="store_true", help="Re-enqueue non-passing wall_timeout episodes")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    args = _parse_args(argv)
    return asyncio.run(run_suite(args))


if __name__ == "__main__":
    sys.exit(main())
