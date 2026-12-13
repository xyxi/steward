"""An episode's actor can reach only its role-scoped Hub MCP endpoint."""
import json
import secrets
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial
from pathlib import Path

import anyio
from pydantic import SecretStr

from roboscript.blobs import LocalBlobStore
from roboscript.contracts.env import EpisodeSpec
from roboscript.contracts.hub import Budgets, CallOutcome, OpenEpisode, ToolCall
from roboscript.contracts.ids import EpisodeId
from roboscript.contracts.phase import PhaseSpec
from roboscript.contracts.tools import EnvBinding
from roboscript.embodiments import MOCK_BIMANUAL
from roboscript.envs.mock import MockConfig, MockEnv
from roboscript.hub import Hub
from roboscript.hub.service import HubService
from roboscript.hub.tokens import Tokens
from roboscript.integrations.mcp.hub import hub_app
from roboscript.records import EventWriter
from roboscript.rpc import serve
from roboscript.testing.hold import Hold
from roboscript.tools import LocalProvider
from roboscript.toolsets.sensing import Sensing

from .operator import operator_routes
from .skills import StewardSkills
from .tools import StewardEgo


def dsh_json(value):
    """DSH's lossless JSON check rejects IEEE negative zero (e.g. a rounded Ego yaw)."""
    if isinstance(value, dict):
        return {key: dsh_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [dsh_json(item) for item in value]
    if isinstance(value, float) and value == 0:
        return 0.0
    return value


class EgoHubService(HubService):
    async def call(self, episode_id: EpisodeId, call: ToolCall) -> CallOutcome:
        outcome = await super().call(episode_id, call)
        if outcome.structured is None:
            return outcome
        return outcome.model_copy(update={"structured": dsh_json(outcome.structured)})


@asynccontextmanager
async def actor_episode(directory: Path, ego_api: str | None, seed: int = 0, skills: dict | None = None,
                        max_turns: int = 60, wall_clock_s: float = 600.0):
    directory.mkdir(parents=True, exist_ok=False)
    blobs = LocalBlobStore(directory / "blobs")
    async with AsyncExitStack() as stack:
        env = None
        binding = None
        embodiment = None
        if ego_api:
            toolsets = [StewardEgo(ego_api)]
            visible = [f"steward.{s.name}"
                       for s in StewardEgo.specs()]
            if skills:
                toolsets.append(StewardSkills(toolsets[0], skills))
                visible += [f"skills.{s.name}" for s in StewardSkills.specs()]
        else:
            env = MockEnv(MockConfig(task="lift_red", blob_dir=directory / "blobs"), blobs=blobs)
            opened = await env.open(EpisodeSpec(task="lift_red", seed=seed))
            stack.push_async_callback(env.close, opened.episode_id)
            binding = EnvBinding(url="inproc://mock", episode_id=opened.episode_id, token=opened.agent_token)
            embodiment = str(MOCK_BIMANUAL)
            toolsets = [Sensing(), Hold()]
            visible = ["sensing.get_robot_state", "hold.hold"]
        phase = PhaseSpec.model_validate({"name": "steward", "kind": "learn", "tiers": {"actor": "D"},
                                         "visibility": {"actor": [*visible, "hub.finish"]}})
        events = stack.enter_context(EventWriter(directory / "events.jsonl", "steward-ego"))
        hub = Hub([LocalProvider(t) for t in toolsets], blobs=blobs, phases=[phase], events=events,
                  env_client=(lambda _: env) if env else None)
        service = await stack.enter_async_context(EgoHubService(hub, Tokens.from_secret(SecretStr(secrets.token_hex(32))),
                                                                     token_ttl_s=max(3600.0, wall_clock_s + 300.0)))
        async with anyio.create_task_group() as tg:
            app = hub_app(service)
            operator = None
            if ego_api:
                operator, routes = operator_routes(toolsets[0])
                app.router.routes.extend(routes)
            base = await tg.start(partial(serve, app, host="127.0.0.1", port=0))
            service.mcp_url = base + "/mcp"
            session = await service.open_episode(OpenEpisode(stage="steward", env=binding, embodiment=embodiment,
                                                structured=True, budgets=Budgets(max_turns=max_turns, wall_clock_s=wall_clock_s)))
            try:
                yield session, (base + operator if operator else None)
            finally:
                with anyio.CancelScope(shield=True):
                    state = await service.state(session.episode_id)
                    if state.ended is None:
                        await service.end_episode(session.episode_id, "actor_disconnected")
                    summary = await service.close_episode(session.episode_id)
                    report = {"episode": summary.model_dump(mode="json"), "backend": "steward" if ego_api else "mock"}
                    if env is not None:
                        report["judge"] = (await env.judge(opened.episode_id)).model_dump(mode="json")
                    (directory / "result.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
                    tg.cancel_scope.cancel()
