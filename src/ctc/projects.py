"""Minimal projects.yaml loader, enough to run one task.

TODO(05): replace with the project registry, which reads each project's CLAUDE.md task table.
Until then `model` and `effort` come from the optional keys of the project entry.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from ctc.runner import DEFAULT_MAX_TURNS, DEFAULT_PERMISSION_MODE, DEFAULT_TIMEOUT_S, EFFORTS

DEFAULT_MODEL = "sonnet"
DEFAULT_EFFORT = "medium"
# `bypassPermissions` is deliberately not accepted (D7).
PERMISSION_MODES = ("acceptEdits", "manual")
_NAME = re.compile(r"[A-Za-z0-9_.-]{1,40}")
_MODEL = re.compile(r"[a-z0-9][a-z0-9.\[\]-]*")


class ProjectsError(Exception):
    """projects.yaml is missing or invalid. The message never quotes the file."""


@dataclass(frozen=True)
class Project:
    name: str
    path: Path
    aliases: tuple[str, ...] = ()
    model: str = DEFAULT_MODEL
    effort: str = DEFAULT_EFFORT
    timeout_s: float = DEFAULT_TIMEOUT_S
    max_turns: int = DEFAULT_MAX_TURNS
    permission_mode: str = DEFAULT_PERMISSION_MODE
    allowed_tools: list[str] = field(default_factory=list)


def _positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _parse(entry: object, number: int) -> Project:
    where = f"project #{number}"

    def bad(key: str) -> ProjectsError:
        return ProjectsError(f"projects file: {where} has a missing or invalid `{key}`")

    if not isinstance(entry, dict):
        raise ProjectsError(f"projects file: {where} is not a mapping")
    name = entry.get("name")
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise bad("name")
    where = f"project {name}"

    raw_path = entry.get("path")
    if not isinstance(raw_path, str):
        raise bad("path")
    path = Path(raw_path).expanduser()
    if not path.is_absolute():
        raise bad("path")

    aliases = entry.get("aliases") or []
    if not isinstance(aliases, list) or not all(
        isinstance(a, str) and _NAME.fullmatch(a) for a in aliases
    ):
        raise bad("aliases")

    model = str(entry.get("model") or DEFAULT_MODEL).strip().lower()
    if not _MODEL.fullmatch(model):
        raise bad("model")
    effort = str(entry.get("effort") or DEFAULT_EFFORT).strip().lower()
    if effort not in EFFORTS:
        raise bad("effort")

    timeout_min = entry.get("timeout_minutes", DEFAULT_TIMEOUT_S // 60)
    if not _positive_int(timeout_min):
        raise bad("timeout_minutes")
    max_turns = entry.get("max_turns", DEFAULT_MAX_TURNS)
    if not _positive_int(max_turns):
        raise bad("max_turns")
    mode = entry.get("permission_mode") or DEFAULT_PERMISSION_MODE
    if mode not in PERMISSION_MODES:
        raise bad("permission_mode")

    # Entries go into argv after --allowedTools: one starting with "-" would be read as a flag.
    tools = entry.get("allowed_tools") or []
    if not isinstance(tools, list) or not all(
        isinstance(t, str) and t.strip() and not t.strip().startswith("-") for t in tools
    ):
        raise bad("allowed_tools")

    return Project(
        name=name,
        path=path,
        aliases=tuple(aliases),
        model=model,
        effort=effort,
        timeout_s=timeout_min * 60,
        max_turns=max_turns,
        permission_mode=mode,
        allowed_tools=list(tools),
    )


def load_projects(file: Path) -> list[Project]:
    try:
        data = yaml.safe_load(file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ProjectsError(f"projects file not found: {file}") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise ProjectsError(f"cannot read the projects file ({type(exc).__name__})") from None
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        line = f" (line {mark.line + 1})" if mark else ""
        raise ProjectsError(f"projects file is not valid YAML{line}") from None
    entries = data.get("projects") if isinstance(data, dict) else None
    if not isinstance(entries, list) or not entries:
        raise ProjectsError("projects file has no `projects` list")
    return [_parse(entry, number) for number, entry in enumerate(entries, 1)]


def find_project(projects: list[Project], name: str) -> Project | None:
    wanted = name.lower()
    for project in projects:
        if project.name.lower() == wanted:
            return project
    for project in projects:
        if wanted in (alias.lower() for alias in project.aliases):
            return project
    return None
