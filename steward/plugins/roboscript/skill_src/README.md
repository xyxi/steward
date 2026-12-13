# Shared skill sources

Edit skill-specific Python in `skillset/<skill>/skill.py`. Edit shared definitions in `skill_src/lib/` and declared fixture or kit literals in `skill_src/declarations/`. The robot loads the deployed skill modules directly.

## Shared definitions and literals

[SHARED.json](SHARED.json) maps skill names to shared spans. Skills with no shared spans have no map entry. Each deployed module supplies the globals named in its fragment module docstrings.

| Field | Reference | Deployed span |
| --- | --- | --- |
| `include` | `lib/geometry/planar.py::_d` | One top-level function, async function, or class, including its decorators. |
| `block` | `lib/contract/selector.py::defaults` | The lines from the block's first assignment through its last assignment. The paired labels live in the fragment file. |
| `literal` | `LAYOUT` → `declarations/fixtures/screw_board.json#LAYOUT` | One top-level assignment to the named target. |

The [fixture](declarations/fixtures/screw_board.json) and [kit](declarations/kits/toy_kits.json) declarations store values in `data`. Arrays become Python tuples, including singletons, and object keys retain their order. Assignments use compact formatting by default. The declaration's optional `style` object selects `one-per-line` by data key for objects that need one entry per line.

Shared helpers can carry fixture and robot-body assumptions. In `lib/fastening/`, `cobot_board.py` assumes a screw-board and boss prototype, `clearance.py` assumes arm and driver dimensions and a docking distance, and `ego_calls.py` relies on the Cobot gripper-link names.

Deployed skills still contain task-, fixture-, and robot-specific logic. The span map keeps the mapped code and literals synchronized with one maintained source each.

## Check and update

Run these commands from the plugin root.

```sh
python scripts/build_skillset.py --check
python scripts/build_skillset.py --write
```

`--check` is the default. It locates spans via the Python AST, compares complete lines byte for byte, and shows a unified diff for the first mismatch. The check also compiles the rendered modules and rejects missing or unused references and unmapped duplicate definitions. Use UTF-8 and LF line endings.

To change a shared span, edit its fragment under `skill_src/lib/` or its literal under `skill_src/declarations/` and run `--write`. The command validates the rendered skill set before replacing any files. Each replacement is atomic. After an interrupted process, remove any leftover `.skillset-build-*` staging files from skill directories and rerun `--write`.

An update changes the digest of each affected skill. Re-accept those skills before updating their [manifest](../skillset/MANIFEST.json) entries.

To share a definition, put its complete top-level definition in the appropriate fragment module and add its reference to each receiving skill's `include` list in [SHARED.json](SHARED.json). Each receiving module must contain a top-level definition of that name. Map any sibling definitions the helper uses, then run `--write` and `--check`.

The summary counts lines in canonical definitions and the places they appear. It also reports the total deployed definition lines and the duplicate lines beyond one copy per definition. Blocks and literal assignments are outside these counts.

## Scope catalogue

[SCOPE.json](SCOPE.json) lists the catalogue role (`layer`) as `core` for a core verb, `family` for a family operation, or `recipe` for a stage recipe. The runtime card's `LAYER` is a separate field declared in the deployed module.

`specificity` describes applicability as `general`, `family-limited`, or `fixture-or-kit-bound`. `family` names the skill's domain. Where present, `bodies` gives the manifest's robot-body restrictions.

`tasks` lists the task plans that reach the skill through static calls with literal skill names. `planned` gives its roadmap target. The catalogue links to [SHARED.json](SHARED.json) for span ownership.
