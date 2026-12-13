"""Load written skills from directories after their static check."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType, ModuleType
from typing import Any

from .check import LabelFileError, check_dir, label_strings, read_label_text, source_reads_labels


@dataclass(frozen=True)
class WrittenSkill:
    name: str
    layer: str
    description: str
    params: dict[str, str]
    directory: Path
    digest: str
    module: ModuleType

    async def run(self, ego, params: dict) -> Any:
        return await self.module.run(ego, params)

    def card(self) -> dict:
        return {"name": self.name, "layer": self.layer, "description": self.description, "params": self.params}


class SkillLoadError(ValueError):
    pass


def skill_dirs(paths) -> list[Path]:
    """Each path is a skill directory (holds ``skill.py``) or a directory of them."""
    found = []
    for path in map(Path, paths):
        if (path / "skill.py").is_file():
            found.append(path)
        elif path.is_dir():
            found.extend(sorted(p for p in path.iterdir() if (p / "skill.py").is_file()))
        else:
            raise SkillLoadError(f"{path}: not a skill directory")
    return found


def digest_of(directory: Path) -> str:
    h = hashlib.sha256()
    for path in sorted(directory.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts:
            h.update(path.relative_to(directory).as_posix().encode() + b"\0" + path.read_bytes())
    return h.hexdigest()[:16]


def decode_labels(value):
    """An immutable map of interned role names to interned strings.

    ``labels.json`` is a flat object. A list or a dict that the skill mutates is built in the
    skill from these strings, so each call gets its own container. Tuples of strings are built
    the same way.
    """
    try:
        pairs = label_strings(value)
    except ValueError as exc:
        raise ValueError(str(exc)) from exc
    return MappingProxyType({sys.intern(key): sys.intern(item) for key, item in pairs.items()})


def read_labels(directory: Path):
    """The skill's declared labels, or None when ``labels.json`` is absent.

    The file is bounded before it is decoded. Roles and values must be strings.
    """
    path = Path(directory) / "labels.json"
    if not path.is_file():
        return None
    try:
        text = read_label_text(path)
    except LabelFileError as exc:
        raise SkillLoadError(f"{path.parent.name}: {exc}") from exc
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SkillLoadError(f"{path.parent.name}: labels.json is not valid JSON ({exc})") from exc
    try:
        return decode_labels(payload)
    except ValueError as exc:
        raise SkillLoadError(f"{path.parent.name}: labels.json {exc}") from exc


def bind_labels(module: ModuleType, directory: Path) -> None:
    """Install read-only ``LABELS`` before the skill source runs. No file means no name.

    Direct importers use :func:`import_skill_module`, which performs this step itself.
    """
    labels = read_labels(directory)
    if labels is not None:
        module.__dict__["LABELS"] = labels


def import_skill_module(path: Path, module_name: str | None = None) -> ModuleType:
    """Import ``skill.py``, binding ``LABELS`` first.

    This is the supported way to execute a skill module. ``load_skills`` uses it, and so does
    every direct importer. The actor loads skills through ``load_skills``.
    ``path`` is a skill directory or the ``skill.py`` inside one. A source that reads ``LABELS``
    without ``labels.json`` raises ``SkillLoadError`` before the module runs.
    """
    path = Path(path)
    directory = path.parent if path.name == "skill.py" else path
    source_path = directory / "skill.py"
    if not source_path.is_file():
        raise SkillLoadError(f"{directory}: no skill.py")
    source = source_path.read_text(encoding="utf-8")
    if source_reads_labels(source) and not (directory / "labels.json").is_file():
        raise SkillLoadError(f"{directory.name}: skill.py reads LABELS but labels.json is missing")
    spec = importlib.util.spec_from_file_location(
        module_name or f"steward_written_skill_{directory.name}", source_path,
    )
    module = importlib.util.module_from_spec(spec)
    bind_labels(module, directory)
    spec.loader.exec_module(module)
    return module


def skill_bodies(directory: Path) -> list[str] | None:
    """The robot bodies a skill is written for: the ``bodies`` list of its entry in the
    ``MANIFEST.json`` beside it (skill metadata, so the skill's digest does not change), else None
    (every body)."""
    manifest = directory.parent / "MANIFEST.json"
    if not manifest.is_file():
        return None
    entry = (json.loads(manifest.read_text()).get("skills") or {}).get(directory.name) or {}
    bodies = entry.get("bodies")
    return [str(b) for b in bodies] if bodies else None


def load_skills(paths, body: str | None = None) -> dict[str, WrittenSkill]:
    """Check and import every skill under ``paths``; a later directory may not redefine a name.
    With ``body``, a skill whose manifest entry lists other ``bodies`` is left out (the actor never
    sees a twin-arm cobot recipe on the single-arm robot); None loads them all."""
    skills: dict[str, WrittenSkill] = {}
    for directory in skill_dirs(paths):
        bodies = skill_bodies(directory)
        if body is not None and bodies is not None and body not in bodies:
            continue
        problems = check_dir(directory)
        if problems:
            raise SkillLoadError(f"{directory.name}: " + "; ".join(problems))
        name = directory.name
        if name in skills:
            raise SkillLoadError(f"skill {name} is defined twice ({skills[name].directory}, {directory})")
        module = import_skill_module(directory)
        params = module.PARAMS
        if not isinstance(params, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in params.items()):
            raise SkillLoadError(f"{name}: PARAMS must map parameter names to descriptions")
        skills[name] = WrittenSkill(name=name, layer=str(getattr(module, "LAYER", "skill")),
                                    description=str(module.DESCRIPTION), params=dict(params),
                                    directory=directory, digest=digest_of(directory), module=module)
    return skills
