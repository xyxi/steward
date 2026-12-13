#!/usr/bin/env python3
"""Inventory statically detectable scene dependencies in robot skills."""

from __future__ import annotations

import argparse
import ast
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from io import BytesIO
import json
import math
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
import tokenize


PLUGIN = Path(__file__).resolve().parents[1]
SOURCE = PLUGIN / "skill_src"
BASELINE = SOURCE / "GENERALITY_BASELINE.json"
VOCABULARY = SOURCE / "generality" / "vocabulary.json"
HOST = PLUGIN.parents[1] / "src" / "steward"
FACADE = PLUGIN / "src" / "steward_roboscript" / "skills" / "api.py"
RULES = ("G1", "G1c", "G2", "G2c", "G3", "G4", "G5", "G6", "G7", "G8")
INTERFACE_RULES = {"G2", "G3", "G5"}
ROUTE = re.compile(r"/(?:ego|skill|clock)/[A-Za-z0-9_./-]*")
IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
FIELD_GROUP = re.compile(r"[A-Za-z0-9_,\s.\[\]?'\"`:-]*")
IDENTITIES = ("objects", "categories", "fixtures", "parts", "furniture", "tasks")
SECTIONS = ("colours", *IDENTITIES, "robots")
CARD_FIELDS = {"NAME", "DESCRIPTION", "PARAMS"}
CARD_PHRASES = {
    phrase: re.compile(r"(?<!\w)" + r"\s+".join(map(re.escape, phrase.split())) + r"(?!\w)", re.I)
    for phrase in ("call it with {}", "call with {}", "stage recipe", "does everything")
}
WAIVER = re.compile(r"#\s*generality:\s*allow\s+(G[1-8]c?)\s*-\s*(\S.*)\Z")
WORD = re.compile(r"[^\W_]+")
DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)

# Indices, unit fractions and common tuning values are weak evidence even when
# present in a declaration. In particular 0.03 and 0.05 are also routine margins
# and motion steps. Compare magnitudes so signed counterparts share exclusions.
# A named coordinate map remains detectable regardless of its component values.
TUNING_VALUES = frozenset({
    0, 0.001, 0.005, 0.01, 0.02, 0.03, 0.04, 0.05,
    0.1, 0.2, 0.25, 0.5, 1, 2, 3, 4, 5, 10, 100, 1000,
})
GEOMETRY_REL_TOL = 1e-6


@dataclass(frozen=True)
class Finding:
    """One rule on one physical source line."""

    line: int
    rule: str
    text: str
    words: tuple[str, ...]
    waiver: str | None


@dataclass(frozen=True)
class Skill:
    """The source line count and findings for a deployed module."""

    name: str
    path: str
    lines: int
    findings: list[Finding]
    interface: list[Finding]
    declared_labels: list

    def counts(self):
        return Counter(finding.rule for finding in self.findings if finding.waiver is None)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def json_text(value):
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def words(value):
    return tuple(WORD.findall(value.casefold()))


class Terms:
    """Match contiguous whole words, including underscore-separated tokens."""

    def __init__(self, entries, excluded_contexts=()):
        self.by_first = defaultdict(list)
        for entry in sorted(set(entries)):
            parts = words(entry)
            self.by_first[parts[0]].append((parts, entry))
        self.contexts = Terms(excluded_contexts) if excluded_contexts else None

    def hits(self, value):
        matches = list(WORD.finditer(value))
        parts = tuple(match[0].casefold() for match in matches)
        excluded = set()
        if self.contexts is not None:
            excluded = {start for _, start in self.contexts.hits(value)}
        return [
            (entry, matches[index].start())
            for index, first in enumerate(parts)
            for term, entry in self.by_first.get(first, ())
            if parts[index:index + len(term)] == term
            and (entry != "table" or index == 0 or matches[index - 1].start() not in excluded)
        ]

    def matches(self, value):
        return {entry for entry, _ in self.hits(value)}


def declaration_files():
    return sorted((SOURCE / "declarations").rglob("*.json"))


def nested_values(value):
    yield value
    if isinstance(value, dict):
        for child in value.values():
            yield from nested_values(child)
    elif isinstance(value, list):
        for child in value:
            yield from nested_values(child)


def near(left, right):
    try:
        return math.isclose(left, right, rel_tol=GEOMETRY_REL_TOL, abs_tol=0)
    except OverflowError:
        return left == right


def geometry_values():
    values = set()
    for path in declaration_files():
        declaration = read_json(path)
        data = declaration.get("data", declaration) if isinstance(declaration, dict) else declaration
        for value in nested_values(data):
            if type(value) in (int, float) and not any(near(abs(value), n) for n in TUNING_VALUES):
                values.add(value)
    return sorted(values)


def skill_paths(root):
    return sorted(root.glob("*/skill.py"))


def doc_nodes(tree):
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, *DEFINITIONS)) and ast.get_docstring(node, clean=False) is not None:
            yield node.body[0].value


def assigned_fields(node):
    if isinstance(node, ast.Assign):
        targets = node.targets
    elif isinstance(node, ast.AnnAssign):
        targets = [node.target]
    else:
        return set()
    return {target.id for target in targets if isinstance(target, ast.Name)}


def string_value(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _label_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate label key {key}")
        result[key] = value
    return result


def declared_labels(skill_py, named):
    """Roles declared in ``labels.json``, in file order. Absent file means no declarations.

    The file is a flat object of role names to strings. ``terms`` are vocabulary hits in the
    JSON text of that value. They are not findings.
    """
    path = skill_py.parent / "labels.json"
    if not path.is_file():
        return []
    try:
        document = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_label_pairs)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f"{path}: {exc}") from exc
    if not isinstance(document, dict):
        raise ValueError(f"{path}: labels.json must be a JSON object of strings")
    rows = []
    for key, value in document.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise ValueError(f"{path}: labels.json must be a JSON object of strings")
        rows.append({
            "role": key,
            "value": value,
            "terms": sorted(named.matches(json.dumps(value, ensure_ascii=False))),
        })
    return rows


def label_lookup_ids(tree):
    """Nodes that form a ``LABELS["role"]`` chain. Their text is not a finding."""
    skipped = set()
    for node in ast.walk(tree):
        keys = []
        current = node
        while isinstance(current, ast.Subscript):
            if not isinstance(current.slice, ast.Constant) or not isinstance(current.slice.value, str):
                break
            keys.append(current.slice)
            current = current.value
        else:
            if keys and isinstance(current, ast.Name) and current.id == "LABELS":
                skipped.add(id(node))
                skipped.add(id(current))
                skipped.update(map(id, keys))
    return skipped


def number_value(node):
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        value = number_value(node.operand)
        if value is not None:
            return -value if isinstance(node.op, ast.USub) else value
    return None


def is_coordinate(node):
    return (
        isinstance(node, (ast.Tuple, ast.List))
        and len(node.elts) in (2, 3)
        and all(number_value(item) is not None for item in node.elts)
    )


def coordinate_entries(node):
    if isinstance(node, ast.Dict):
        entries = zip(node.keys, node.values)
    elif isinstance(node, ast.Tuple) and len(node.elts) == 2:
        entries = [node.elts]
    else:
        return
    for key, coordinate in entries:
        if string_value(key) is None or not is_coordinate(coordinate):
            continue
        # A zero offset field in an options dictionary is an identity translation.
        if isinstance(node, ast.Dict) and key.value == "offset" and all(
            number_value(item) == 0 for item in coordinate.elts
        ):
            continue
        yield key


def literal_entries(node):
    if isinstance(node, ast.Dict):
        return [*node.keys, *node.values]
    if isinstance(node, (ast.List, ast.Set, ast.Tuple)):
        return node.elts
    return []


def string_positions(node, source_lines, tokens_by_line):
    """Associate parts of an implicitly concatenated string with source lines."""
    if node.lineno == node.end_lineno:
        return [(0, node.lineno)]
    positions = []
    offset = 0
    for line in range(node.lineno, node.end_lineno + 1):
        for token in tokens_by_line[line]:
            start = len(source_lines[line - 1][:token.start[1]].encode())
            end = len(source_lines[token.end[0] - 1][:token.end[1]].encode())
            if (line, start) < (node.lineno, node.col_offset):
                continue
            if (token.end[0], end) > (node.end_lineno, node.end_col_offset):
                continue
            try:
                value = ast.literal_eval(token.string)
            except (SyntaxError, ValueError):
                # Formatted fragments can only be located to their AST span.
                return [(0, node.lineno)]
            if isinstance(value, str):
                for index, piece in enumerate(value.splitlines(keepends=True)):
                    positions.append((offset, min(line + index, token.end[0])))
                    offset += len(piece)
    return positions or [(0, node.lineno)]


def default_expressions(node):
    if isinstance(node, ast.arguments):
        yield from node.defaults
        yield from node.kw_defaults
    if (
        isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get" and len(node.args) == 2
    ):
        # A dict-style default is a fallback regardless of the parameter variable name.
        yield node.args[1]
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        yield from node.values[1:]


def always_false_helper(node):
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or node.decorator_list:
        return False
    body = node.body[1:] if ast.get_docstring(node) is not None else node.body
    return (
        len(body) == 1 and isinstance(body[0], ast.Return)
        and isinstance(body[0].value, ast.Constant) and body[0].value.value is False
    )


class DeadTests(ast.NodeVisitor):
    """Find constant-false conditions and direct calls to simple false helpers."""

    def __init__(self):
        self.scopes = []
        self.findings = []

    def visit_scope(self, node):
        # Only infer direct, unambiguous definitions. Ignore aliases, attributes,
        # closures with further rebinding and declarations hidden in branches.
        symbols = defaultdict(list)
        pending = list(node.body)
        while pending:
            item = pending.pop()
            if isinstance(item, (*DEFINITIONS, ast.Lambda)):
                if not isinstance(item, ast.Lambda):
                    symbols[item.name].append(item)
                continue
            if isinstance(item, ast.Name) and isinstance(item.ctx, (ast.Store, ast.Del)):
                symbols[item.id].append(item)
            if isinstance(item, ast.alias):
                symbols[item.asname or item.name.split(".")[0]].append(item)
            if isinstance(item, ast.ExceptHandler) and item.name:
                symbols[item.name].append(item)
            pending.extend(ast.iter_child_nodes(item))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for item in ast.iter_child_nodes(node.args):
                if isinstance(item, ast.arg):
                    symbols[item.arg].append(item)
        scope = {
            name: bindings[0] if (
                len(bindings) == 1 and bindings[0] in node.body and always_false_helper(bindings[0])
            ) else None
            for name, bindings in symbols.items()
        }
        self.scopes.append(scope)
        for statement in node.body:
            self.visit(statement)
        self.scopes.pop()

    visit_Module = visit_scope
    visit_FunctionDef = visit_scope
    visit_AsyncFunctionDef = visit_scope

    def visit_ClassDef(self, node):
        # Methods do not close over the class namespace. Class-body conditions
        # still need to be checked without assuming any class-local binding.
        for statement in node.body:
            self.visit(statement)

    def visit_Lambda(self, node):
        # Lambda bindings are independent of the enclosing scope.
        return

    def false_reason(self, node):
        if isinstance(node, ast.Constant):
            if node.value is False:
                return "False"
            if type(node.value) in (int, float) and node.value == 0:
                return "0"
        awaited = isinstance(node, ast.Await)
        call = node.value if awaited else node
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name):
            for scope in reversed(self.scopes):
                if call.func.id in scope:
                    binding = scope[call.func.id]
                    if binding is not None and isinstance(binding, ast.AsyncFunctionDef) == awaited:
                        return call.func.id
                    return None
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
            for value in node.values:
                reason = self.false_reason(value)
                if reason is not None:
                    return reason
        return None

    def visit_condition(self, node):
        reason = self.false_reason(node.test)
        if reason is not None:
            self.findings.append((node.test.lineno, reason))
        for child in ast.iter_child_nodes(node):
            if child is not node.test or reason is None:
                self.visit(child)

    visit_If = visit_condition
    visit_IfExp = visit_condition
    visit_While = visit_condition

    def visit_BoolOp(self, node):
        if isinstance(node.op, ast.And) and any(
            isinstance(value, ast.Constant) and value.value is False for value in node.values
        ):
            self.findings.append((node.lineno, "False"))
        self.generic_visit(node)


def parse_python(path):
    source = path.read_bytes()
    return ast.parse(source, filename=str(path))


def string_constants(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        yield node.value
    elif isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        for item in node.elts:
            yield from string_constants(item)


def module_string_tables(tree):
    tables = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
            continue
        values = tuple(string_constants(node.value))
        if values and isinstance(node.value, (ast.Tuple, ast.List, ast.Set)):
            tables[node.targets[0].id] = values
    return tables


def brace_contents(text):
    stack = []
    for index, character in enumerate(text):
        if character == "{":
            stack.append(index + 1)
        elif character == "}" and stack:
            start = stack.pop()
            yield text[start:index]


def documented_fields(text):
    """Dictionary keys named in a docstring, not prose that happens to sit inside braces."""
    fields = set()
    if not text:
        return fields
    # Parameter and error notes name inputs, not keys of the returned dictionary.
    text = re.sub(r"^[ \t]*:(?:param|raises|rtype|type)\b.*?(?=\n[ \t]*:|\n\s*\n|\Z)", "", text, flags=re.S | re.M)
    for group in brace_contents(text):
        if "{" in group or "}" in group or FIELD_GROUP.fullmatch(group) is None:
            continue
        quoted = re.findall(r"""["'`]([A-Za-z_][A-Za-z0-9_]*)["'`]\s*:""", group)
        bare = re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*)\b\s*:", group)
        if quoted or bare:
            fields.update(quoted)
            fields.update(bare)
            continue
        cleaned = re.sub(r"\[[^\]]*\]", "", group).replace("...", ",")
        parts = [part.strip().rstrip("?:") for part in cleaned.split(",")]
        named = [part for part in parts if part]
        if named and all(IDENT.fullmatch(part) for part in named):
            fields.update(named)
    for match in re.finditer(r"(?::returns:|^[ \t]*Returns\b)(.*?)(?:\n[ \t]*:|\n\s*\n|\Z)", text, re.S | re.M):
        fields.update(re.findall(r"``([A-Za-z_][A-Za-z0-9_]*)``", match.group(1)))
    return {field for field in fields if IDENT.fullmatch(field) and field not in {"or", "and"}}


def function_body(node):
    skip = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
    pending = list(node.body if isinstance(node, (*DEFINITIONS, ast.Module)) else [node.body])
    while pending:
        item = pending.pop()
        if isinstance(item, skip):
            continue
        yield item
        pending.extend(ast.iter_child_nodes(item))


def dict_keys_of(function, tables):
    keys = set()
    for node in function_body(function):
        if isinstance(node, ast.Dict):
            keys.update(key.value for key in node.keys
                        if isinstance(key, ast.Constant) and isinstance(key.value, str))
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store):
            value = string_value(node.slice)
            if value is not None:
                keys.add(value)
        elif isinstance(node, ast.DictComp) and node.generators:
            keys.update(iter_strings(node.generators[0].iter, tables))
    return keys


def iter_strings(node, tables):
    if isinstance(node, ast.Name):
        return tables.get(node.id, ())
    return tuple(string_constants(node))


# Calls whose result dictionary is merged into a response. Ambiguous names are followed only
# from this set, so a planner that shares a name with a route handler is not walked.
AMBIGUOUS_RESULT_CALLS = frozenset({"to_dict", "joints_of"})
ASSIGNED_RESULT_CALLS = frozenset({
    "to_dict", "joints_of", "gripper_pose", "face_colour_stats", "compute_face_match",
})
SKIP_CALLS = frozenset({
    "dict", "list", "set", "tuple", "len", "min", "max", "round", "sorted", "enumerate",
    "zip", "map", "any", "all", "sum", "abs", "range", "str", "int", "float", "bool",
    "isinstance", "getattr", "hasattr", "reversed", "filter", "iter", "next", "super",
})
HELPER_LINE_LIMIT = 250


def _producing_calls(node):
    """The call that produces a value, through a conditional or ``.items()`` / ``.keys()``."""
    if node is None:
        return []
    if isinstance(node, ast.Await):
        return _producing_calls(node.value)
    if isinstance(node, ast.Attribute) and node.attr in {"items", "keys"}:
        return _producing_calls(node.value)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in {"items", "keys"}:
        return _producing_calls(node.func.value)
    if isinstance(node, ast.Call):
        name = call_name(node)
        return [] if name in SKIP_CALLS else [node]
    if isinstance(node, ast.IfExp):
        return _producing_calls(node.body) + _producing_calls(node.orelse)
    if isinstance(node, ast.BoolOp):
        return [call for value in node.values for call in _producing_calls(value)]
    if isinstance(node, ast.NamedExpr):
        return _producing_calls(node.value)
    return []


def builder_calls(function):
    """Calls whose keys belong to the value this function returns.

    Follows a returned call, a ``**`` spread, the iterable of a dictionary comprehension, and a
    helper assigned to a name that the function then returns. Other calls stay put.
    """
    found = []
    returned = set()
    for node in function_body(function):
        if isinstance(node, ast.Return) and node.value is not None:
            found.extend(_producing_calls(node.value))
            if isinstance(node.value, ast.Name):
                returned.add(node.value.id)
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if key is None and value is not None:
                    found.extend(_producing_calls(value))
        elif isinstance(node, ast.DictComp):
            for generator in node.generators:
                found.extend(_producing_calls(generator.iter))
    for node in function_body(function):
        value = None
        target = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target, value = node.targets[0].id, node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            target, value = node.target.id, node.value
        if target not in returned or value is None:
            continue
        for call in _producing_calls(value):
            name = call_name(call)
            if name and (name.startswith("_") or name in ASSIGNED_RESULT_CALLS):
                found.append(call)
    return found


def expression_keys(node, tables):
    """String keys of a dictionary expression, including spreads and comprehensions."""
    if isinstance(node, ast.Dict):
        keys = set()
        for key, value in zip(node.keys, node.values):
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                keys.add(key.value)
            elif key is None and value is not None:
                keys |= expression_keys(value, tables)
        return keys
    if isinstance(node, ast.DictComp):
        keys = set()
        for generator in node.generators:
            keys.update(iter_strings(generator.iter, tables))
        return keys
    if isinstance(node, ast.IfExp):
        return expression_keys(node.body, tables) | expression_keys(node.orelse, tables)
    if isinstance(node, ast.BoolOp):
        keys = set()
        for value in node.values:
            keys |= expression_keys(value, tables)
        return keys
    return set()


def returned_keys(function, tables):
    """Keys of the dictionaries this function returns or spreads into a result."""
    keys = set()
    for node in function_body(function):
        if isinstance(node, ast.Return) and node.value is not None:
            keys |= expression_keys(node.value, tables)
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if key is None and value is not None:
                    keys |= expression_keys(value, tables)
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store):
            value = string_value(node.slice)
            if value is not None:
                keys.add(value)
    return keys


def call_name(node):
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _class_body_functions(statements):
    """Functions defined directly in a class body, including inside top-level if/else branches."""
    for stmt in statements:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield stmt
        elif isinstance(stmt, ast.If):
            yield from _class_body_functions(stmt.body)
            yield from _class_body_functions(stmt.orelse)


def class_of(tree, function):
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and function in _class_body_functions(node.body):
            return node.name
    return None


def index_functions(paths):
    """Map a function name to the modules and classes that define it."""
    found = defaultdict(list)
    tables = {}
    for path in paths:
        tree = parse_python(path)
        local = module_string_tables(tree)
        tables[path] = local
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found[node.name].append((path, class_of(tree, node), node, local))
    return found, tables


def resolve_functions(name, definitions, prefer, module_level):
    choices = definitions.get(name, ())
    if module_level:
        modules = [item for item in choices if item[1] is None]
        return modules if len(modules) == 1 else []
    if prefer is not None:
        owned = [item for item in choices if item[1] == prefer]
        if owned:
            return owned
    if len(choices) == 1:
        return list(choices)
    if name in AMBIGUOUS_RESULT_CALLS:
        return [item for item in choices if item[1] is not None]
    return []


def result_fields(function, definitions, seen, depth, whole):
    marker = id(function)
    if marker in seen or depth < 0:
        return set()
    _, owner, node, tables = function
    if not whole and (node.end_lineno or node.lineno) - node.lineno > HELPER_LINE_LIMIT:
        return set()
    seen.add(marker)
    documented = documented_fields(ast.get_docstring(node, clean=False))
    fields = (dict_keys_of(node, tables) if whole else returned_keys(node, tables)) | documented
    for call in builder_calls(node):
        name = call_name(call)
        if name is None:
            continue
        for target in resolve_functions(name, definitions, owner, isinstance(call.func, ast.Name)):
            fields |= result_fields(target, definitions, seen, depth - 1, False)
    return fields


def facade_paths(tree):
    paths = set()
    for node in ast.walk(tree):
        value = string_value(node)
        if value is not None:
            paths.update(ROUTE.findall(value))
    return paths


def _annotated_class(function, name):
    if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return None
    arguments = function.args
    for arg in [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]:
        if arg.arg == name and isinstance(arg.annotation, ast.Name):
            return arg.annotation.id
    return None


def route_targets(tree, paths):
    """``(class, method)`` pairs a facade route invokes on ``self`` or a typed ``runtime``."""
    found = set()

    class Visitor(ast.NodeVisitor):
        def __init__(self):
            self.classes = []
            self.functions = []

        def visit_ClassDef(self, node):
            self.classes.append(node.name)
            self.generic_visit(node)
            self.classes.pop()

        def visit_FunctionDef(self, node):
            self.functions.append(node)
            self.generic_visit(node)
            self.functions.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Dict(self, node):
            for key, value in zip(node.keys, node.values):
                if not isinstance(key, ast.Tuple) or len(key.elts) != 2:
                    continue
                route = string_value(key.elts[1])
                if route not in paths:
                    continue
                body = value.body if isinstance(value, ast.Lambda) else value
                for call in ast.walk(body):
                    if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
                        continue
                    receiver = call.func.value
                    if not isinstance(receiver, ast.Name):
                        continue
                    if receiver.id == "self" and self.classes:
                        found.add((self.classes[-1], call.func.attr))
                    elif receiver.id == "runtime":
                        owner = next(
                            (kind for func in reversed(self.functions)
                             if (kind := _annotated_class(func, "runtime"))),
                            None,
                        )
                        if owner:
                            found.add((owner, call.func.attr))
            self.generic_visit(node)

    Visitor().visit(tree)
    return found


def public_methods(tree, class_name):
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            return {
                item.name for item in node.body
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and not item.name.startswith("_")
            }
    return set()


def literal_skill_names(tree):
    names = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Subscript):
            continue
        if not isinstance(node.value.value, ast.Name) or node.value.value.id != "Literal":
            continue
        names.update(value for value in string_constants(node.value.slice) if IDENT.fullmatch(value))
    return names


def compared_skill_names(tree):
    names = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare) or not isinstance(node.left, ast.Name) or node.left.id != "skill":
            continue
        for operator, comparator in zip(node.ops, node.comparators):
            if isinstance(operator, (ast.Eq, ast.In)):
                names.update(value for value in string_constants(comparator) if IDENT.fullmatch(value))
    return names


def known_skill_names(text):
    names = set()
    for match in re.finditer(r"unknown skill[^\n]*known:[ \t]+([A-Za-z0-9_, ]+)", text):
        names.update(part.strip() for part in match.group(1).split(",") if IDENT.fullmatch(part.strip()))
    return names


def typescript_skill_names(text):
    names = set()
    for match in re.finditer(r"skill:\s*\{[^}\n]*enum:\s*\[([^\]]+)\]", text):
        names.update(re.findall(r"['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]", match.group(1)))
    return names


def discover_interface():
    """Names of the facade, the result fields it documents or builds, and registered primitives."""
    facade = parse_python(FACADE)
    methods = public_methods(facade, "EgoApi")
    paths = facade_paths(facade)
    host_sources = sorted(path for path in (HOST / "ego").rglob("*.py")) if (HOST / "ego").is_dir() else []
    plugin_sources = sorted((PLUGIN / "src").rglob("*.py"))
    host_definitions, _ = index_functions(host_sources)
    targets = set()
    for path in [*host_sources, *plugin_sources]:
        targets.update(route_targets(parse_python(path), paths))
    methods.update(name for _owner, name in targets)
    fields = set()
    seen = set()
    for owner, name in targets:
        for definition in host_definitions.get(name, ()):
            if definition[1] == owner:
                fields |= result_fields(definition, host_definitions, seen, 3, True)
    for node in ast.walk(facade):
        if isinstance(node, ast.ClassDef) and node.name == "EgoApi":
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    fields |= documented_fields(ast.get_docstring(item, clean=False))
                    for child in ast.walk(item):
                        if isinstance(child, ast.Subscript):
                            value = string_value(child.slice)
                            if value is not None and IDENT.fullmatch(value):
                                fields.add(value)
    primitives = set()
    for path in plugin_sources:
        tree = parse_python(path)
        primitives.update(literal_skill_names(tree))
        primitives.update(compared_skill_names(tree))
    for path in host_sources:
        text = path.read_text(encoding="utf-8")
        primitives.update(known_skill_names(text))
        primitives.update(compared_skill_names(parse_python(path)))
    catalogue = HOST.parents[1] / "dsh" / "packages" / "dsh-tool-ego" / "src" / "index.ts"
    if catalogue.is_file():
        primitives.update(typescript_skill_names(catalogue.read_text(encoding="utf-8")))
    keep = IDENT.fullmatch
    return {
        "methods": sorted(name for name in methods if keep(name) and not name.startswith("_")),
        "fields": sorted(name for name in fields if keep(name)),
        "primitives": sorted(name for name in primitives if keep(name) and not name.startswith("_")),
    }


def suggest_interface(vocabulary):
    """Names present in the facade and the code it calls, but absent from the interface section."""
    found = discover_interface()
    section = vocabulary.get("interface") or {}
    missing = []
    for kind in ("methods", "fields", "primitives"):
        known = set(section.get(kind) or ())
        missing.extend({"kind": kind, "name": name} for name in found[kind] if name not in known)
    return missing


def stored_names(target):
    if isinstance(target, ast.Name):
        yield target.id
    elif isinstance(target, (ast.Tuple, ast.List)):
        for item in target.elts:
            yield from stored_names(item)
    elif isinstance(target, ast.Starred):
        yield from stored_names(target.value)


def _alias_name(node):
    """Name copied by an assignment. ``ego = _Guard(ego)`` still names the Ego API."""
    if isinstance(node, ast.Name):
        return node.id
    if (
        isinstance(node, ast.Call)
        and not node.keywords
        and len(node.args) == 1
        and isinstance(node.func, ast.Name)
        and node.func.id == "_Guard"
        and isinstance(node.args[0], ast.Name)
    ):
        return node.args[0].id
    return None


class _ScopeBindings(ast.NodeVisitor):
    """Assignments in one function, without entering a nested function, class or comprehension."""

    def __init__(self):
        self.stores = defaultdict(list)
        self.loads = []
        self.nested = []
        self.comprehensions = []

    def visit_FunctionDef(self, node):
        self.stores[node.name].append(None)
        self.nested.append(node)
        for decorator in node.decorator_list:
            self.visit(decorator)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        self.stores[node.name].append(None)
        for statement in node.body:
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.nested.append(statement)
            elif isinstance(statement, ast.ClassDef):
                self.visit_ClassDef(statement)

    def visit_Lambda(self, node):
        self.nested.append(node)

    def _comprehension(self, node):
        self.comprehensions.append(node)
        if node.generators:
            self.visit(node.generators[0].iter)

    visit_ListComp = _comprehension
    visit_SetComp = _comprehension
    visit_GeneratorExp = _comprehension
    visit_DictComp = _comprehension

    def visit_Assign(self, node):
        alias = _alias_name(node.value)
        for target in node.targets:
            if isinstance(target, ast.Name):
                self.stores[target.id].append(alias)
            else:
                for name in stored_names(target):
                    self.stores[name].append(None)
        self.visit(node.value)

    def visit_AnnAssign(self, node):
        if node.value is None:
            return
        alias = _alias_name(node.value)
        if isinstance(node.target, ast.Name):
            self.stores[node.target.id].append(alias)
        else:
            for name in stored_names(node.target):
                self.stores[name].append(None)
        self.visit(node.value)

    def visit_NamedExpr(self, node):
        if isinstance(node.target, ast.Name):
            self.stores[node.target.id].append(_alias_name(node.value))
        self.visit(node.value)

    def visit_AugAssign(self, node):
        for name in stored_names(node.target):
            self.stores[name].append(None)
        self.visit(node.value)

    def visit_For(self, node):
        for name in stored_names(node.target):
            self.stores[name].append(None)
        self.visit(node.iter)
        for statement in [*node.body, *node.orelse]:
            self.visit(statement)

    def visit_ExceptHandler(self, node):
        if node.name:
            self.stores[node.name].append(None)
        self.generic_visit(node)

    def visit_With(self, node):
        for item in node.items:
            if item.optional_vars is not None:
                for name in stored_names(item.optional_vars):
                    self.stores[name].append(None)
            self.visit(item.context_expr)
        for statement in [*node.body, *node.orelse]:
            self.visit(statement)

    def visit_Import(self, node):
        for alias in node.names:
            self.stores[alias.asname or alias.name.split(".")[0]].append(None)

    def visit_ImportFrom(self, node):
        for alias in node.names:
            if alias.name != "*":
                self.stores[alias.asname or alias.name].append(None)

    def visit_Delete(self, node):
        for target in node.targets:
            for name in stored_names(target):
                self.stores[name].append(None)

    def visit_Name(self, node):
        if isinstance(node.ctx, ast.Load):
            self.loads.append(node)


def _parameters(arguments):
    names = [item.arg for item in [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]]
    if arguments.vararg is not None:
        names.append(arguments.vararg.arg)
    if arguments.kwarg is not None:
        names.append(arguments.kwarg.arg)
    return names


def _ego_locals(parameters, stores, outer):
    local = set(parameters) | set(stores)
    banned = {name for name, kinds in stores.items() if any(kind is None for kind in kinds)}
    ego = {name for name in parameters if name == "ego"} - banned

    def is_ego(name):
        if name in local:
            return name in ego
        return outer(name)

    changed = True
    while changed:
        changed = False
        for name, kinds in stores.items():
            if name in banned or name in ego or not kinds:
                continue
            if all(kind is not None and is_ego(kind) for kind in kinds):
                ego.add(name)
                changed = True
    return local, ego


def _comprehension_loads(node, is_ego):
    targets = set()
    found = set()
    for index, generator in enumerate(node.generators):
        targets.update(stored_names(generator.target))
        if index == 0:
            for item in ast.walk(generator.iter):
                if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Load) and is_ego(item.id):
                    found.add(id(item))
    for item in ast.walk(node):
        if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Load) and item.id not in targets and is_ego(item.id):
            found.add(id(item))
    return found


def ego_load_ids(tree):
    """Name loads bound to a function parameter named ego, or to an alias assigned from one."""
    found = set()

    def walk(node, outer):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            return
        bindings = _ScopeBindings()
        arguments = node.args
        if isinstance(node, ast.Lambda):
            bindings.visit(node.body)
        else:
            for statement in node.body:
                bindings.visit(statement)
        local, ego = _ego_locals(_parameters(arguments), bindings.stores, outer)

        def is_ego(name, local=local, ego=ego):
            if name in local:
                return name in ego
            return outer(name)

        for load in bindings.loads:
            if is_ego(load.id):
                found.add(id(load))
        for comprehension in bindings.comprehensions:
            found.update(_comprehension_loads(comprehension, is_ego))
        for child in bindings.nested:
            walk(child, is_ego)

    for statement in tree.body:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            walk(statement, lambda name: False)
        elif isinstance(statement, ast.ClassDef):
            for child in statement.body:
                walk(child, lambda name: False)
    return found


def attribute_start(node):
    return node.end_lineno, node.end_col_offset - len(node.attr)


CHANNEL_NAMES = frozenset({"r", "g", "b"})


def _channel_targets(node):
    """Names unpacked together as r, g and b."""
    targets = node.targets if isinstance(node, ast.Assign) else []
    if isinstance(node, ast.AnnAssign):
        targets = [node.target]
    found = set()
    for target in targets:
        if not isinstance(target, ast.Tuple) or len(target.elts) != 3:
            continue
        names = [elt.id for elt in target.elts if isinstance(elt, ast.Name)]
        if len(names) == 3 and set(names) == CHANNEL_NAMES:
            found.update(names)
    return found


def channel_thresholds(tree):
    """Lines where a numeric comparison uses channels unpacked as r, g, b."""
    found = defaultdict(set)

    def body_nodes(node):
        for child in getattr(node, "body", ()):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                continue
            yield from ast.walk(child)

    def scan(node):
        channels = set()
        for child in body_nodes(node):
            channels.update(_channel_targets(child))
        if channels:
            for child in body_nodes(node):
                if not isinstance(child, ast.Compare):
                    continue
                used = {item.id for item in ast.walk(child) if isinstance(item, ast.Name)}
                hit = used & channels
                if not hit:
                    continue
                constants = [
                    item for item in ast.walk(child)
                    if isinstance(item, ast.Constant) and type(item.value) in (int, float)
                ]
                if constants:
                    found[child.lineno].update(hit)
        for child in getattr(node, "body", ()):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                scan(child)
            elif isinstance(child, ast.ClassDef):
                for item in child.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        scan(item)

    for child in tree.body:
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scan(child)
        elif isinstance(child, ast.ClassDef):
            for item in child.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    scan(item)
    return found


class Scanner:
    """Scan Python syntax and source text without importing a skill."""

    def __init__(self, vocabulary):
        self.colours = Terms(vocabulary["colours"])
        table_contexts = vocabulary["notes"]["table_context_prefixes"]
        self.identities = Terms(
            (entry for section in IDENTITIES for entry in vocabulary[section]), table_contexts
        )
        self.robots = Terms(vocabulary["robots"])
        self.exact_robots = set(vocabulary["notes"]["literal_only_robot_names"])
        self.tasks = Terms(vocabulary["tasks"])
        self.named = Terms(
            (entry for section in SECTIONS for entry in vocabulary[section]), table_contexts
        )
        interface = vocabulary.get("interface") or {}
        self.methods = set(interface.get("methods") or ())
        self.fields = set(interface.get("fields") or ())
        self.primitives = set(interface.get("primitives") or ())
        self.dimensions = geometry_values()

    def scan(self, path, root):
        source = path.read_bytes()
        encoding = tokenize.detect_encoding(BytesIO(source).readline)[0]
        lines = source.decode(encoding).splitlines()
        tree = ast.parse(source, filename=str(path))
        label_ids = label_lookup_ids(tree)
        labels = declared_labels(path, self.named)
        docs = set(doc_nodes(tree))
        doc_lines = {line for doc in docs for line in range(doc.lineno, doc.end_lineno + 1)}
        card_nodes = set()
        for statement in tree.body:
            if isinstance(statement, ast.Expr) and statement.value in docs:
                card_nodes.add(statement.value)
            if assigned_fields(statement) & CARD_FIELDS and statement.value is not None:
                card_nodes.update(
                    node for node in ast.walk(statement.value)
                    if string_value(node) is not None
                )

        ego_loads = ego_load_ids(tree)
        skill_names = {item.parent.name for item in skill_paths(root)}
        exempt_attributes = set()
        exempt_strings = set()
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                and id(node.value) in ego_loads and node.attr in self.methods
            ):
                exempt_attributes.add(attribute_start(node))
            elif isinstance(node, ast.Subscript) and string_value(node.slice) in self.fields:
                exempt_strings.add(id(node.slice))
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "get" and node.args and string_value(node.args[0]) in self.fields:
                    exempt_strings.add(id(node.args[0]))
                receiver = node.func.value
                called = string_value(node.args[0]) if node.args else None
                # A primitive, or a skill directory in this root, passed as the first positional
                # argument of ego.call / ego.run / ego.job. The string is an interface name.
                if (
                    node.func.attr in {"run", "call", "job"} and called is not None
                    and isinstance(receiver, ast.Name) and id(receiver) in ego_loads
                    and (called in self.primitives or called in skill_names)
                ):
                    exempt_strings.add(id(node.args[0]))

        hits = defaultdict(set)
        interface = defaultdict(set)
        waivers = {}
        code_lines = set()

        def add(line, rule, terms):
            if terms:
                hits[line, rule].update(terms)

        def add_interface(line, rule, terms):
            if terms and rule in INTERFACE_RULES:
                interface[line, rule].update(terms)

        def text_hits(line, value, prose=False, card=False, literal=False, positions=None, interface_name=False):
            offsets, source_lines = zip(*(positions or [(0, line)]))

            def at(offset):
                return source_lines[bisect_right(offsets, offset) - 1]

            suffix = "c" if prose else ""
            for term, offset in self.colours.hits(value):
                add(at(offset), "G1" + suffix, [term])
            for term, offset in self.identities.hits(value):
                rule = "G2" + suffix
                if interface_name and not prose:
                    add_interface(at(offset), "G2", [term])
                else:
                    add(at(offset), rule, [term])
            if not prose:
                for term, offset in self.robots.hits(value):
                    if term not in self.exact_robots or (literal and value.casefold() == term):
                        if interface_name:
                            add_interface(at(offset), "G5", [term])
                        else:
                            add(at(offset), "G5", [term])
            if card:
                for term, offset in self.tasks.hits(value):
                    add(at(offset), "G6", [term])
                for phrase, pattern in CARD_PHRASES.items():
                    for match in pattern.finditer(value):
                        add(at(match.start()), "G6", [phrase])

        tokens = tokenize.tokenize(BytesIO(source).readline)
        strings_by_line = defaultdict(list)
        for token in tokens:
            start, end = token.start[0], token.end[0]
            if token.type == tokenize.COMMENT:
                match = WAIVER.fullmatch(token.string)
                if match and match[1] in RULES:
                    if match[1] != "G1":
                        waivers[start, match[1]] = match[2].strip()
                else:
                    text_hits(start, token.string, prose=True)
            elif token.type == tokenize.NAME:
                text_hits(start, token.string, interface_name=(token.start[0], token.start[1]) in exempt_attributes)
            elif token.type == tokenize.STRING:
                strings_by_line[start].append(token)
            if token.type not in {
                tokenize.COMMENT, tokenize.ENCODING, tokenize.ENDMARKER,
                tokenize.INDENT, tokenize.DEDENT, tokenize.NEWLINE, tokenize.NL,
            }:
                if token.type != tokenize.STRING or start not in doc_lines:
                    code_lines.update(line for line in range(start, end + 1) if lines[line - 1].strip())

        # AST strings include decoded escapes and implicitly concatenated literals.
        # Inspect physical lines separately when the source contains a multiline string.
        nodes = list(ast.walk(tree))
        signed_operands = {
            node.operand for node in nodes
            if isinstance(node, ast.UnaryOp) and number_value(node) is not None
        }
        formatted = {
            child for node in nodes if isinstance(node, ast.FormattedValue)
            for child in ast.walk(node.value)
        }
        for node in nodes:
            value = string_value(node)
            if value is not None and id(node) not in label_ids:
                text_hits(node.lineno, value, prose=node in docs, card=node in card_nodes, literal=True,
                          positions=string_positions(node, lines, strings_by_line),
                          interface_name=id(node) in exempt_strings)
            elif node in formatted:
                # Python 3.11 tokenizes an entire f-string as one string.
                if isinstance(node, ast.Name):
                    text_hits(node.lineno, node.id)
                elif isinstance(node, ast.Attribute):
                    text_hits(node.end_lineno, node.attr,
                              interface_name=attribute_start(node) in exempt_attributes)

            kept = []
            for entry in literal_entries(node):
                if id(entry) in label_ids:
                    continue
                matched = self.named.matches(string_value(entry) or "")
                if not matched:
                    continue
                if id(entry) in exempt_strings:
                    add_interface(entry.lineno, "G3", matched)
                else:
                    kept.append(matched)
            if len(kept) >= 2:
                add(node.lineno, "G3", set().union(*kept))
            for expression in default_expressions(node):
                value = string_value(expression)
                if value is None:
                    continue
                matched = self.named.matches(value)
                if id(expression) in exempt_strings:
                    add_interface(expression.lineno, "G3", matched)
                else:
                    add(expression.lineno, "G3", matched)

            if self.dimensions and node not in signed_operands:
                value = number_value(node)
                if value is not None:
                    add(node.lineno, "G4", [str(target) for target in self.dimensions if near(value, target)])
            for key in coordinate_entries(node):
                add(key.lineno, "G4", [string_value(key)])

        dead = DeadTests()
        dead.visit(tree)
        for line, reason in dead.findings:
            add(line, "G7", [reason])
        for line, names in channel_thresholds(tree).items():
            add(line, "G8", sorted(names))

        def listed(groups, waived):
            return [
                Finding(line, rule, lines[line - 1].strip(), tuple(sorted(terms)),
                        (waivers.get((line, rule)) or waivers.get((line - 1, rule))) if waived else None)
                for (line, rule), terms in sorted(groups.items())
            ]

        return Skill(path.parent.name, (Path(root.name) / path.relative_to(root)).as_posix(),
                     len(code_lines), listed(hits, True), listed(interface, False), labels)


def suggest_vocabulary(root, vocabulary):
    """Collect compact names, with their source families, for human curation."""
    known = {words(entry) for section in SECTIONS for entry in vocabulary[section]}
    suspects = defaultdict(set)

    def add(value, origin):
        value = value.removeprefix("w:")
        value = re.sub(r"-\d+$", "", value)
        if re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_ -]{1,63}", value):
            parts = words(value)
            if parts not in known and 1 <= len(parts) <= 6:
                suspects["_".join(parts)].add(origin)

    def from_json(value, origin, include_keys=False):
        for child in nested_values(value):
            if isinstance(child, str):
                add(child, origin)
            if include_keys and isinstance(child, dict):
                for key in child:
                    add(key, origin)

    for path in sorted((PLUGIN / "src/steward_roboscript/p1").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
            value = string_value(node)
            if value is not None:
                add(value, "task definitions")
    for path in sorted((PLUGIN / "p1").rglob("*.json")):
        add(path.stem, "job plans")
        from_json(read_json(path), "job plans")
    for path in declaration_files():
        add(path.stem, "declarations")
        from_json(read_json(path), "declarations", include_keys=True)
    literals = set()
    for path in skill_paths(root):
        add(path.parent.name, "skill names")
        for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
            value = string_value(node)
            if value is not None and re.fullmatch(r"(?:w:)?[a-z][a-z0-9_-]{2,63}", value):
                literals.add(value)
    for value in sorted(literals):
        add(value, "skill literals")
    return [{"word": word, "sources": sorted(origins)} for word, origins in sorted(suspects.items())]


def rates(counts, lines):
    return {rule: round(counts[rule] * 100 / lines, 2) if lines else 0 for rule in RULES}


def report_data(skills):
    rows = []
    frequencies = {rule: Counter() for rule in RULES}
    totals = Counter()
    waived_totals = Counter()
    lines = sum(skill.lines for skill in skills)

    def row(counts, waived, loc, interface_count):
        return {
            "lines_of_code": loc,
            "finding_count": counts.total(),
            "waived_count": waived.total(),
            "interface_count": interface_count,
            "counts": {rule: counts[rule] for rule in RULES},
            "waived_counts": {rule: waived[rule] for rule in RULES},
            "findings_per_100_lines_by_rule": rates(counts, loc),
            "findings_per_100_lines": round(counts.total() * 100 / loc, 2) if loc else 0,
        }

    interface_total = 0
    for skill in skills:
        counts = skill.counts()
        waived = Counter()
        for finding in skill.findings:
            if finding.waiver is None:
                frequencies[finding.rule].update(finding.words)
            else:
                waived[finding.rule] += 1
        totals.update(counts)
        waived_totals.update(waived)
        interface_total += len(skill.interface)
        rows.append({
            "skill": skill.name, "path": skill.path, **row(counts, waived, skill.lines, len(skill.interface)),
            "findings": [asdict(finding) for finding in skill.findings],
            "interface": [asdict(finding) for finding in skill.interface],
            "declared_labels": skill.declared_labels,
        })
    return {
        "skill_count": len(skills), "skills": rows,
        "totals": row(totals, waived_totals, lines, interface_total),
        "frequent_words": {
            rule: [
                {"word": word, "count": count}
                for word, count in sorted(counter.items(), key=lambda entry: (-entry[1], entry[0]))[:15]
            ]
            for rule, counter in frequencies.items()
        },
    }


def markdown(report):
    headings = ["Skill", "Code lines", *RULES, "Findings / 100 lines", "Waived", "Interface"]
    lines = [
        "# Skill generality report", "", f"Skills scanned: {report['skill_count']}", "",
        "| " + " | ".join(headings) + " |",
        "| " + " | ".join("---" for _ in headings) + " |",
    ]
    for entry in [*report["skills"], {"skill": "**Total**", **report["totals"]}]:
        cells = [entry["skill"], entry["lines_of_code"], *(entry["counts"][rule] for rule in RULES),
                 f"{entry['findings_per_100_lines']:.2f}", entry["waived_count"], entry["interface_count"]]
        lines.append("| " + " | ".join(map(str, cells)) + " |")
    lines.extend(["", "## Most frequent terms", ""])
    for rule in RULES:
        terms = ", ".join(f"`{item['word']}` ({item['count']})" for item in report["frequent_words"][rule])
        lines.append(f"- **{rule}** {terms or 'None'}")
    lines.extend(["", "## Waived findings", ""])
    for entry in report["skills"]:
        for finding in entry["findings"]:
            if finding["waiver"] is not None:
                lines.append(f"- `{entry['path']}:{finding['line']}` {finding['rule']} "
                             f"({', '.join(finding['words'])}) — {finding['waiver']}")
    if lines[-1] == "":
        lines.append("None.")
    lines.extend(["", "## Interface names", ""])
    for entry in report["skills"]:
        for finding in entry["interface"]:
            lines.append(f"- `{entry['path']}:{finding['line']}` {finding['rule']} "
                         f"({', '.join(finding['words'])}) — {finding['text']}")
    if lines[-1] == "":
        lines.append("None.")
    lines.extend(["", "## Declared labels", ""])
    for entry in report["skills"]:
        for label in entry.get("declared_labels") or []:
            terms = ", ".join(f"`{term}`" for term in label["terms"]) or "none"
            rendered = json.dumps(label["value"], ensure_ascii=False)
            lines.append(f"- `{entry['path']}` `{label['role']}`: {rendered} ({terms})")
    if lines[-1] == "":
        lines.append("None.")
    return "\n".join(lines) + "\n"


def limits_for(skill, baseline, strict_root):
    entry = baseline.get(skill.name, {})
    if strict_root or entry.get("standard", False):
        return {}
    return entry.get("counts", {})


def check(skills, baseline, strict_root):
    failed = False
    for skill in skills:
        limits = limits_for(skill, baseline, strict_root)
        exceeded = {
            rule: (count, limits.get(rule, 0)) for rule, count in skill.counts().items()
            if count > limits.get(rule, 0)
        }
        for rule, (count, bound) in sorted(exceeded.items()):
            print(f"{skill.name} {rule}: {count} findings, limit {bound}", file=sys.stderr)
        for finding in skill.findings:
            if finding.waiver is None and finding.rule in exceeded:
                print(f"{skill.path}:{finding.line}: {finding.rule}: {finding.text}", file=sys.stderr)
        failed |= bool(exceeded)
    print(f"Checked {len(skills)} skills.")
    return int(failed)


def update_baseline(skills, baseline, strict_root, allow_increase):
    if not skills:
        print("Scanned 0 skills.")
        return 0
    constrained = [
        skill for skill in skills
        if not allow_increase or strict_root or baseline.get(skill.name, {}).get("standard", False)
    ]
    if constrained and check(constrained, baseline, strict_root):
        return 1
    for skill in skills:
        existing = baseline.get(skill.name, {})
        counts = skill.counts()
        baseline[skill.name] = {**existing, "counts": {rule: counts[rule] for rule in RULES}}
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=BASELINE.parent, delete=False) as temporary:
        staged = Path(temporary.name)
        try:
            temporary.write(json_text({"skills": baseline}))
            temporary.close()
            staged.chmod(0o644)
            staged.replace(BASELINE)
        finally:
            staged.unlink(missing_ok=True)
    print(f"Updated baseline for {len(skills)} skills.")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=PLUGIN / "skillset", help="directory of skill folders")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="check counts against the baseline (default)")
    mode.add_argument("--report", action="store_true", help="report counts and frequent terms")
    mode.add_argument("--update-baseline", action="store_true", help="record current counts")
    mode.add_argument("--suggest-vocabulary", action="store_true", help="list terms for vocabulary review")
    mode.add_argument("--suggest-interface", action="store_true",
                      help="list robot-interface names found in sources but missing from the vocabulary")
    parser.add_argument("--allow-increase", action="store_true", help="permit a baseline increase")
    parser.add_argument("--json", type=Path, help="write the report as JSON")
    parser.add_argument("--md", type=Path, help="write the report as Markdown")
    args = parser.parse_args()
    if args.allow_increase and not args.update_baseline:
        parser.error("--allow-increase requires --update-baseline")
    if (args.json or args.md) and not args.report:
        parser.error("--json and --md require --report")

    root = args.root.absolute()
    strict_root = not BASELINE.is_file() or root.name.endswith("_next")
    try:
        vocabulary = read_json(VOCABULARY)
        if args.suggest_vocabulary:
            print(json_text(suggest_vocabulary(root, vocabulary)), end="")
            return 0
        if args.suggest_interface:
            print(json_text(suggest_interface(vocabulary)), end="")
            return 0
        scanner = Scanner(vocabulary)
        skills = [scanner.scan(path, root) for path in skill_paths(root)]
        if args.report:
            data = report_data(skills)
            rendered = markdown(data)
            if args.json:
                args.json.write_text(json_text(data), encoding="utf-8")
            if args.md:
                args.md.write_text(rendered, encoding="utf-8")
            print(rendered, end="")
            return 0
        baseline = read_json(BASELINE)["skills"] if skills and BASELINE.exists() else {}
        if skills and not BASELINE.exists() and not (strict_root or args.allow_increase):
            raise ValueError(f"{BASELINE}: missing baseline")
        if args.update_baseline:
            return update_baseline(skills, baseline, strict_root, args.allow_increase)
        return check(skills, baseline, strict_root)
    except (OSError, SyntaxError, ValueError, tokenize.TokenError) as error:
        print(f"Generality check could not finish: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
