# Skill generality and autonomous agent RSI

The skills in this plugin are general, self-built robotic capabilities synthesized end-to-end by autonomous coding agents through Recursive Self-Improvement (RSI), without human task priors or scene priors in skill code.

## Autonomous agent RSI construction

This plugin applies RoboScript's closed-loop P1 skill-builder (`p1/README.md`) to Steward's robot-side `EgoApi`:

- **Full-agent synthesis and iteration.** Autonomous coding-agent sessions write, execute, diagnose, and refine every skill inside isolated session directories against `EgoApi`, without modifying the harness, simulator, or judges.
- **Closed-loop feedback and held-out gating.** Candidates are verified on unseen perturbed layout variants (shifted and rotated objects, varied robot poses), alias-scrambled perception (`phase0-misnamed`, replacing object names with meaningless aliases), RGB-D camera perception (`phase1` / `phase1-sam`), unit tests, and static generality checks.
- **Blind runtime execution.** Under `src/steward_roboscript/p1/llm_actor.py`, the evaluation LLM receives only the task description and stage names — never any plan — and invokes skills dynamically through `skill_list` and `skill_call`.
- **Open-ended capability growth.** The skill library is an output of autonomous agent RSI rather than a fixed hand-engineered script set. New manipulation domains are handled by running the same RSI synthesis-and-gating loop over `EgoApi` without manual scene coding.

## Generality by design

- **Tier D isolation (`src/steward_roboscript/skills/check.py`).** Every skill is statically verified before load to see only `EgoApi` and caller `params`; World state, `w:` IDs, simulator internals, and host I/O are rejected.
- **Consolidated general library (`skillset/`, 21 skills).** Autonomous RSI consolidation distilled the evaluation tasks into 21 reusable, scene-agnostic capabilities (`locate_object`, `view_object`, `pick_object`, `place_held`, `transfer_object`, `arrange_row`, `nest_objects`, `exchange_contents`, `inspect_interfaces`, `grasp_tool`, `fasten_joint`, `attach_part`, `orient_for_access`, `move_base`, `set_opening`, `wipe_surface`, `tilt_held_container`, `survey_vantages`, `pack_and_carry`, `patrol_stations`, `fulfill_order`) following [STANDARD.md](skill_src/STANDARD.md) and [CONTRACT.md](skill_src/CONTRACT.md). Skill code holds no object names, categories, colors, shapes, counts, coordinates, layouts, or task names: targets, constraints, and job documents are supplied at call time, actions rely on live perception, claims carry evidence (`observed`, `inferred`, `commanded`), and ambiguous matches return candidates rather than guessing.
- **Clear separation from benchmark inputs.** Files under `p1/plans/` are deterministic harness call inputs (selectors and runtime documents), not skill code.

## Verification

Run from `steward/plugins/roboscript/`:

```bash
python scripts/check_generality.py --check
python scripts/build_skillset.py --check
```

`skillset/` passes `check_generality.py` with zero unwaived findings across all 21 skills.
