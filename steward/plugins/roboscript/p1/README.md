# P1 for Steward: written skills

English only; this file is the brief every builder session reads.

This is RoboScript's P1 skill builder (`roboscript_methods.skill_builder`, `examples/simBenchmarks/RoboTwin/p1`) applied to Steward. A coding session writes **skills**: Python programs over Steward's Ego API. It also writes a **task plan**, which is data that calls those skills. The driver runs **cases** in Steward's MuJoCo world, judges them with the World checks in `src/steward_roboscript/p1/tasks.py`, and **gates** each candidate on layout variants the session never ran. Accepted skills go to `skillset/` and accepted plans to `p1/plans/`. The episode Hub offers accepted skills to any RoboScript actor through `skill_list` and `skill_call`.

RoboScript's builder uses Codex sessions. Here the sessions are Claude Code Opus subagents.

## A written skill

A written skill is a directory named after the skill, in snake_case and never a task name, that holds `skill.py`. It may also hold `README.md` and `cases.yaml`.

```python
from steward_roboscript.skills.api import SkillError

NAME = "carry_to_surface"            # equals the directory name
LAYER = "skill"                      # "skill": one reusable operation; "recipe": skills composed for one kind of task
DESCRIPTION = "Pick an Ego object and put it on an Ego surface; retries from a closer view."
PARAMS = {"object": "Ego object id", "surface": "Ego surface id", "offset": "optional [dx, dy] on the surface"}


async def run(ego, params) -> dict:   # returns JSON-serialisable data
    ...
```

- **Tier D.** A skill sees only `ego` (`steward_roboscript.skills.api.EgoApi`) and `params`. It never sees the World. The static check (`skills/check.py`) runs before every load and allows only these imports: `math`, `cmath`, `statistics`, `itertools`, `functools`, `collections`, `dataclasses`, `typing`, `enum`, `json`, `re`, `heapq`, `bisect`, `copy`, `numpy` and `steward_roboscript.skills.api`.
  - It rejects private or dunder attributes, `eval`, `exec`, `open`, `getattr` and similar calls, any `w:` World id, and URLs.
- **No scenario literals.** Find objects by category, colour, size and support relation at run time. Do not hard-code Ego ids (`e:12`), world coordinates of furniture or a task's object list. Every gate case runs on a layout the session has not seen: objects shift by up to 3 cm and turn, and the robot starts up to 15 cm and 0.3 rad elsewhere.
- **Composition.** `await ego.call("other_skill", **params)` runs another loaded skill. Build new skills on the accepted ones in `skillset/` instead of copying them.
- **Failure.** Raise `SkillError("why")`. An exception from your own code also counts as your skill's failure. Infrastructure failures are not your skill's.
- **Limits per top-level call.** At most 300 motions (`run`/`explore`), 10500 s and 6 nesting levels.

### `EgoApi`

The methods are documented in `src/steward_roboscript/skills/api.py`:

- `summary()`: robot pose and holding, and objects with id, category, categories, position, yawDeg, sizeM, `on`, color, uncertaintyM and extentM.
- `query(category, near, radius)`.
- `observe()`, `inspect(entity)`, `sleep(seconds)`.
- `predict(skill, **params)`: a receipt. The params are those of Steward's native `ego_predict`: navigate `x, y, yaw`; pick `target, flip`; place `on, offset, at, yaw, roll, flip, clearance, alignTo, hole, heldHole`; open/close `target`; pour `on, offset`.
- `run(receipt, wait_s)`: a job record with `state`, `message`, `log` and `postcondition`.
- `explore()`, `job(id, wait_s)`, `stop()`, `call(name, **params)`, `log(msg)`.
- For screws and assembly: `screw_holes(entity)` (measured hole ids, positions and axes; refreshes the cameras), `match_face(entities, reference)`, `gripper_pose()`, `candidates(name, size)` and `annotate(entity, label)`. Their predict skills are `insert_screw_into_hole`, `drive_screw`, `seat_screw`, `assemble_onto`, `fasten_onto`, `flip_assembly` and `regrasp_upright`. These jobs can run for many minutes, so pass a long `wait_s` to `run`.

Steward's own documentation of every skill is the `ego_predict` description in `steward/dsh/packages/dsh-tool-ego/src/index.ts`; read it. The scripted missions in `steward/src/steward/mission.py` and `steward/src/steward/chores.py` show working Ego-level strategies: observe closer when the risk is high, rematch ids after re-association, park blockers. You may read them, but you may not import Steward.

## A task plan

```json
{"stages": [{"name": "<the task's stage name>", "calls": [
  {"tool": "skill_call", "args": {"name": "tidy_table_row", "params": {"surface": "table"}}}]}]}
```

The stage names and their order are the task's (`p1/tasks.py`). After each stage the case runner judges the World and the plan stops at the first failed stage. A plan holds only calls to the episode's tools: `skill_call`, `skill_list` and the `ego_*` tools. Parameters are categories and values, never Ego ids, because ids are only known at run time. A plan is the builder's evidence. It is data, not code.

## Running cases

Use only the driver's front end:

```bash
P1=${P1:?set P1 to the driver front end, e.g. path/to/bin/p1}
$P1 sync      # after you change plugin code; sessions must not, so normally never
$P1 case --task <task> --plan <session>/plan.json --skills <session>/skills [--skills <accepted skillset>] \
         --variant 0|1|2 [--seed N] [--video] --name <session-id>-<n>
```

`case` copies your skills and plan to the GPU machine, runs the case, and copies back `verdict.json`, `calls.json` and `actor.log` (plus `case.mp4` with `--video`) to `<plan dir>/cases/<name>/`.

- `verdict.json` holds per-stage `ok` and `detail` from the World check, invariant violations and timing.
- `calls.json` holds every tool call with its structured result, including your skill's `log` and the Steward jobs it ran with their messages.

Use variants 0, 1 and 2 only. The gate runs 3, 4 and 5.

## The gate (the driver's, never the session's report)

1. **Static check and load** of every skill directory.
2. **Cases.** The plan with the candidate skills plus the accepted skillset, on held-out variants 3, 4 and 5 (seed 0). It passes when at least 2 of 3 pass every stage. A case that broke on the infrastructure (the host, not a skill) runs again.
3. **Regression.** Every task already accepted runs again on variant 3 with the new skillset. A candidate that breaks one is not accepted.

## Budgets per session

- At most 16 case runs, and at most 3 at once.
- About 2 hours of wall clock.
- Write only inside your session directory.
- Do not edit the plugin, the accepted skillset, other sessions or `p1/tasks.py`.

## Evaluation with an LLM actor

After the gate, accepted skills are also evaluated by an LLM actor (`p1/llm_actor.py`: an OpenAI-compatible chat model, DeepSeek by default). It gets only the task text and the stage names. It sees the skills through `skill_list` (NAME, DESCRIPTION, PARAMS) and has the `ego_*` tools, but it never sees a plan. It calls `stage_done` when it thinks a stage is complete, and the runner judges the World at that moment. The model is told only that the stage was recorded; a failed stage ends the case.

```bash
$P1 case --task <task> --actor llm --skills <accepted skillset> --variant N --out-dir <dir> --name <id>
```

The host reads the endpoint and key from `~/.config/steward-p1/llm.env` (`DEEPSEEK_API_KEY=...`, optional `P1_LLM_MODEL`, `P1_LLM_BASE_URL`). So write DESCRIPTION and PARAMS for a model that has not read your code, and prefer one robust recipe per stage that takes only category-level parameters.
