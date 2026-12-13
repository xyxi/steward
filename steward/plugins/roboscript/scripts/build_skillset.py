#!/usr/bin/env python3
"""Check or update shared spans in the deployed skill modules."""

from __future__ import annotations

import argparse
import ast
from collections import Counter, defaultdict
from dataclasses import dataclass
from difflib import diff_bytes, unified_diff
from io import BytesIO
from itertools import accumulate
import json
import math
import os
from pathlib import Path
import shutil
import stat
import sys
from tempfile import NamedTemporaryFile
import tokenize

ROOT = Path(__file__).resolve().parents[1]
DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
ASSIGNMENTS = (ast.Assign, ast.AnnAssign, ast.AugAssign)


def read_json(path):
    def object_from_pairs(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError(f"{path}: duplicate JSON key")
        return result

    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=object_from_pairs)


def assignment_names(node):
    if not isinstance(node, ASSIGNMENTS):
        return []
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    return [item.id for target in targets for item in ast.walk(target)
            if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Store)]


class PythonFile:
    """Index top-level statements and locate whole-line byte spans."""

    def __init__(self, path, source):
        self.path, self.source = path, source
        source.decode("utf-8")
        self.offsets = [0, *accumulate(map(len, source.splitlines(keepends=True)))]
        self.body = ast.parse(source, filename=str(path)).body
        self.definitions, self.assignments = defaultdict(list), defaultdict(list)
        decorators = self.decorator_lines()
        self.starts = {}
        for node in self.body:
            if isinstance(node, DEFINITIONS):
                self.definitions[node.name].append(node)
                starts = [next(decorators) for _ in node.decorator_list]
                self.starts[node] = starts[0] if starts else node.lineno
            for name in assignment_names(node):
                self.assignments[name].append(node)

    def tokens(self):
        return tokenize.tokenize(BytesIO(self.source).readline)

    def decorator_lines(self):
        at_start = True
        for token in self.tokens():
            if token.type in (tokenize.ENCODING, tokenize.NL, tokenize.COMMENT, tokenize.DEDENT):
                continue
            if at_start and token.string == "@" and token.start[1] == 0:
                yield token.start[0]
            at_start = token.type == tokenize.NEWLINE

    def span(self, first, last=None):
        last = first if last is None else last
        start, end = self.starts.get(first, first.lineno), last.end_lineno
        if start > last.lineno or first.col_offset or any(
            node is not last and node.lineno == end and node.col_offset >= last.end_col_offset
            for node in self.body
        ):
            raise ValueError(f"{self.path}:{start}: shared span must cover whole lines in order")
        return self.offsets[start - 1], self.offsets[end]

    def unique(self, index, name):
        nodes = index.get(name, [])
        if len(nodes) != 1:
            raise ValueError(f"{self.path}: expected one top-level {name}, found {len(nodes)}")
        return nodes[0]

    def blocks(self):
        opened = None
        for token in self.tokens():
            if token.type != tokenize.COMMENT or token.start[1] != 0:
                continue
            marker, _, label = token.string.partition(" ")
            if marker not in ("#@begin", "#@end"):
                continue
            if marker == "#@begin" and opened is None and label.isidentifier():
                opened = label, token.start[0]
            elif marker == "#@end" and opened and label == opened[0]:
                nodes = [node for node in self.body if opened[1] < node.lineno < token.start[0]]
                if not nodes or nodes[0].lineno != opened[1] + 1 or nodes[-1].end_lineno != token.start[0] - 1:
                    raise ValueError(f"{self.path}::{label}: block must start and end on whole statements")
                first, last = (assignment_names(node) for node in (nodes[0], nodes[-1]))
                if len(first) != 1 or len(last) != 1:
                    raise ValueError(f"{self.path}::{label}: block endpoints need one assignment target each")
                start, end = self.span(nodes[0], nodes[-1])
                yield label, Fragment(self.source[start:end], (first[0], last[0]))
                opened = None
            else:
                raise ValueError(f"{self.path}:{token.start[0]}: unmatched block label {label}")
        if opened:
            raise ValueError(f"{self.path}::{opened[0]}: unclosed block")


@dataclass(frozen=True)
class Fragment:
    source: bytes
    targets: tuple[str, ...]
    requires: frozenset[str] = frozenset()


def load_fragments(source_dir, *, include_contract=False):
    fragments, owners = {}, {}
    for path in sorted((source_dir / "lib").rglob("*.py")):
        relative = path.relative_to(source_dir).as_posix()
        if not include_contract and relative.startswith("lib/contract/"):
            continue
        module = PythonFile(path, path.read_bytes())
        entries = [("block", name, block) for name, block in module.blocks()]
        for name in module.definitions:
            node = module.unique(module.definitions, name)
            start, end = module.span(node)
            loads = {item.id for item in ast.walk(node) if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Load)}
            siblings = (loads & module.definitions.keys()) - {name}
            requires = frozenset(f"{relative}::{sibling}" for sibling in siblings)
            entries.append(("include", name, Fragment(module.source[start:end], (name,), requires)))
        if not entries:
            raise ValueError(f"{relative}: no fragments")
        for kind, name, fragment in entries:
            ref = kind, f"{relative}::{name}"
            if not fragment.source.endswith(b"\n"):
                raise ValueError(f"{ref[1]}: fragment must end with a line terminator")
            if ref in fragments:
                raise ValueError(f"{ref[1]}: duplicate fragment")
            if fragment.source in owners:
                raise ValueError(f"{ref[1]}: identical fragment also defined by {owners[fragment.source]}")
            fragments[ref] = fragment
            owners[fragment.source] = ref[1]
    return fragments


def label_roles():
    """Exact vocabulary term to the role name stored in a skill's ``labels.json``."""
    path = ROOT / "skill_src/generality/label_roles.json"
    roles = read_json(path)
    if not isinstance(roles, dict) or any(
        not isinstance(key, str) or not isinstance(role, str) for key, role in roles.items()
    ):
        raise ValueError(f"{path}: expected a string-to-string map")
    return roles


def python_literal(value):
    """Serialize JSON arrays as tuples and retain object order.

    A string that is an exact key of ``label_roles.json`` is emitted as ``LABELS["role"]`` so the
    deployed assignment stays free of that vocabulary term. Every other string stays a literal.
    """
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        return "{" + ", ".join(f"{python_literal(k)}: {python_literal(v)}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        items = ", ".join(map(python_literal, value))
        return "(" + items + ("," if len(value) == 1 else "") + ")"
    if isinstance(value, str):
        role = label_roles().get(value)
        if role is not None:
            return f"LABELS[{json.dumps(role, ensure_ascii=False)}]"
        return json.dumps(value, ensure_ascii=False)
    if value is None or type(value) in (bool, int) or (type(value) is float and math.isfinite(value)):
        return repr(value)
    raise ValueError("expected a finite JSON-native value")


def literal_assignment(name, value, style="compact"):
    if style == "one-per-line" and isinstance(value, dict):
        rows = "".join(f"    {python_literal(k)}: {python_literal(v)},\n" for k, v in value.items())
        return f"{name} = {{\n{rows}}}\n".encode("utf-8")
    if style != "compact":
        raise ValueError(f"invalid literal style {style!r} for this value")
    return f"{name} = {python_literal(value)}\n".encode("utf-8")


def load_literals(source_dir):
    literals = {}
    for path in sorted((source_dir / "declarations").rglob("*.json")):
        declaration = read_json(path)
        styles = declaration.get("style", {})
        for key, value in declaration["data"].items():
            ref = f"{path.relative_to(source_dir).as_posix()}#{key}"
            style = styles.get(key, "compact")
            try:
                literal_assignment(key, value, style)
            except ValueError as exc:
                raise ValueError(f"{ref}: {exc}") from exc
            literals[ref] = value, style
        try:
            python_literal(declaration)
        except ValueError as exc:
            raise ValueError(f"{path}: {exc}") from exc
    return literals


def render(module, entry, fragments, literals, uses):
    replacements, includes = [], set()
    if entry.keys() - {"include", "block", "literal"}:
        raise ValueError(f"{module.path}: unknown shared span kind")
    included_refs = set(entry.get("include", []))
    for kind in ("include", "block"):
        for ref in entry.get(kind, []):
            if (kind, ref) not in fragments:
                raise ValueError(f"{module.path}: unknown {kind} {ref}")
            fragment = fragments[kind, ref]
            index = module.definitions if kind == "include" else module.assignments
            nodes = [module.unique(index, name) for name in fragment.targets]
            replacements.append((*module.span(nodes[0], nodes[-1]), fragment.source))
            uses[kind, ref] += 1
            if kind == "include":
                name = fragment.targets[0]
                if name in includes:
                    raise ValueError(f"{module.path}: {name} is mapped more than once")
                includes.add(name)
                if missing := fragment.requires - included_refs:
                    raise ValueError(f"{module.path}: {ref} requires {', '.join(sorted(missing))}")
    for name, ref in entry.get("literal", {}).items():
        if ref not in literals:
            raise ValueError(f"{module.path}: unknown declaration {ref}")
        node = module.unique(module.assignments, name)
        if not isinstance(node, ast.Assign) or len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
            raise ValueError(f"{module.path}: {name} needs a standalone assignment")
        replacements.append((*module.span(node), literal_assignment(name, *literals[ref])))
    result, boundary = module.source, len(module.source)
    for start, end, source in sorted(replacements, reverse=True):
        if end > boundary:
            raise ValueError(f"{module.path}: overlapping shared spans")
        if module.source[start:end] != source:
            result = result[:start] + source + result[end:]
        boundary = start
    compile(result, str(module.path), "exec")
    return result, includes


def check_ownership(modules, fragments):
    normalized = {(item.targets[0], b"".join(item.source.split()))
                  for (kind, _), item in fragments.items() if kind == "include"}
    copies = defaultdict(set)
    unmapped = []
    for module, includes in modules:
        for name, nodes in module.definitions.items():
            for node in nodes:
                start, end = module.span(node)
                code = module.source[start:end]
                copies[code].add(module.path)
                if name not in includes:
                    unmapped.append((module.path, node, code))
    for path, node, code in unmapped:
        if len(copies[code]) > 1 or (node.name, b"".join(code.split())) in normalized:
            raise ValueError(f"{path}:{node.lineno}: unmapped duplicate definition {node.name}")


def replace_files(pending):
    """Stage replacements and originals before installing any changed file."""
    temporary, staged, installed = set(), {}, []

    def stage(path, source=None):
        with NamedTemporaryFile(prefix=".skillset-build-", dir=path.parent, delete=False) as output:
            temp = Path(output.name)
            temporary.add(temp)
            if source is not None:
                output.write(source)
        if source is None:
            shutil.copy2(path, temp)
        else:
            temp.chmod(stat.S_IMODE(path.stat().st_mode))
        return temp

    try:
        for path, source in pending.items():
            staged[path] = stage(path, source), stage(path)
        for path, (replacement, _) in staged.items():
            os.replace(replacement, path)
            installed.append(path)
    except BaseException as exc:
        failures = []
        for path in reversed(installed):
            backup = staged[path][1]
            try:
                os.replace(backup, path)
            except OSError as error:
                temporary.remove(backup)
                failures.append(f"{path}: original retained at {backup}: {error}")
        if failures:
            raise OSError(f"{exc}\n" + "\n".join(failures)) from exc
        raise
    finally:
        for path in temporary:
            path.unlink(missing_ok=True)


def build(root, *, write):
    source_dir = root / "skill_src"
    skillset = root / "skillset"
    if skillset.is_symlink() or not skillset.is_dir():
        raise ValueError(f"{skillset}: expected a real skillset directory")
    shared = read_json(source_dir / "SHARED.json")
    names = shared.keys()
    actual = {path.name for path in skillset.iterdir() if path.is_dir() or path.is_symlink()}
    if actual != names or shared.keys() - names:
        raise ValueError(f"unknown skills: {sorted((actual | shared.keys()) - names)}, missing skills: {sorted(names - actual)}")
    fragments = load_fragments(source_dir, include_contract=True)
    literals = load_literals(source_dir)
    required = {key for key in fragments if key[1].startswith("lib/contract/")}
    if not required:
        raise ValueError(f"{source_dir}/lib/contract: no shared contract fragments")
    pending, uses, modules = {}, Counter(), []
    for name in sorted(names):
        path = skillset / name / "skill.py"
        if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
            raise ValueError(f"{path}: expected a regular skill file in a real skill directory")
        module = PythonFile(path, path.read_bytes())
        entry = shared.get(name, {})
        mapped = {(kind, ref) for kind in ("include", "block") for ref in entry.get(kind, [])}
        missing = sorted(ref for _, ref in required - mapped)
        if missing:
            raise ValueError(f"{path}: missing contract fragments: {', '.join(missing)}")
        result, includes = render(module, entry, fragments, literals, uses)
        if result != module.source:
            if not write:
                relative = path.relative_to(root).as_posix()
                for line in diff_bytes(unified_diff, module.source.splitlines(keepends=True),
                                       result.splitlines(keepends=True), f"a/{relative}".encode("utf-8"),
                                       f"b/{relative}".encode("utf-8")):
                    sys.stdout.buffer.write(line if line.endswith(b"\n") else line + b"\n\\ No newline at end of file\n")
                return 1
            pending[path] = result
            module = PythonFile(path, result)
        modules.append((module, includes))
    for kind, ref in sorted(required - uses.keys()):
        raise ValueError(f"{ref}: unused {kind} fragment")
    check_ownership(modules, fragments)
    if write:
        replace_files(pending)
    counts = {ref: len(item.source.splitlines()) for ref, item in fragments.items()
              if ref[0] == "include" and ref in uses}
    lines = sum(counts.values())
    copies = sum(uses[ref] * count for ref, count in counts.items())
    print(f"skillset: {lines} lines of shared definitions are kept identical in {sum(uses[ref] for ref in counts)} places "
          f"from one source ({copies} deployed lines, {copies - lines} duplicate lines beyond the first copies).")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="compare mapped spans (default)")
    mode.add_argument("--write", action="store_true", help="update changed mapped spans")
    args = parser.parse_args()
    try:
        return build(ROOT, write=args.write)
    except SyntaxError as exc:
        print(f"{exc.filename}:{exc.lineno}: {exc.msg}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, tokenize.TokenError) as exc:
        print(exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
