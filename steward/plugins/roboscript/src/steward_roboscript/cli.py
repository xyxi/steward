"""Plugin entry for one RoboScript actor episode.

This module is not imported by Steward's default commands. Run it explicitly:

    python -m steward_roboscript actor --output DIR -- program ...
"""
import argparse
import json
import os
from pathlib import Path


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m steward_roboscript",
                                     description="Optional RoboScript actor plugin for one Steward episode.")
    commands = parser.add_subparsers(dest="command", required=True)
    actor = commands.add_parser("actor", help="run an external actor with an episode-scoped Hub")
    actor.add_argument("--output", type=Path, required=True)
    actor.add_argument("--ego-api", help="Steward Ego HTTP URL; omitted uses CPU Mock")
    actor.add_argument("--seed", type=int, default=0, help="Mock scene seed")
    actor.add_argument("--skills", type=Path, action="append", default=[],
                       help="written skill directory, or a directory of them (repeatable); needs --ego-api")
    actor.add_argument("--body", help="robot body id: skills whose manifest lists other bodies are left out")
    actor.add_argument("--max-turns", type=int, default=60, help="episode turn budget")
    actor.add_argument("--wall-clock", type=float, default=600.0, help="episode wall-clock budget, seconds")
    actor.add_argument("arguments", nargs=argparse.REMAINDER, help="actor program after --")
    args = parser.parse_args(argv)
    command = args.arguments
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        parser.error("actor needs a program after --")
    if args.skills and not args.ego_api:
        parser.error("--skills needs --ego-api")
    import anyio
    return anyio.run(run_actor, args, command)


async def run_actor(args, command):
    import anyio
    from .hub.episode import actor_episode

    skills = None
    if args.skills:
        from .skills.loader import load_skills
        skills = load_skills(args.skills, body=args.body)
    async with actor_episode(args.output, args.ego_api, args.seed, skills=skills, max_turns=args.max_turns,
                             wall_clock_s=args.wall_clock) as (session, operator_url):
        access = session.access
        env = {**os.environ, "ROBOSCRIPT_EPISODE_URL": access.mcp_url,
               "ROBOSCRIPT_EPISODE_TOKEN": access.token.get_secret_value()}
        if operator_url:
            env["ROBOSCRIPT_OPERATOR_URL"] = operator_url
        else:
            env.pop("ROBOSCRIPT_OPERATOR_URL", None)
        with anyio.fail_after(args.wall_clock + 60):
            result = await anyio.run_process(command, env=env, stdin=None, stdout=None, stderr=None, check=False)
    if result.returncode:
        return result.returncode
    report = json.loads((args.output / "result.json").read_text())
    return 0 if report["episode"]["end"]["reason"] == "finish" else 1
