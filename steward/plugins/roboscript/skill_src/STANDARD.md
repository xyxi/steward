# General skill standard

A general skill applies a capability to caller-selected entities under declared constraints. It measures the current state, acts when the requested action is resolved, and reports what the evidence supports. [CONTRACT.md](CONTRACT.md) defines parameter and result types.

The Python examples use illustrative helper names. The checker rules identify source patterns. Review also covers behavior that requires tracing data and control flow.

## 1. The caller names the targets

Use the selector the caller provides. It may specify an ID or attributes such as category, support, neighbourhood, and exclusions. The skill body contains no object, part, fixture, or task name, no colour word, and no built-in list of candidate names, categories, or colours. The same capability can then serve another job without changing its target selection logic.

Forbidden

```python
matches = perceive(categories=("mug", "bowl"), colour="green")
```

Accepted

```python
matches = perceive(selector=params["target"])
```

Checker rules `G1`, `G2`, and `G3` detect vocabulary terms and built-in collections. A method of the skill's `ego` value, a returned field used as a subscript or `get` key, and a registered primitive passed as the first argument of `ego.run`, `ego.call`, or `ego.job` are robot-interface names: they are reported in the interface column and do not count. `G1c` and `G2c` report terms in comments and docstrings separately.

## 2. Geometry is measured or declared

Use perception for current sizes, positions, orientations, and interface locations. Use an applicable declared document for nominal geometry supplied with the job. Keep scene dimensions out of the skill body so a changed layout or revision can be handled by changing the input.

Forbidden

```python
centres = {"socket_a": (0.137, 0.284), "socket_b": (0.219, 0.284)}
```

Accepted

```python
centres = measured_centres(target) or declared_centres(document, target)
```

Checker rule `G4` detects numeric literals that match declaration values and literal mappings from names to coordinates. Review verifies that geometry uses the correct entity and frame.

## 3. Presets are parameters

Expose default surfaces, fallback places, staging spots, viewpoints, and retry counts as parameters. A default must be scene-neutral. A retry count can default to a fixed number. A surface name depends on the job. The caller can then set limits and choose permitted alternatives.

Forbidden

```python
staging = params.get("staging", "counter")
```

Accepted

```python
staging = params.get("staging")
retries = params.get("retries", 2)
```

Checker rule `G3` detects named defaults and fallbacks. Review verifies that each preset is configurable and that its default is scene-neutral.

## 4. Return ambiguity

If several entities match or recognition remains uncertain, return the candidates with their measured attributes. Select among multiple matches only when the caller supplies an explicit ordering that resolves the choice. Ordering can rank qualifying candidates. It cannot turn uncertain recognition into a verified match. This lets the caller refine the selector without an action on the wrong entity.

Forbidden

```python
return act(matches[0])
```

Accepted

```python
choice = resolve_match(matches, ordering=params.get("ordering"))
if choice is None:
    return ambiguous(measured_attributes(matches))
return act(choice)
```

No checker rule verifies this behavior. Review the selection path and exercise multiple matches, uncertain recognition, and caller-supplied ordering.

## 5. Results carry evidence

Use the result schema defined in [CONTRACT.md](CONTRACT.md). Mark each factual claim by how it was established. Mark a current measurement as `observed`, a conclusion drawn from measurements as `inferred`, and an issued action or its receipt as `commanded`. Keep earlier verification tied to its original observation. The caller can distinguish an action request from evidence that it achieved the requested outcome.

Forbidden

```python
receipt = move(target, destination)
return {"done": bool(receipt)}
```

Accepted

```python
receipt = move(target, destination)
measurement = observe_support(target)
return placement_result(receipt=commanded(receipt), support=observed(measurement))
```

No checker rule verifies the result schema or the evidence for a claim. Review the result and exercise a successful command whose outcome is unverified.

## 6. Cards describe a capability

Use a capability name and describe what the skill does and what its parameters mean. Keep task names, stages, scenes, and specific objects out of the name, description, and parameter docs. Type and document the parameters. The caller can choose the operation and provide the inputs for the current job.

Forbidden

```python
NAME = "complete_shuttle_cycle"
DESCRIPTION = "STAGE RECIPE. Call it with {}."
```

Accepted

```python
NAME = "transfer"
DESCRIPTION = "Move a selected entity to a supplied destination."
PARAMS = {"target": "Entity to move", "destination": "Placement pose"}

def transfer(target: Selector, destination: Pose) -> Result:
    return move_selected(target, destination)
```

Checker rule `G6` detects task and stage vocabulary and recipe phrases in card text. `G1` and `G2` also apply to card strings. Review checks parameter typing, documentation, and coverage of scene names outside the vocabulary.

## 7. Robot facts come from the robot description

Read actual link and joint names, reach limits, and gripper width from the robot description. Different robot configurations can use the same skill when the skill derives these facts from their descriptions.

Forbidden

```python
inspect(joint="wrist_pitch", reach_m=0.427)
```

Accepted

```python
inspect(joint=robot.active_joint, reach_m=robot.reach_m)
```

Checker rule `G5` detects known robot, link, joint, and gripper names. The same robot-interface names are reported in the interface column and do not count. Review verifies the source of robot geometry and limits.

## 8. Recovery depends on measured state

Trigger recovery on a measured condition such as a mismatch in the held entity or pose error beyond a supplied tolerance. Choose recovery actions from the current state and the caller's constraints. This makes the same recovery available whenever the relevant failure occurs.

Forbidden

```python
if target["category"] == "mug":
    regrasp(target)
```

Accepted

```python
if measured_pose_error(target) > params["pose_tolerance"]:
    regrasp(target)
```

Checker rule `G2` detects known identity terms in conditions. `G7` detects simple disabled branches and constant-false guards. Review verifies that recovery depends on measured state.

## Where scene knowledge belongs

- **Job instruction.** The job selects what to move and where. For example, the caller can ask to move the green bowl onto the sideboard and pass selectors for both.
- **Perception.** Observations supply the state of the scene. For example, a fresh view measures the position and orientation of an opening and reports measurement uncertainty.
- **Declared documents.** A job can supply applicable nominal facts in a fixture drawing, assembly manual, or robot description. For example, a fixture drawing gives opening centres in the fixture's local frame. Perception establishes the fixture's current pose.

## Inline waivers

Put `# generality: allow G4 - <reason>` on the flagged line or immediately above it. Name the precise rule and explain why the finding is acceptable at that site. A waiver suppresses that rule for those lines and the report lists each waived finding with its reason. `G1` cannot be waived.

Run `python scripts/check_generality.py --check` from the plugin root. The check enforces per-skill limits, with zero permitted unwaived findings for skills marked `standard` or scanned under a root ending in `_next`.
