#!/usr/bin/env python3
"""Check that every skill-to-skill call passes only declared parameters.

Usage: check_call_params.py SKILLS_DIR [SKILLS_DIR ...]

Each SKILLS_DIR holds one sub-directory per skill with a skill.py that defines a literal
``PARAMS = {...}`` dict. For every ``ego.call("<skill>", key=...)`` whose callee is in one of the
given dirs, each keyword must be a key of the callee's PARAMS: the skill hub refuses undeclared
keywords at run time ("<skill> takes [...], not [...]"), which check_dir does not catch
(for example, a skill that passes drive_screw_in_hole an undeclared ``holes`` has every drive refused).

Calls to skills outside the given dirs and ``**kwargs`` splats are reported as unchecked
only with --verbose. Exit status 1 when any undeclared keyword is found, 2 on a usage error.
"""
import ast
import pathlib
import sys


def _params(tree):
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "PARAMS" for t in node.targets):
            if isinstance(node.value, ast.Dict):
                return {k.value for k in node.value.keys if isinstance(k, ast.Constant)}
    return None


def main(argv):
    verbose = "--verbose" in argv
    dirs = [pathlib.Path(a) for a in argv if a != "--verbose"]
    if not dirs or not all(d.is_dir() for d in dirs):
        print(__doc__.strip().splitlines()[2], file=sys.stderr)
        return 2
    sources, params = {}, {}
    for root in dirs:
        for d in sorted(root.iterdir()):
            f = d / "skill.py"
            if d.is_dir() and f.exists():
                tree = ast.parse(f.read_text(), filename=str(f))
                sources[d.name] = (f, tree)
                p = _params(tree)
                if p is not None:
                    params[d.name] = p
    bad = 0
    for name, (f, tree) in sources.items():
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "call" and node.args
                    and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
                continue
            callee = node.args[0].value
            if callee not in params:
                if verbose:
                    print(f"{f}:{node.lineno}: unchecked call to {callee} (not in the given dirs)")
                continue
            keys = []
            for kw in node.keywords:
                if kw.arg is not None:
                    keys.append(kw.arg)
                    continue
                # **({"park_at": p} if p else {}): check the literal keys; any other splat is unchecked.
                lits = [k.value for d in ast.walk(kw.value) if isinstance(d, ast.Dict)
                        for k in d.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)]
                keys.extend(lits)
                if verbose and not any(isinstance(d, ast.Dict) for d in ast.walk(kw.value)):
                    print(f"{f}:{node.lineno}: unchecked **splat into {callee}")
            for key in keys:
                if key not in params[callee]:
                    print(f"{f}:{node.lineno}: {name} -> {callee}: undeclared keyword '{key}' "
                          f"(declared: {sorted(params[callee])})")
                    bad += 1
    print(f"check_call_params: {len(sources)} skills, {bad} undeclared keyword(s)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
