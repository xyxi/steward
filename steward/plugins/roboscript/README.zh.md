# Steward 的 RoboScript 插件

[English](README.md) | 中文

**状态：实验性。** 插件是可选的，默认不启用，不承诺支持。插件测试在 Steward `b0af02e5` 上通过。RoboScript 钉在 `fad0496a`。

## 概述

这个插件让 RoboScript actor 在一个回合内驱动 Steward 的机器人。它需要的全部内容都在本目录里。Steward 的默认依赖、lockfile、CLI 和 Ego API 都不包含它，默认的 `steward` 命令也不会 import 它。删除本目录即移除插件。

| 路径 | 内容 |
|---|---|
| `src/steward_roboscript/hub` | 回合 Hub 和 `steward` 工具集。它 import RoboScript，只通过 Ego HTTP API 访问 Steward。 |
| `src/steward_roboscript/ego_routes` | `install` 加到一个 Ego 服务上的三条路由。它 import Steward，不 import RoboScript。 |
| `dsh-bundle` | DSH bundle `@steward/dsh-bundle-roboscript`：专用 `roboscript` profile 的 profile patch 和回执安全检查。它在 DSH workspace 之外，所以默认的 `dsh` 安装和 lockfile 不变。 |
| `examples` | 不需要密钥的 demo：Python actor、DSH 驱动脚本和 MuJoCo 厨房回合。 |
| `scripts/setup-profile.sh` | 创建 `roboscript` DSH profile，并把 bundle 装进去。 |
| `tests` | 两半 Python 代码的测试。 |

RoboScript core 是一个依赖。`pyproject.toml` 把它钉在 [ArcheOne-AI/RoboScript `fad0496a`](https://github.com/ArcheOne-AI/RoboScript/tree/fad0496a773ea9fee66addf43e44af5095982b78)。本仓库不拷贝 RoboScript 的源码。可选的公开 RoboTwin 调度器、学习 recipe 和模拟器留在那个仓库里。

## 安装和运行

在 `steward/` 目录下执行这些命令。`OUT` 是每个回合用的新目录。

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

`python -m steward_roboscript actor` 打开一个只属于本回合的 Hub，把它的 MCP URL 和 bearer 传给 `--` 之后的程序。不带 `--ego-api` 时使用 RoboScript 的 CPU Mock。厨房 demo 会启动自己的 Steward Host 和 Ego HTTP 服务，然后调用 `install`，让这个进程提供 RGB-D 和按 job 派发的路由。默认的 `steward up` 服务不提供这些路由。

驱动一个已经执行过 `install` 的 Ego 服务：

```bash
.venv/bin/python -m steward_roboscript actor --output "$OUT/episode" --ego-api "$EGO_API" -- \
  dsh/node_modules/.bin/dsh --profile roboscript --json "Read the head camera and robot state."
```

专用 profile 保留 Ego 的限制，只调用本回合的 Hub。

## 观测和动作

一个 Steward 回合提供 `ego_summary`、`ego_rgbd`、`ego_predict`、`ego_execute`、`ego_job` 和 `finish`。`GET /ego/roboscript/rgbd` 只在 `install` 之后存在。它返回头部 RGB-D、内参、里程计坐标系下的相机位姿、关节编码器和夹爪状态，并去掉模拟器标签。状态摘要、预测、等待、job 状态和人工停止使用 Steward 已有的 Ego 路由。

抓取和放置的参数是 Ego 实体 ID。导航的参数是里程计坐标系下的 x、y 和 yaw。回合给每次派发分配一个 UUID。插件路由调用一次 Steward 原有的带录制的技能执行，并记住 job ID。回复丢失后用同一个 ticket 重试，会返回同一个 job。被取消的等待只能停止对应的、正在运行的 job。先到达服务端的取消还会阻止迟到的派发。这些 ticket 在这个 Ego 服务的生命周期内有效，重启服务后不能再用它们恢复。

启动器给 DSH 一个本回合专用的回环 capability URL，用于回执预检和人工停止。这两个操作会转发到选定的 Ego 服务；原始的 Ego 地址不会传给 actor。Mock 回合没有可停止的 Ego。专用 profile 在派发前对 MCP 执行工具应用 Steward 的常规回执检查。profile 安装脚本按 bundle 自己的冻结 lock 安装 replay 驱动的依赖；要得到可复现的 demo，请使用新的 `DSH_HOME`。不需要密钥的 mock 执行三步 hold。厨房 demo 把模拟器里的实际朝向和目标朝向做比较；加 `--video` 可以用 ffmpeg 录制头部相机。

## 插件依赖的 Steward 内部接口

插件只新增文件，不修改 Steward 的默认模块，但它用到了下面这些接口。这些接口不是公开的扩展 API；Steward 改动其中任何一个，这里都要跟着改。`tests/test_roboscript.py`、`tests/test_roboscript_dispatch.py` 和 `dsh-bundle/safety.test.mjs` 覆盖了它们。

| 接口 | 使用方 | 用途 |
| --- | --- | --- |
| `JsonServer.routes`，每次请求时查表 | `ego_routes.sensor.install` | 在 `ego_api()` 建好服务之后，给一个 Ego 服务加上插件的三条路由。 |
| 路由表里原生的 `("POST", "/skill/run")` 处理函数 | `ego_routes.dispatch.install_dispatch` | 派发走 Steward 自己带保护和录制的路由，回执检查和回放都保持原生行为。 |
| `EgoRuntime.apply(request, fn)` 和 `EgoRuntime.inputs` | `ego_routes.dispatch` 的取消 | 只有确实停掉了这个 ticket 的 job，才记录一条原生的 `POST /skill/stop`。 |
| `SkillExecutor._lock`、`current`、`Job.id/receipt/state` | `ego_routes.dispatch` 的取消 | 检查当前 job 时用的是 `SkillExecutor.start()` 的同一把锁，所以取消 job A 不会停掉 job B。 |
| `EgoRuntime.job`、`stop_motion`、`alert`、`link.rgbd`、`estimator.robot_model` | `ego_routes.dispatch`、`ego_routes.sensor` | 查询 job、停止、操作员告警和头部 RGB-D 采样。 |
| `steward.ego.server.ego_api` 的错误映射 | `ego_routes.dispatch.guarded` | 插件路由返回和原生路由相同的 404、409、500 响应体，并发出相同的操作员告警。 |
| RoboScript core 的 `hub_app(...).router.routes` | `hub.episode` | 给回合服务加上回环的操作员路由（回执预检和人工停止）。 |
| `@steward/dsh-robot-safety` 的 `reviewExecution` | `dsh-bundle/safety.mjs` | MCP 执行工具使用和原生 `skill_run` 相同的回执策略。 |

`install` 执行时会检查原生的 `/skill/run` 路由和执行器的这些字段。在缺少它们的 Steward 上，它会在添加任何路由之前抛出 `RuntimeError`。

`dsh-bundle` 从 `dsh/packages` 链接 `@steward/dsh-robot-safety`。执行 `scripts/setup-profile.sh` 之前，先在 `dsh/` 下运行 `pnpm install --frozen-lockfile && pnpm run build`，这样被链接的包才有 build 出来的 `lib/`。

## 技能共享源码

[技能源码指南](skill_src/README.md)介绍如何编辑共享 Python 定义和已声明的夹具或套件常量，以及如何将这些片段同步到部署的技能文件。

技能专用逻辑在部署的 `skill.py` 模块中维护。

## 通用技能库

`skillset/` 是一个包含二十一项通用技能的库。调用方给出目标和约束。技能测量现场、执行动作，并为结果报告证据。当多个轨迹同时匹配且调用没有给出排序时，技能返回这些候选。

[库说明](skillset/README.md) 列出这些技能，并说明一项工作中的一句话如何对应到每个阶段一次调用。[标准](skill_src/STANDARD.md) 陈述设计规则。[契约](skill_src/CONTRACT.md) 定义选择器、放置、回退、声明文档和结果。[通用性说明](GENERALITY.md) 说明这里的通用技能如何由全 Agent 自主 RSI 构建、不带人类先验与场景先验，以及通用性校验方法。

```bash
python scripts/build_skillset.py --check
python scripts/check_generality.py --check
```

在本目录下执行这些命令。通用性检查不允许库中存在任何未豁免的发现。

Python 测试需要把本包装进 Steward 的环境；需要 RoboScript 的测试在它缺失时会跳过。Node 测试需要已 build 的 DSH workspace 和 bundle 已安装的依赖，`scripts/setup-profile.sh` 会准备好这两项。Steward 默认的 `pytest` 不会收集这些测试。
