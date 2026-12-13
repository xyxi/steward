# General skill contract

General skills accept caller-selected targets, constraints and alternatives. They identify live objects from Ego and report the evidence for their results. Each skill keeps `async def run(ego, params) -> dict` and declares its accepted arguments and defaults in the string-valued `PARAMS` card.

- [Selectors](#selector)
- [Placement](#pose)
- [Constraints and fallbacks](#constraints)
- [Declared documents](#declared-document)
- [Results and evidence](#result)
- [Locate an object](#locate_object)
- [Migrate existing calls](#migration)

Structured arguments use JSON objects and arrays. An object-valued argument can also be a string containing a JSON object. Supply finite numbers and actual JSON booleans. Unrecognized fields, invalid values, and missing required arguments produce a skill error that names the offending field. Lengths are in metres, durations in seconds, and angles supplied by the caller in radians. The `map` frame is Ego's current estimated map.

## Selector

| Field | Type and meaning |
| --- | --- |
| `id` | Current Ego ID. Choose this form when the specific track is already known. It can be combined with ordering only. |
| `category` | String or nonempty list of exact Ego labels. A list accepts any member. Use `min_confidence` to admit supported secondary labels from `categories`. |
| `on` | Selector for the support. A track must be on one of the matching supports. |
| `on_evidence` | With `on`, `reported` by default: the reported support wins when it is a candidate, and a track standing on a candidate's top still matches when it is not. `allow_inferred` also allows footprint inference when the track has no reported support. |
| `near` | Object with `of` (Selector or MapPoint) and nonnegative `radius_m`. An inclusive planar distance from at least one eligible reference. An object cannot satisfy proximity to itself. |
| `exclude` | Array of ineligible Ego IDs. |
| `affordance` | String or nonempty list of exact values from Ego's string-valued `affordances`. A list accepts any member. |
| `role` | String or nonempty list of exact values from Ego's `role`. A list accepts any member. |
| `color` | String or nonempty list of exact caller words. A list accepts any member. Only tracks that report a colour match. A missing, null, or blank colour does not match. Colour is the caller's word and may be missing. |
| `min_confidence` | Number from 0 through 1. Applies to the best requested category probability and, when requested, the role confidence. Both must meet the threshold when both filters are supplied. Without either label filter, applies to `categoryConfidence`. |
| `order_by` | `nearest`, `farthest`, `largest`, `smallest`, `leftmost`, `rightmost`, `highest`, `lowest`, `highest_confidence`, or `least_uncertain`. |
| `of` | Selector or MapPoint for `nearest` or `farthest`. Defaults to the robot's current map position. A selector reference must resolve to one track for distance ordering. |

A **MapPoint** has the following fields.

| Field | Type and meaning |
| --- | --- |
| `frame` | `map`. |
| `xy` | Array of two finite numbers, `[x, y]` in metres. |

A MapPoint at the map origin is `{"frame":"map","xy":[0,0]}`. A point 1.4 m along +x and 0.2 m along −y is `{"frame":"map","xy":[1.4,-0.2]}`. Use a point when coordinates are known in the current estimated map. Use a selector when the reference should follow a live object.

Attribute filters combine with AND. An empty selector enumerates eligible tracks. Each track with reported `existence` below 0.5 is omitted. An absent measurement cannot meet a filter that needs it. A `color` filter matches a track only when that track reports a colour and at least one reported word is requested. A track whose colour is a list matches when any reported word is requested. A track with no colour attribute, a null colour, or a blank colour does not match a selector that asks for one. Colour is the caller's word and may be missing. Category matching without a confidence threshold uses `category`. With a threshold, secondary labels qualify only when Ego reports a positive probability that reaches it. The helper reads one snapshot, and references can nest up to four selector levels. With no ordering on an `on` or `near.of` selector all its candidates are eligible. With ordering, the reference must resolve to one candidate.

`on` uses Ego's support ID when that support is a candidate. When the reported support is not a candidate, a track still matches a candidate whose top it stands on: the track has a vertical size, its centre lies over the yaw-oriented footprint with a 0.05 m margin, its bottom is at most 0.06 m under that top, and its centre is at most 0.4 m above the top. With `allow_inferred`, a track with no reported support can also match a support whose footprint contains the track centre and whose centre is at most 0.02 m above the track centre. A reported support that is itself a candidate takes precedence over geometry.

`resolve_selector(summary, selector)` returns `candidates` (all matching Ego rows), `selected` (the chosen row or null), and `supports` (matches keyed by candidate ID, with evidence kinds). Ordering measures planar distance, footprint area (`extentM`, then `sizeM`), map x from smaller to larger for leftmost, map z for height, requested-label confidence, or `uncertaintyM`. When several tracks match, selection requires a supplied order, a strictly best value and the measurements needed to compare every match. Tied and unrankable rows remain in the list. With no order, list position carries no selection priority.

A selector may also be a plain string. A string that contains `:` is an Ego id. Any other string that is not a JSON object or array is one category label. A JSON object string is the object it encodes.

`resolve_observed` resolves a selector against one snapshot. When nothing matches and the scene is unobserved, it looks around once, then visits up to four room stops while a named support is still absent, then looks closer at each support named by a nested selector whose object is not tracked yet, and resolves again. Companions passed together share that one search, so every selector of a request is resolved after the same look. A track that is already tracked, on a different support, does not start another search. The scene counts as observed only when the selector names an id and the snapshot already contains a sighted track: `lastSeenAgoS` is finite and existence is at least 0.5. An id missing from a sighted snapshot is reported missing without another search. Objects standing on a support are tracked after that support has been viewed. Locate and the transport skills use this search, so the caller does not make a separate locate call first.

```json
{"id":"e:12"}
```

```json
{"category":["cup","mug"],"min_confidence":0.3,"on":{"id":"e:3"},"exclude":["e:8"],"order_by":"nearest","of":{"frame":"map","xy":[1.4,-0.2]}}
```

Use a recent ID for a particular load. Supply the exact labels Ego reports when looking for a category or a role. Request an ordering when several objects genuinely satisfy the instruction and the ordering can choose among them. A new snapshot after motion can contain different track IDs.

### Candidate attributes

| Ego fields | Meaning and availability |
| --- | --- |
| `id`, `category`, `categoryConfidence`, `categories`, `role`, `roleConfidence`, `existence` | Track ID and estimates of its labels, role and existence. The category distribution may omit specific labels. A role can be null. |
| `position`, `yawDeg`, `uncertaintyM`, `sizeM`, `extentM`, `lastSeenAgoS` | Map position, yaw in degrees, planar uncertainty in metres, collision dimensions with margin, estimated dimensions without that margin, and track age. `extentM` can be null. Estimates can be stale or approximate. |
| `on`, `affordances`, `color`, `appearance` | Support ID or null, string affordances (possibly empty), nullable colour and nullable face sample summary. |
| `screwHoles`, `orientation`, `fasteningEvidence`, `unsupported`, `openingM`, `frontDeg`, `frontHalfM`, `graspAssociation`, `placementEvidence` | Conditional measurements or beliefs. A missing field leaves that attribute unavailable. `openingM` applies to drawers. |

Ideal detections, their relabelled variant, and RGB-D with either supplied masks or robot-side segmentation expose the same summary fields. A mode can supply different category beliefs and pose precision. `observe()` gives a separate visibility report. Use summary rows for track IDs. Hole entries in summary can carry `id`, `p`, `n`, `frame`, `source` and `through`. `screw_holes(id)` adds map geometry as `worldP` and `worldN` alongside `bodyP`, `upDot` and `facing`. Read the hole source and `tipSource` before relying on `holesFaceUp`.

## Pose

| Field | Type and meaning |
| --- | --- |
| `mode` | `free` leaves XY open. `centre` uses the support centre. `offset` applies a local XY offset to the support. `xy` supplies map coordinates. `relative` applies a local XY offset to another track. |
| `frame` | `map` for `free` or `xy`, `support` for `centre` or `offset`, `object` for `relative`. |
| `support` | Selector, required for `centre` and `offset`. |
| `xy` | Two-element `[x, y]` in metres, required for `xy`. |
| `offset` | Two-element local `[dx, dy]` in metres, required for `offset` and `relative`. |
| `of` | Reference Selector, required for `relative`. |
| `yaw_rad` | Optional yaw about +z in the named frame. Omit it to leave yaw open. |

Local axes rotate by the reference track's `yawDeg` about its reported centre. `resolve_placement(summary, pose)` reports `ambiguous` when it needs a more specific reference and `unknown` when necessary measurements are absent. On successful coordinate resolution its Result includes `pose` with `frame: "map"`, `xy`, `yaw_rad`, and `reference_id`. Open values are null. The action skill owns support height, fit, occupancy, reachability, clearance and execution checks.

```json
{"mode":"centre","frame":"support","support":{"id":"e:3"}}
```

```json
{"mode":"relative","frame":"object","of":{"id":"e:12"},"offset":[0.18,0],"yaw_rad":0}
```

Use free placement when the caller is indifferent within the destination and constraints. Use centre or offset for a support-relative request. Use a map point for a measured coordinate or a relative pose for alignment with another object.

## Constraints

| Field | Type and meaning |
| --- | --- |
| `clearance_m` | Minimum additional gap to other objects, nonnegative, default 0. |
| `edge_clearance_m` | Minimum distance from the placed footprint to a support edge, nonnegative, default 0. |
| `approach_side` | `auto` (default), `front`, `back`, `left`, or `right`. Explicit sides use the target's applicable front frame. |
| `keep_upright` | Boolean. True requires preserving upright orientation during the operation. Default false leaves orientation to the operation. |
| `max_retries` | Nonnegative integer counting retries after the first attempt. Default 0. |
| `time_budget_s` | Positive caller budget in elapsed seconds, or null (default) to use the skill and host limits. |

Constraints apply to motion skills that accept them, including any permitted fallback. Native feasibility and risk limits still apply. A skill that cannot establish a required approach frame or meet a constraint reports the unresolved requirement.

```json
{}
```

```json
{"clearance_m":0.04,"edge_clearance_m":0.025,"approach_side":"front","keep_upright":true,"max_retries":2,"time_budget_s":60}
```

Choose clearances and retry limits appropriate to the job. Request an approach side only if the job specifies one and the task can establish a front frame.

## Fallbacks

The `fallback` argument is an ordered array and defaults to empty when the card allows omission. Each alternative has these fields.

| Field | Type and meaning |
| --- | --- |
| `kind` | `support` for an alternate destination, `staging` for temporary placement, or `viewpoint` for a place to view from. |
| `selector` | Required Selector for `support` and `staging`. For `viewpoint`, an optional gaze target. |
| `pose` | Optional Pose for `support` and `staging`. Required non-free Pose for `viewpoint`. |

The caller authorizes the alternatives in priority order. The action skill resolves current tracks, checks each alternative against the operative constraints, and reports the actual outcome. Staging leaves the requested delivery outstanding.

```json
[{"kind":"support","selector":{"category":"tray","order_by":"nearest"}},{"kind":"staging","selector":{"id":"e:7"}}]
```

```json
[{"kind":"viewpoint","pose":{"mode":"xy","frame":"map","xy":[1.2,0.4]},"selector":{"id":"e:12"}}]
```

Supply an alternate support when it satisfies the job. Supply a staging place when the operation may safely stop there with work remaining. Supply a viewpoint when the caller has a specific place from which to acquire evidence.

## Declared document

| Envelope field | Type and meaning |
| --- | --- |
| `kind` | `fixture` drawing, `manual` including a BOM, `robot` description, or `job` specification. |
| `id`, `revision` | Nonempty strings identifying the document and a specific revision within its kind. |
| `issuer` | Nonempty string naming the responsible source. |
| `units` | `SI`. Payload orientation values use radians where represented as angles. |
| `frame` | Nonempty name of the declared coordinate frame, for example a workpiece or robot link frame. |
| `payload` | Object with the data required by the consuming operation. The common helper checks JSON values and finite numbers. Each operation validates the records it uses. |

A **Document reference** has one field, `ref`. Its value has exactly `kind`, `id` and `revision`, with the same types as the envelope. `resolve_document(value, documents, kind=...)` accepts an inline envelope or resolves an exact reference from the caller-supplied array of envelopes. References must match exactly one entry. The helper resolves data in memory.

```json
{"kind":"fixture","id":"panel","revision":"2","issuer":"Manufacturer","units":"SI","frame":"panel_body","payload":{"features":[{"id":"entry","point":[0.06,0.04,0.01],"axis":[0,0,1]}]}}
```

```json
{"kind":"job","id":"mount-panel","revision":"1","issuer":"Operator","units":"SI","frame":"panel_body","payload":{"workpiece_role":"panel","required_site_ids":["entry"]}}
```

References to those envelopes are `{"ref":{"kind":"fixture","id":"panel","revision":"2"}}` and `{"ref":{"kind":"job","id":"mount-panel","revision":"1"}}`. Give an inline document for a one-off call or an exact reference when supplying a set of related documents. A document can name roles, design geometry or required relations. Bind live identities, poses and occupancy from Ego.

## Result

| Field | Type and meaning |
| --- | --- |
| `next` | First field. One sentence that says what to do before any other request. The same sentence is the first sentence of `message`. |
| `status` | `complete` when the requested outcome is established, `partial` when some requested work was established and some remains, `ambiguous` when a required choice is unresolved, `blocked` when a known precondition or feasible action is unavailable, or `unknown` when available evidence cannot establish the state. |
| `facts` | Array of Fact objects. |
| `candidates` | Array of candidate attribute objects. When a choice is unresolved, the message identifies what the rows represent. |
| `remaining` | Array of strings describing decisions, observations or operations still required. |
| `held_after` | Current held Ego ID, null when Ego reports an empty hand, or `"unknown"` when unavailable. |
| `message` | Nonempty description. The first sentence is `next`. Skill-specific detail follows it. |
| `ok`, `done` | Booleans inside the skill result. Both are true for `complete` only. |

The Hub's enclosing `ok` indicates whether the skill returned a result. Use the inner `status` and `facts` to decide whether the requested outcome is established. The stage judge evaluates its own conditions.

| Fact field | Type and meaning |
| --- | --- |
| `claim` | Nonempty string stating what the evidence supports. |
| `kind` | `observed` for a current report from Ego, `inferred` for a conclusion from measurements, `commanded` for a request or receipt, or `previously_verified` for a verification from an identified earlier observation. |
| `source` | Object with a nonempty `method` and any identifying fields available, such as `id`, `support_id`, `t` or a job ID. |

```json
{"next":"This request is finished and must not be repeated; when it completes the work you were given, report that now to whoever gave the job (for example with your stage-report tool), before any other request or move, because a later request may undo it and the work is checked when it is reported.","status":"complete","message":"This request is finished and must not be repeated; when it completes the work you were given, report that now to whoever gave the job (for example with your stage-report tool), before any other request or move, because a later request may undo it and the work is checked when it is reported. Placement verified.","ok":true,"done":true,"held_after":null,"facts":[{"claim":"Ego reports e:12 on e:3.","kind":"observed","source":{"method":"ego.summary","id":"e:12","support_id":"e:3","t":12.5}}],"candidates":[],"remaining":[]}
```

```json
{"next":"Choose among `candidates` and call the same skill again.","status":"ambiguous","message":"Choose among `candidates` and call the same skill again. Choose a support by ID.","ok":false,"done":false,"held_after":"e:12","facts":[{"claim":"Both footprints fit the measured space.","kind":"inferred","source":{"method":"ego.summary","t":12.5}}],"candidates":[{"id":"e:3"},{"id":"e:4"}],"remaining":["select one support"]}
```

Read `status`, not the wording of `message`, to decide whether to continue. Use the source to judge whether a fact is fresh enough. A controller can report receiving a command before any independent evidence confirms its physical effect. On `complete`, report the request now, before any other request or move, and do not repeat it: a later request may undo it, and the work is checked when it is reported. On `partial`, the request is not finished; call the same skill again with `remaining` passed unchanged. On `blocked`, what was achieved stays as it is, the listed step could not be done within the skill's own retries, repeating the same request repeats the same attempts, and the caller reports what was achieved. On `ambiguous`, choose among `candidates` and call again. On `unknown`, nothing was changed. An ambiguous result also names the measurement that distinguishes the candidates.

## locate_object

| Parameter | Type and meaning |
| --- | --- |
| `selector` | Required Selector. The search omits the currently held object. |
| `count` | `all` by default. Use `one` to require a single match or decisive ordering. |
| `explore` | `auto` by default to look around when a match is missing. `always` looks around before selecting. `never` reads the current state only. |
| `stations` | Optional array of support Selectors. The result's `stations` maps each matched object's ID to all matching support IDs. These checks can use inferred footprints, recorded as inferred facts. |

All matching rows are returned even when `count: "one"` and an order selects one. `selected` is its Ego ID or null. Reports with no matches use `unknown`, or `ambiguous` with support candidates when a closer view requires one support and several qualify. `explored`, `surveyed` and `looked` describe the viewing calls made during the search. With `explore: "auto"` a miss on an unobserved scene uses the search in `resolve_observed`. A plain string selector is accepted as described under Selector. A completed search reports the tracks matching the available Ego snapshot.

```json
{"selector":{"category":"cup"},"explore":"never"}
```

```json
{"selector":{"category":"cup","on":{"id":"e:3"},"order_by":"largest"},"count":"one","stations":[{"id":"e:3"}]}
```

Use `count: "all"` to compare candidates. Use `count: "one"` when a subsequent action needs one binding. If a closer view cannot choose a support, supply its ID or a decisive order.

## Migration

A deployed call `{"category":"cup","on":"table","near":[1,2],"stations":["table","counter"],"exclude":["e:7"],"explore":"auto"}` becomes the following.

```json
{
  "selector": {
    "category":"cup",
    "on":{"category":"table"},
    "on_evidence":"allow_inferred",
    "order_by":"nearest",
    "of":{"frame":"map","xy":[1,2]},
    "exclude":["e:7"]
  },
  "count":"one",
  "stations":[{"category":"table"},{"category":"counter"}],
  "explore":"auto"
}
```

Keep the old explore mode. Normalize a comma-separated `stations` or `exclude` value to an array first. An old `near` point was a preference, so use distance ordering. Use the new `near` filter only when the caller supplies a maximum distance. If the old caller used an alias, give the reported labels, roles or IDs. Where the old skill ranked by an implicit label score, choose an explicit order such as `highest_confidence`, or resolve the returned alternatives. Read the matched attributes from `candidates`, the bound ID from `selected`, and any station from the returned support IDs.

For a specific transfer, pass the old load and destination IDs as selectors. Map a source category to the load's `on` selector, a planar offset to an offset Pose in the support frame, and an authorized alternate destination to the `fallback` list. A transfer list may carry shared `fit`, `attempts` and `relation` beside `transfers`. Those values apply to every item, and an item field overrides the shared value. Do not also pass `object` or `destination` beside `transfers`. For fastening and assembly, put nominal site geometry and required part relationships in the fixture drawing or manual, then select the live workpiece, fastener and tool separately.
