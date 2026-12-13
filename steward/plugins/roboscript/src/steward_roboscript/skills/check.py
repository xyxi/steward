"""Static check of a written skill, run before it is imported (gate step 1 and every load).

A skill may import only ``ALLOWED`` modules, may not reach private or dunder attributes, may not
call the reflective or I/O builtins in ``BANNED_CALLS``, and may not contain World ids (``w:...``)
or URLs. ``skill.py`` must define ``NAME`` (its directory name), ``DESCRIPTION``, ``PARAMS`` and
``async def run(ego, params)``.

The loader injects the free name ``LABELS`` when ``labels.json`` is present. That file is a flat
object of role names to strings, bounded in size, depth and value count. A skill that reads
``LABELS`` must have the file. The skill may not bind the name, and may not compare it by identity.
"""
from __future__ import annotations

import ast
import json
import re
from pathlib import Path

ALLOWED = frozenset({
    "math", "cmath", "statistics", "itertools", "functools", "collections", "dataclasses", "typing",
    "enum", "json", "re", "heapq", "bisect", "copy", "numpy", "steward_roboscript.skills.api",
})
BANNED_CALLS = frozenset({
    "eval", "exec", "compile", "__import__", "open", "globals", "locals", "vars", "getattr", "setattr",
    "delattr", "input", "breakpoint", "memoryview", "exit", "quit", "help",
})
NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,47}$")
REQUIRED = ("NAME", "DESCRIPTION", "PARAMS", "run")
# The loader binds this name before the skill source executes. Nothing else is injected.
PROVIDED = frozenset({"LABELS"})
LABELS_NAME = "LABELS"
ALLOWED_FILES = frozenset({"skill.py", "README.md", "cases.yaml", "labels.json", "__pycache__"})

# labels.json is a small flat map. Refuse a file from its size before reading it, and refuse
# excess depth or value count during the scan, before json.loads builds the object.
MAX_LABEL_BYTES = 65_536
MAX_LABEL_DEPTH = 8
MAX_LABEL_VALUES = 4_096

_WS = " \t\r\n"
_HEX = frozenset("0123456789abcdefABCDEF")
_ESCAPES = frozenset('"\\/bfnrt')


class LabelFileError(ValueError):
    """``labels.json`` failed a bound or a structural check before it was decoded."""


def read_label_text(path: Path) -> str:
    """Text of ``labels.json`` after the size, depth and value-count bounds.

    A file over ``MAX_LABEL_BYTES`` is refused from ``stat`` and is not read. A file that nests
    deeper than ``MAX_LABEL_DEPTH`` or holds more than ``MAX_LABEL_VALUES`` JSON values (object
    keys count) raises ``LabelFileError`` as soon as the scan crosses the bound, and is not passed
    to ``json.loads``.
    """
    size = path.stat().st_size
    if size > MAX_LABEL_BYTES:
        raise LabelFileError(f"labels.json is {size} bytes; the limit is {MAX_LABEL_BYTES}")
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeError as exc:
        raise LabelFileError("labels.json is not valid UTF-8") from exc
    scan_label_text(text)
    return text


def scan_label_text(text: str) -> None:
    """Walk one JSON text. Raise ``LabelFileError`` before the walk finishes if a bound is crossed."""
    length = len(text)
    index = 0
    values = 0

    def fail(message: str) -> None:
        raise LabelFileError(message)

    def bump() -> None:
        nonlocal values
        values += 1
        if values > MAX_LABEL_VALUES:
            fail(f"labels.json has more than {MAX_LABEL_VALUES} JSON values")

    def skip() -> None:
        nonlocal index
        while index < length and text[index] in _WS:
            index += 1

    def parse_string() -> None:
        nonlocal index
        index += 1
        while index < length:
            char = text[index]
            if char == '"':
                index += 1
                return
            if char == "\\":
                if index + 1 >= length:
                    fail("labels.json is not valid JSON")
                escape = text[index + 1]
                if escape in _ESCAPES:
                    index += 2
                    continue
                if escape == "u" and index + 6 <= length and all(item in _HEX for item in text[index + 2:index + 6]):
                    index += 6
                    continue
                fail("labels.json is not valid JSON")
            if ord(char) < 0x20:
                fail("labels.json is not valid JSON")
            index += 1
        fail("labels.json is not valid JSON")

    def parse_number() -> None:
        nonlocal index
        if text[index] == "-":
            index += 1
        if index >= length or not text[index].isdigit():
            fail("labels.json is not valid JSON")
        if text[index] == "0":
            index += 1
        else:
            while index < length and text[index].isdigit():
                index += 1
        if index < length and text[index] == ".":
            index += 1
            if index >= length or not text[index].isdigit():
                fail("labels.json is not valid JSON")
            while index < length and text[index].isdigit():
                index += 1
        if index < length and text[index] in "eE":
            index += 1
            if index < length and text[index] in "+-":
                index += 1
            if index >= length or not text[index].isdigit():
                fail("labels.json is not valid JSON")
            while index < length and text[index].isdigit():
                index += 1

    def parse_object(depth: int) -> None:
        nonlocal index
        index += 1
        skip()
        if index < length and text[index] == "}":
            index += 1
            return
        while True:
            skip()
            if index >= length or text[index] != '"':
                fail("labels.json is not valid JSON")
            bump()
            parse_string()
            skip()
            if index >= length or text[index] != ":":
                fail("labels.json is not valid JSON")
            index += 1
            parse_value(depth + 1)
            skip()
            if index >= length:
                fail("labels.json is not valid JSON")
            if text[index] == "}":
                index += 1
                return
            if text[index] != ",":
                fail("labels.json is not valid JSON")
            index += 1

    def parse_array(depth: int) -> None:
        nonlocal index
        index += 1
        skip()
        if index < length and text[index] == "]":
            index += 1
            return
        while True:
            parse_value(depth + 1)
            skip()
            if index >= length:
                fail("labels.json is not valid JSON")
            if text[index] == "]":
                index += 1
                return
            if text[index] != ",":
                fail("labels.json is not valid JSON")
            index += 1

    def parse_value(depth: int) -> None:
        nonlocal index
        if depth > MAX_LABEL_DEPTH:
            fail(f"labels.json nests deeper than {MAX_LABEL_DEPTH}")
        bump()
        skip()
        if index >= length:
            fail("labels.json is not valid JSON")
        char = text[index]
        if char == '"':
            parse_string()
            return
        if char == "{":
            parse_object(depth)
            return
        if char == "[":
            parse_array(depth)
            return
        if text.startswith("true", index) or text.startswith("null", index):
            index += 4
            return
        if text.startswith("false", index):
            index += 5
            return
        if char == "-" or char.isdigit():
            parse_number()
            return
        fail("labels.json is not valid JSON")

    skip()
    if index >= length:
        fail("labels.json is not valid JSON")
    parse_value(1)
    skip()
    if index != length:
        fail("labels.json is not valid JSON")


def label_strings(payload) -> dict:
    """A flat object whose roles and values are strings. Anything else is a ``ValueError``."""
    if not isinstance(payload, dict):
        raise ValueError("labels.json must be a JSON object")
    for key, value in payload.items():
        if type(key) is not str or type(value) is not str:
            raise ValueError("label roles and values must be strings")
    return payload


def _uses_labels(node: ast.AST) -> bool:
    return any(isinstance(child, ast.Name) and child.id == LABELS_NAME for child in ast.walk(node))


def _stored_labels(target: ast.AST) -> bool:
    return any(
        isinstance(child, ast.Name) and child.id == LABELS_NAME and isinstance(child.ctx, (ast.Store, ast.Del))
        for child in ast.walk(target)
    )


class _LabelBindings(ast.NodeVisitor):
    """Every way the skill source can bind the injected name."""

    def __init__(self):
        self.problems: list[str] = []

    def _add(self, lineno: int, message: str) -> None:
        self.problems.append(f"line {lineno}: {message}")

    def _assignment(self, target: ast.AST, lineno: int) -> None:
        if _stored_labels(target):
            self._add(lineno, "assignment to LABELS is not allowed")

    def _parameters(self, arguments: ast.arguments, lineno: int) -> None:
        slots = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]
        if arguments.vararg is not None:
            slots.append(arguments.vararg)
        if arguments.kwarg is not None:
            slots.append(arguments.kwarg)
        if any(slot.arg == LABELS_NAME for slot in slots):
            self._add(lineno, "parameter LABELS is not allowed")

    def _alias(self, alias: ast.alias, lineno: int) -> None:
        bound = alias.asname if alias.asname is not None else alias.name.split(".", 1)[0]
        if bound == LABELS_NAME:
            self._add(lineno, "import of LABELS is not allowed")

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            self._assignment(target, node.lineno)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._assignment(node.target, node.lineno)
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        self._assignment(node.target, node.lineno)
        self.generic_visit(node)

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        self._assignment(node.target, node.lineno)
        self.generic_visit(node)

    def visit_For(self, node: ast.For) -> None:
        self._assignment(node.target, node.lineno)
        self.generic_visit(node)

    def visit_AsyncFor(self, node: ast.AsyncFor) -> None:
        self._assignment(node.target, node.lineno)
        self.generic_visit(node)

    def visit_With(self, node: ast.With) -> None:
        for item in node.items:
            if item.optional_vars is not None:
                self._assignment(item.optional_vars, node.lineno)
        self.generic_visit(node)

    def visit_AsyncWith(self, node: ast.AsyncWith) -> None:
        for item in node.items:
            if item.optional_vars is not None:
                self._assignment(item.optional_vars, node.lineno)
        self.generic_visit(node)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.name == LABELS_NAME:
            self._add(node.lineno, "assignment to LABELS is not allowed")
        self.generic_visit(node)

    def visit_Delete(self, node: ast.Delete) -> None:
        for target in node.targets:
            if _stored_labels(target):
                self._add(node.lineno, "del LABELS is not allowed")
        self.generic_visit(node)

    def _comprehension(self, generators: list[ast.comprehension]) -> None:
        for generator in generators:
            if _stored_labels(generator.target):
                self._add(generator.target.lineno, "comprehension target LABELS is not allowed")

    def visit_ListComp(self, node: ast.ListComp) -> None:
        self._comprehension(node.generators)
        self.generic_visit(node)

    def visit_SetComp(self, node: ast.SetComp) -> None:
        self._comprehension(node.generators)
        self.generic_visit(node)

    def visit_DictComp(self, node: ast.DictComp) -> None:
        self._comprehension(node.generators)
        self.generic_visit(node)

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
        self._comprehension(node.generators)
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        if node.name == LABELS_NAME:
            self._add(node.lineno, "assignment to LABELS is not allowed")
        self._parameters(node.args, node.lineno)
        self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        if node.name == LABELS_NAME:
            self._add(node.lineno, "assignment to LABELS is not allowed")
        self._parameters(node.args, node.lineno)
        self.generic_visit(node)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self._parameters(node.args, node.lineno)
        self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        if node.name == LABELS_NAME:
            self._add(node.lineno, "assignment to LABELS is not allowed")
        self.generic_visit(node)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self._alias(alias, node.lineno)
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for alias in node.names:
            self._alias(alias, node.lineno)
        self.generic_visit(node)

    def visit_Global(self, node: ast.Global) -> None:
        if LABELS_NAME in node.names:
            self._add(node.lineno, "global LABELS is not allowed")
        self.generic_visit(node)

    def visit_Nonlocal(self, node: ast.Nonlocal) -> None:
        if LABELS_NAME in node.names:
            self._add(node.lineno, "nonlocal LABELS is not allowed")
        self.generic_visit(node)

    def visit_MatchAs(self, node: ast.MatchAs) -> None:
        if node.name == LABELS_NAME:
            self._add(node.lineno, "assignment to LABELS is not allowed")
        self.generic_visit(node)

    def visit_Compare(self, node: ast.Compare) -> None:
        operands = [node.left, *node.comparators]
        for operator, left, right in zip(node.ops, operands, operands[1:]):
            if isinstance(operator, (ast.Is, ast.IsNot)) and (_uses_labels(left) or _uses_labels(right)):
                self._add(node.lineno, "identity comparison involving LABELS is not allowed")
        self.generic_visit(node)


def source_reads_labels(source: str) -> bool:
    """True when ``source`` loads the name ``LABELS`` (a syntax error counts as not reading it)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    return any(
        isinstance(node, ast.Name) and node.id == LABELS_NAME and isinstance(node.ctx, ast.Load)
        for node in ast.walk(tree)
    )


def check_source(source: str, directory_name: str) -> list[str]:
    """Problems found in one ``skill.py``; empty when it passes."""
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [f"syntax error: {exc}"]
    problems: list[str] = []
    defined: dict[str, ast.AST] = {}
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    defined[target.id] = node.value
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defined[node.name] = node
    bindings = _LabelBindings()
    bindings.visit(tree)
    problems.extend(bindings.problems)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name not in ALLOWED:
                    problems.append(f"line {node.lineno}: import {alias.name} is not allowed")
        elif isinstance(node, ast.ImportFrom):
            if node.level or node.module not in ALLOWED:
                problems.append(f"line {node.lineno}: from {'.' * node.level}{node.module} import is not allowed")
        elif isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            problems.append(f"line {node.lineno}: attribute {node.attr} is private")
        elif isinstance(node, ast.Name) and node.id.startswith("__") and node.id != "__name__":
            problems.append(f"line {node.lineno}: name {node.id} is not allowed")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in BANNED_CALLS:
            problems.append(f"line {node.lineno}: {node.func.id}() is not allowed")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value.startswith("w:"):
                problems.append(f"line {node.lineno}: World id {node.value!r} in a tier-D skill")
            if "://" in node.value:
                problems.append(f"line {node.lineno}: URL literal in a skill")
    for name in REQUIRED:
        if name not in defined:
            problems.append(f"skill.py must define {name}")
    run = defined.get("run")
    if run is not None and not isinstance(run, ast.AsyncFunctionDef):
        problems.append("run must be `async def run(ego, params)`")
    elif isinstance(run, ast.AsyncFunctionDef) and len(run.args.args) != 2:
        problems.append("run takes exactly (ego, params)")
    name = defined.get("NAME")
    if name is not None:
        if not (isinstance(name, ast.Constant) and isinstance(name.value, str) and NAME_RE.match(name.value)):
            problems.append("NAME must be a snake_case string literal")
        elif name.value != directory_name:
            problems.append(f"NAME {name.value!r} differs from its directory {directory_name!r}")
    return problems


def _label_file_problems(path: Path) -> list[str]:
    try:
        text = read_label_text(path)
        label_strings(json.loads(text))
    except LabelFileError as exc:
        return [str(exc)]
    except json.JSONDecodeError:
        return ["labels.json is not valid JSON"]
    except (OSError, UnicodeError, ValueError) as exc:
        return [str(exc) or "labels.json is not valid JSON"]
    return []


def check_dir(directory: Path) -> list[str]:
    """Problems in a skill directory (``skill.py``, optional ``README.md`` / ``cases.yaml`` / ``labels.json``).

    A source that reads ``LABELS`` and has no ``labels.json`` is a problem. The file, when present,
    must be a bounded JSON object of strings.
    """
    source = directory / "skill.py"
    if not source.is_file():
        return [f"{directory}: no skill.py"]
    extra = [p.name for p in directory.iterdir() if p.name not in ALLOWED_FILES]
    problems = [f"unexpected file {name}" for name in sorted(extra)]
    text = source.read_text(encoding="utf-8")
    labels = directory / "labels.json"
    if labels.is_file():
        problems.extend(_label_file_problems(labels))
    elif source_reads_labels(text):
        problems.append("skill.py reads LABELS but labels.json is missing")
    return problems + check_source(text, directory.name)
