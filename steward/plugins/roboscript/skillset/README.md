# General skill library

This directory is a library of twenty-one general skills. A general skill is one capability, such as moving a track, nesting pieces, navigating a route, patrolling stations, fulfilling an ordered sequence, wiping a surface, or fastening a joint. It does not contain the names of a particular job. The caller supplies the targets, the placement, the limits, and any declared drawing or manual. The skill measures the live scene, acts when the request is resolved, and returns a result whose claims carry evidence.

Each skill is a directory with one `skill.py`. The module defines `NAME`, `DESCRIPTION`, `PARAMS`, and `async def run(ego, params)`. `PARAMS` maps every accepted argument name to a short description. The strings in that card are the parameter list. The table below uses those names. An ordinary call sets the main parameters. The card in the module lists the rest.

Load the directory with the actor:

```bash
python -m steward_roboscript actor --ego-api "$EGO_API" --skills plugins/roboscript/skillset ...
```

The episode offers the loaded skills as `skill_list` and `skill_call`. This directory has no manifest, so a `--body` filter does not drop any skill. Arguments are JSON objects and arrays. Lengths are metres, durations are seconds, and caller angles are radians.

## The design rule

The caller names the targets and the constraints. The skill measures the current state, moves when the request is resolved, and reports the evidence for each claim. When several tracks match and the caller's ordering does not pick one, the skill returns those candidates and their measured attributes.

The same three sentences are the rule behind the [standard](../skill_src/STANDARD.md) and the [contract](../skill_src/CONTRACT.md). A job changes by changing the call. The skill module stays as it is.

## The twenty-one skills

| Skill | Capability | Main parameters | Typical result |
| --- | --- | --- | --- |
| `locate_object` | Report every track that matches a selector. | `selector`, `count`, `explore`, `stations` | The matching tracks, or `ambiguous` or `unknown`. |
| `view_object` | Face a track or a map point and return the view. | `target` or `place`, `distance_m`, `scan`, `bearing`, `looks`, `clear_of` | Position and size of what is seen. |
| `pick_object` | Grasp each selected track, and set down a different track already in the hand. | `object`, `protected`, `attempts`, `support`, `clear_of`, `keep_contents` | `complete` when every track is held. `partial` leaves the rest in `remaining`. |
| `place_held` | Put the held track on a support and leave it there. | `support`, `settle`, `placement`, `heading`, `plan_only`, `fallback` | `complete` when the track has been released. |
| `transfer_object` | Move each requested track onto its destination. | `transfers`, or `object` and `destination`; `fit`, `relation`, `yaw_deg`, `keep_contents`, `attempts`, `fallback` | `complete`, or `partial` with the unfinished transfers in `remaining`. |
| `arrange_row` | Carry the selected pieces into one row on the support they already stand on. | `items`, `support`, `order`, `gap` | `complete` when a fresh look confirms the row. Otherwise `partial`. |
| `nest_objects` | Nest the selected pieces by measured opening and set them on a support. | `items`, `nest_label`, `support`, `source`, `place_rest`, `order` | The nest is on the support. With `place_rest`, the other pieces stand beside it. |
| `exchange_contents` | Exchange the loose contents of two containers through staging supports, then close both. | `containers`, `staging`, `operation`, `document` | `complete` when both containers are closed. |
| `inspect_interfaces` | Read the mating sites on one workpiece and list the loose parts and tools beside it. | `workpiece`, `parts`, `tool`, `document`, `refresh` | `complete` with the sites. The call does not pair a part to a site. |
| `grasp_tool` | Take the selected tool with the declared grip and check the held track. | `tool`, `grip`, `support` | `complete` when the held track is the tool. |
| `fasten_joint` | Seat fasteners into sites and drive them, including the look and the tool. | `workpiece`, `fastener`, `tool`, `support`, `assign`, `order`, `operation`, `document`, `items` | `complete`, or `partial` with the unfinished sites in `remaining`. |
| `attach_part` | Fasten the parts listed in a declared manual onto the workpiece, in that order. | `manual` or `steps`, `workpiece`, `support`, `tool`, `fastener` | `complete` when each joint has been checked. |
| `orient_for_access` | Turn or shift the workpiece so the requested face can be reached. | `workpiece`, `support`, `target` | `complete` when the requested posture is measured. |
| `move_base` | Drive the robot base to a map pose or ordered waypoints with residual verification and obstacle clearance. | `xy` or `waypoints`, `yaw_deg`/`yaw_rad`, `pos_tol_m`, `require_held`, `strict_clearance`, `remaining` | `complete` when all legs reach tolerance; `partial` returns remaining legs. |
| `set_opening` | Open or close a pullable drawer or cabinet door and verify the measured opening. | `target`, `state` (`open`/`closed`), `attempts` | `complete` when the opening matches the requested state. |
| `wipe_surface` | Wipe a support surface with a held implement using obstacle-clipped, margin-safe sweeps. | `support`, `strokes` or `region`, `implement`, `attempts`, `avoid_obstacles`, `remaining` | `complete` when all planned strokes succeed; `partial` returns `remaining`. |
| `tilt_held_container` | Tilt a held (or selected) container over a support along a requested axis or downward direction. | `support`, `container`, `axis`, `roll_rad`, `down_direction_deg`/`down_direction_rad`, `allow_regrasp` | `complete` when the tilt executes cleanly. |
| `survey_vantages` | Visit multiple obstacle-clear viewing vantages around an anchor (ring or frontage) or explicit list to observe occluded tracks. | `around` or `vantages`, `mode`, `selector`, `distance_m`, `count`, `stop_when_found`, `dwell_s` | `complete` with visited vantages and fresh matching tracks. |
| `pack_and_carry` | Pack items along a container centreline, carry the loaded container (optionally via waypoints), deliver, and optionally unload/return. | `container`, `items`, `destination`, `waypoints`, `destination_offset`, `unload`, `return_to` | `complete` when pack, delivery, and optional unload/return finish. |
| `patrol_stations` | Safely visit and visually inspect an ordered sequence of stations with wide obstacle clearance and divider detours. | `stations`, `standoff_m`, `clearance_m`, `clear_of`, `dwell_s`, `attempts`, `remaining` | `complete` with per-station fresh visible items; `partial` returns remaining stations. |
| `fulfill_order` | Execute an ordered multi-step transfer list strictly sequentially, with optional frontage scan beforehand and return navigation afterwards. | `steps`, `scan_structure`, `return_to`, `attempts`, `remaining` | `complete` when every ordered step (and optional return) finishes. |

`fit` on a transfer is `given`, `free`, `front`, or `centred`. `grip` on a tool is `across` or `square`. `settle` on a release is `reach`, `edge`, or `spread`. `order_by` on a selector is `nearest`, `farthest`, `largest`, `smallest`, `leftmost`, `rightmost`, `highest`, `lowest`, `highest_confidence`, or `least_uncertain`.

## Shared types

The contract defines the values that appear in more than one skill. A call that needs a current pose, a nominal drawing, or a permitted alternative uses these types.

- [Selector](../skill_src/CONTRACT.md#selector). An Ego id, or attribute filters combined with AND: `category`, `on`, `near`, `exclude`, `affordance`, `role`, and `min_confidence`. `order_by` ranks the matches. `of` is the reference for `nearest` and `farthest`. A plain string that contains `:` is an id. Any other plain string is one category.
- [Placement](../skill_src/CONTRACT.md#pose). `mode` is `free`, `centre`, `offset`, `xy`, or `relative`, with the frame that mode requires.
- [Constraints](../skill_src/CONTRACT.md#constraints). Clearance, edge clearance, approach side, upright handling, retries, and a time budget. They apply to the release, including a call that does not pass `placement`. A `relative` placement is resolved against its reference before that release. An unresolved reference is `ambiguous` or `unknown`, and nothing is moved.
- [Fallbacks](../skill_src/CONTRACT.md#fallbacks). An ordered list of `support`, `staging`, or `viewpoint` alternatives. The caller authorizes each one.
- [Declared document](../skill_src/CONTRACT.md#declared-document). A fixture drawing, a manual, a robot description, or a job specification, either inline or as a `ref` into a `documents` list. Nominal geometry and required relations live here. Live identities come from Ego.
- [Result](../skill_src/CONTRACT.md#result). `status` is `complete`, `partial`, `ambiguous`, `blocked`, or `unknown`. `facts` state what the evidence supports. `candidates` are the unresolved rows. `remaining` is the work still to do. `held_after` is the held Ego id, `null` when the hand is empty, or `"unknown"`. `ok` and `done` are true only for `complete`.

A fact's `kind` is `observed` for a current Ego report, `inferred` for a conclusion from measurements, `commanded` for a request or a receipt, or `previously_verified` for an earlier observation named in the source.

### A selector by category, with an order

`locate_object` returns one track when `count` is `one` and the order has a single best match. Distance is measured to the map point in `of`.

```json
{"selector": {"category": ["vessel", "bin"], "on": {"category": "bench"}, "order_by": "nearest", "of": {"frame": "map", "xy": [1.4, -0.2]}}, "count": "one", "explore": "auto"}
```

### A list-form call

`pick_object` accepts one selector or a list, in the caller's order. The same list shape is how `transfer_object` takes `transfers` and how `fasten_joint` takes `items`.

```json
{"object": [{"category": ["vessel"], "order_by": "nearest"}, {"category": ["bin"], "order_by": "nearest"}]}
```

### A partial result, then the follow-up

This transfer asks for two moves. Shared `fit`, `attempts`, and `relation` apply to every item.

```json
{"transfers": [{"object": {"category": ["vessel"], "on": {"category": ["bench"]}}, "destination": {"category": ["crate"], "order_by": "nearest"}}, {"object": {"category": ["parcel"], "on": {"category": ["pedestal"]}}, "destination": {"category": ["bin"], "order_by": "nearest"}}], "fit": "given", "attempts": 3, "relation": "on"}
```

When the first move is established and the second is not, the result is `partial`. `remaining` holds the unfinished items, with the shared fields copied onto each item. The first field, `next`, tells the caller to call again with that list.

```json
{"next": "This request is not finished, so call the same skill again with `remaining` passed unchanged.", "status": "partial", "message": "This request is not finished, so call the same skill again with `remaining` passed unchanged. The transfer stopped.", "ok": false, "done": false, "held_after": "e:12", "facts": [], "candidates": [], "remaining": [{"object": {"category": ["parcel"], "on": {"category": ["pedestal"]}}, "destination": {"category": ["bin"], "order_by": "nearest"}, "relation": "on", "fit": "given", "attempts": 3}]}
```

The follow-up passes `remaining` back as `transfers`.

```json
{"transfers": [{"object": {"category": ["parcel"], "on": {"category": ["pedestal"]}}, "destination": {"category": ["bin"], "order_by": "nearest"}, "relation": "on", "fit": "given", "attempts": 3}]}
```

`pick_object` returns the rest of its `object` list the same way. `fasten_joint` returns unfinished `{fastener, site, tool}` rows and accepts them back as `items`. A `partial` fastening result is returned after the call's own retries.

### An ambiguous result

`count` of `one` with no ordering asks for a single track. Two matches produce `ambiguous`. The rows below are a snapshot. The message is the one the skill builds for those rows: the choice, then the id, category, and map position that separate them.

```json
{"selector": {"category": "vessel", "on": {"category": "bench"}}, "count": "one"}
```

```json
{"next": "Choose among `candidates` and call the same skill again.", "status": "ambiguous", "message": "Choose among `candidates` and call the same skill again. Choose a candidate id or a decisive ordering. Candidates: e:4 vessel at 1.100, 0.400; e:5 vessel at 1.400, 0.200.", "ok": false, "done": false, "held_after": null, "facts": [], "candidates": [{"id": "e:4", "category": "vessel", "position": [1.1, 0.4, 0.8]}, {"id": "e:5", "category": "vessel", "position": [1.4, 0.2, 0.8]}], "remaining": ["select one candidate"]}
```

The next call names an id, or adds an `order_by` that has a unique best value. An id and attribute filters are not combined in one selector.

## Composing a job

A job sentence is a list of outcomes. Each outcome is one call. The nouns in that sentence become selectors. A place, a clearance, a grip, or a drawing becomes a placement, a constraint, a parameter, or a declared document.

A sentence that names a track and where it goes is one `transfer_object` call. That call finds the tracks. A sentence whose outcome is only a report, a view, a grasp, or a release uses `locate_object`, `view_object`, `pick_object`, or `place_held`. A row, a nest, or an exchange is one recipe call. Sites and fasteners are one `fasten_joint` call, with the drawing in `document`. Parts listed in a manual are one `attach_part` call. Turning a workpiece so a face can be reached is one `orient_for_access` call.

Take the sentence "Move the nearest vessel on the bench onto the nearest crate, then arrange every vessel on the crate into one row by base area." The first stage is the move.

```json
{"object": {"category": ["vessel"], "on": {"category": ["bench"]}, "order_by": "nearest"}, "destination": {"category": ["crate"], "order_by": "nearest"}, "fit": "free"}
```

The second stage is the row. `order` of `area` ranks base area from small to large. The item selector names the support the pieces already stand on.

```json
{"items": {"category": ["vessel"], "on": {"category": "crate"}}, "support": {"category": "crate"}, "order": "area"}
```

Read `status` before the next stage. On `partial`, call the same skill again and pass `remaining` in the parameter the card names. On `ambiguous`, choose an id or an order from the candidates, then call again. On `blocked` or `unknown`, the message names the missing measurement or the refused action.

## How generality is checked

`scripts/check_generality.py` scans each `skill.py` for scene knowledge that belongs in the call or in a declared document. The rules are the ones named in the [standard](../skill_src/STANDARD.md).

- **G1.** A colour word in executable code. The same word in a comment or docstring is **G1c**. G1 cannot be waived.
- **G2.** An object, category, fixture, part, furniture, or task identity in executable code. Comments and docstrings are **G2c**. A robot-interface name is listed apart and does not count.
- **G3.** A literal collection of two or more vocabulary names, or a string default that is a vocabulary name.
- **G4.** A number equal to a value stored in a declared document, or a literal map from a name to coordinates.
- **G5.** A known robot, link, joint, or gripper name. A robot-interface name does not count.
- **G6.** A task or stage word, or one of the phrases `call it with {}`, `call with {}`, `stage recipe`, and `does everything`, in the name, description, or parameter text.
- **G7.** A branch that cannot run, or a condition that is constantly false.

Every skill in this library is held to zero unwaived findings. A waiver is a comment on the flagged line, or on the line above it:

```python
# generality: allow G4 - minimum width used when spacing neighbours, not a declared site coordinate
```

The comment names the rule and the reason. The report lists each waived finding. Run the commands from the plugin root.

```bash
python scripts/check_generality.py --report
python scripts/check_generality.py --check
```

`--report` prints counts, frequent terms, waivers, and interface names. `--check` is the default. It exits with an error when a skill is over its limit. For this library the limit is zero unwaived findings.

## Building

Shared definitions live under `skill_src/lib/`. `skill_src/SHARED.json` lists the definitions each skill receives. Every skill in this library receives the contract fragments under `skill_src/lib/contract/`. The loader reads `skillset/<name>/skill.py`, which contains those definitions inline.

Edit a shared definition in `skill_src/lib/`, and edit skill-specific logic in the skill module. From the plugin root:

```bash
python scripts/build_skillset.py --check
python scripts/build_skillset.py --write
```

`--check` is the default. It compares the mapped spans, compiles the modules, and writes nothing. `--write` copies the mapped spans into the modules after that check succeeds.
