# RoboScript plugin for Steward

English | [中文](README.zh.md)

**Status: experimental.** The plugin is optional and off by default, and it carries no support commitment. Its tests pass on Steward `b0af02e5`. RoboScript is pinned to `fad0496a`.

## Summary

This plugin lets a RoboScript actor drive a Steward robot for one episode. Everything it needs is in this directory. Steward's default dependencies, lockfiles, CLI and Ego API do not include it, and nothing in the default `steward` commands imports it. Deleting this directory removes the plugin.

| Path | Contents |
|---|---|
| `src/steward_roboscript/hub` | The episode Hub and the `steward` toolset. It imports RoboScript and reaches Steward only over the Ego HTTP API. |
| `src/steward_roboscript/ego_routes` | Three routes that `install` adds to one Ego server. It imports Steward and does not import RoboScript. |
| `dsh-bundle` | DSH bundle `@steward/dsh-bundle-roboscript`: the profile patch and receipt safety for a dedicated `roboscript` profile. It is outside the DSH workspace, so the default `dsh` install and lockfile stay unchanged. |
| `examples` | Keyless demos: a Python actor, DSH drivers and the MuJoCo kitchen episode. |
| `scripts/setup-profile.sh` | Creates the `roboscript` DSH profile and installs the bundle into it. |
| `tests` | Tests for both Python halves. |

RoboScript core is a dependency. `pyproject.toml` pins it to [ArcheOne-AI/RoboScript `fad0496a`](https://github.com/ArcheOne-AI/RoboScript/tree/fad0496a773ea9fee66addf43e44af5095982b78). No RoboScript source is copied into this repository. The optional public RoboTwin scheduler, learning recipes and simulator stay in that repository.

## Install and run

Run these commands from the `steward/` directory. `OUT` is a fresh directory for each episode.

```bash
export OUT=/path/to/roboscript-runs
mkdir -p "$OUT"
uv sync --frozen --python 3.11
uv pip install --python .venv/bin/python -e plugins/roboscript
(cd dsh && pnpm install --frozen-lockfile && pnpm run build)
export DSH_HOME="$OUT/dsh-home"
bash plugins/roboscript/scripts/setup-profile.sh
.venv/bin/python -m steward_roboscript actor --output "$OUT/mock" -- \
  .venv/bin/python plugins/roboscript/examples/offline_actor.py mock "$OUT/mock/actor.json"
.venv/bin/python -m steward_roboscript actor --output "$OUT/harness" -- \
  node plugins/roboscript/examples/roboscript-mock.mjs "$OUT/harness/dsh"
MUJOCO_GL=egl .venv/bin/python plugins/roboscript/examples/kitchen_episode.py "$OUT/kitchen" --dsh
```

`python -m steward_roboscript actor` opens one episode-scoped Hub and passes its MCP URL and bearer to the program after `--`. Omit `--ego-api` to use RoboScript's CPU Mock. The kitchen demo starts its own Steward Host and Ego HTTP service, then calls `install` so that process serves RGB-D and the job-scoped dispatch routes. A default `steward up` server does not serve those routes.

To drive an Ego server on which `install` already ran:

```bash
.venv/bin/python -m steward_roboscript actor --output "$OUT/episode" --ego-api "$EGO_API" -- \
  dsh/node_modules/.bin/dsh --profile roboscript --json "Read the head camera and robot state."
```

The dedicated profile keeps the Ego restrictions and calls only this episode's Hub.

## Observations and actions

A Steward episode exposes `ego_summary`, `ego_rgbd`, `ego_predict`, `ego_execute`, `ego_job` and `finish`. `GET /ego/roboscript/rgbd` exists only after `install`. It returns head RGB-D, intrinsics, the camera pose in odometry, joint encoders and gripper state, and it drops simulator labels. Summary, prediction, waiting, job status and human stop use Steward's existing Ego routes.

Pick and place take Ego entity IDs. Navigation takes odometry x, y and yaw. The episode gives each dispatch a UUID. The plugin route invokes Steward's ordinary recorded skill execution once and remembers the job ID. Retrying a lost reply with the same ticket returns that job. A cancelled wait may stop only the matching running job. A cancellation that reaches the server first also prevents delayed dispatch. These tickets live for the lifetime of this Ego server. Restarting it ends that recovery window.

The launcher gives DSH a per-episode loopback capability URL for receipt preflight and human stop. Those two operations forward to the selected Ego server; the raw Ego endpoint is not passed to the actor. Mock episodes have no Ego stop target. The dedicated profile applies Steward's normal receipt checks to the MCP execution tool before dispatch. The profile setup installs the replay driver dependencies from the bundle's own frozen lock; use a fresh `DSH_HOME` for reproducible demos. The keyless mock exercises three hold steps. The kitchen demo compares the actual simulated heading against its target; add `--video` to record the head camera with ffmpeg.

## Steward internals this plugin relies on

The plugin adds files only. It does not change Steward's default modules, but it uses these interfaces, which are not a published extension API. A change to any of them in Steward needs a matching change here. `tests/test_roboscript.py`, `tests/test_roboscript_dispatch.py` and `dsh-bundle/safety.test.mjs` cover them.

| Interface | Used by | Why |
| --- | --- | --- |
| `JsonServer.routes`, looked up per request | `ego_routes.sensor.install` | Adds the three plugin routes to one Ego server after `ego_api()` built it. |
| The native `("POST", "/skill/run")` handler in that table | `ego_routes.dispatch.install_dispatch` | Dispatch goes through Steward's own guarded and recorded route, so receipt checks and replay stay native. |
| `EgoRuntime.apply(request, fn)` and `EgoRuntime.inputs` | `ego_routes.dispatch` cancel | A stop is recorded as a native `POST /skill/stop` only when it stops this ticket's job. |
| `SkillExecutor._lock`, `current`, `Job.id/receipt/state` | `ego_routes.dispatch` cancel | The current-job check uses the same lock as `SkillExecutor.start()`, so a cancel for job A cannot stop job B. |
| `EgoRuntime.job`, `stop_motion`, `alert`, `link.rgbd`, `estimator.robot_model` | `ego_routes.dispatch`, `ego_routes.sensor` | Job lookup, stop, operator alerts and the head RGB-D sample. |
| `steward.ego.server.ego_api` error mapping | `ego_routes.dispatch.guarded` | Plugin routes return the same 404, 409 and 500 bodies as native routes and raise the same operator alert. |
| `hub_app(...).router.routes` from RoboScript core | `hub.episode` | Adds the loopback operator routes (receipt preflight and human stop) to the episode server. |
| `@steward/dsh-robot-safety` `reviewExecution` | `dsh-bundle/safety.mjs` | The MCP execution tool gets the same receipt policy as the native `skill_run`. |

`install` checks for the native `/skill/run` route and the executor fields when it runs. On a Steward that lacks them it raises `RuntimeError` before it adds any route.

`dsh-bundle` links `@steward/dsh-robot-safety` from `dsh/packages`. Run `pnpm install --frozen-lockfile && pnpm run build` in `dsh/` before `scripts/setup-profile.sh`, so the linked package has its built `lib/`.

## Shared skill sources

The [skill source guide](skill_src/README.md) explains how to edit shared Python definitions and declared fixture or kit literals, then synchronize the mapped spans in the deployed skills.

Maintain skill-specific logic in the deployed `skill.py` modules.

## General skill library

`skillset/` is a library of twenty-one general skills. The caller names the targets and the constraints. The skill measures the scene, moves, and reports the evidence. When several tracks match and the call does not order them, the skill returns the candidates.

The [library guide](skillset/README.md) lists the skills and shows how a job sentence becomes one call per stage. The [standard](skill_src/STANDARD.md) states the design rules. The [contract](skill_src/CONTRACT.md) defines selectors, placement, fallbacks, declared documents, and results. [Generality](GENERALITY.md) explains how the skills are autonomously self-built via full-agent RSI as general capabilities without human or scene priors, and how generality is verified.

```bash
python scripts/build_skillset.py --check
python scripts/check_generality.py --check
```

Run these from this directory. The generality check allows no unwaived findings across the library.

The Python tests need this package installed in Steward's environment; tests that need RoboScript skip when it is absent. The Node test needs the built DSH workspace and the bundle's installed dependencies, which `scripts/setup-profile.sh` provides. Steward's default `pytest` run does not collect these tests.
