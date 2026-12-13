# RoboScript on Steward RoboTwin 2.0 Port

This directory integrates RoboScript's RoboTwin 2.0 Task Memories (supplied externally via CLI arguments) with Steward's official RoboTwin 2.0 robot-port evaluation chain (`steward/benchmarks/robot_ports/robotwin_port.py`).

## Architecture (Zero Upstream Changes)

- **Simulator & Official Judging**: Unmodified `steward/benchmarks/robot_ports/robotwin_port.py` (`STEWARD_BENCH_RENDERER=native`, `official_comparable=true`). Official `eval_success` is written exclusively to `$STEWARD_EVAL_FD` / `<out>/eval.json` and is never exposed to the agent.
- **Port Bridge (`steward_roboscript.robotwin.port_client`)**: Translates Steward's HTTP robot-port endpoints (`/sensors`, `/sensors/rgbd`, `/sensors/proprioception`, `/command`) into RoboScript's agent-plane contracts (`Frame`, `RobotState`, `ExecuteResult`).
- **Episode Driver (`steward_roboscript.robotwin.driver`)**: Launches one `robotwin_port.py` episode, passes only the official task instruction and step limit to RoboScript's WICL `AgentHost`, executes returned `ActionBatch` steps via `POST /command`, and records the official verdict from `eval.json`.
- **Multi-GPU Orchestrator (`steward_roboscript.robotwin.eval_suite`)**: Supervises 1 central model gateway + 1 cuRobo `motion` service, 1 GroundingDINO+SAM 3 `vision` service, and 1 WICL `agent_host` per GPU, pre-walks official RoboTwin seed lists, and dispatches tasks with VRAM guards, LPT task-sliced scheduling, and automatic resume.

## Running

Requires the optional `roboscript_robotwin` package from the RoboScript repository and an external Task Memory store. See `python -m steward_roboscript.robotwin.eval_suite --help`.
