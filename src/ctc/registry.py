"""Project registry: `projects.yaml` plus the task table in each project's CLAUDE.md.

Nothing is cached: callers load on every command, so edits apply without a restart.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from ctc.runner import DEFAULT_MAX_TURNS, DEFAULT_PERMISSION_MODE, DEFAULT_TIMEOUT_S, EFFORTS

DEFAULT_MODEL = "sonnet"
DEFAULT_EFFORT = "medium"
# `bypassPermissions` is deliberately not accepted (D7).
PERMISSION_MODES = ("acceptEdits", "manual")
_KEYS = frozenset(
    "name path aliases default_model default_effort timeout_minutes max_turns "
    "permission_mode allowed_tools emoji".split()
)
_RENAMED = {"model": "default_model", "effort": "default_effort"}
_NAME = re.compile(r"[A-Za-z0-9_.-]{1,40}")

# A fixed set of families: the result goes into argv after --model, so nothing else may pass.
_MODEL = re.compile(r"(?:claude[ -])?(opus|sonnet|haiku)(?:[ -]?\d+(?:[.-]\d+)*)?")
_HEADING = re.compile(r" {0,3}#{1,6}\s+(.*)")
_FENCE = re.compile(r" {0,3}(```|~~~)")
_SEPARATOR_CELL = re.compile(r":?-+:?")
_EMPTY = frozenset({"", "-", "–", "—", "none"})
# The optional Status column mirrors the project's tracker (D46).
STATUSES = ("todo", "in progress", "review", "done", "blocked")
_PHASE = re.compile(r"(P[0-9]{1,3}):")
EMOJI_MAX = 8  # characters: one emoji, including joined sequences
_REQUIRED_COLUMNS = {"#": "#", "task": "Task", "model": "Model", "effort": "Effort"}


class ProjectsError(Exception):
    """projects.yaml is missing or invalid. The message never quotes the file's values."""


class TaskTableError(Exception):
    """A project's CLAUDE.md has no usable task table."""


@dataclass(frozen=True)
class Project:
    name: str
    path: Path
    aliases: tuple[str, ...] = ()
    default_model: str = DEFAULT_MODEL
    default_effort: str = DEFAULT_EFFORT
    timeout_s: float = DEFAULT_TIMEOUT_S
    max_turns: int = DEFAULT_MAX_TURNS
    permission_mode: str = DEFAULT_PERMISSION_MODE
    allowed_tools: list[str] = field(default_factory=list)
    emoji: str = ""  # shown on the project's button


@dataclass(frozen=True)
class Task:
    """One row of a task table. `model` and `effort` are None when the cell is empty."""

    number: int
    title: str
    model: str | None = None
    effort: str | None = None
    advisor: str | None = None
    prompt_id: str | None = None
    depends: tuple[int, ...] = ()
    status: str | None = None  # one of STATUSES
    bad_status: str | None = None  # an unknown Status cell, ignored but reported
    has_status: bool = False  # the table has a Status column

    @property
    def phase(self) -> str:
        """`P2` for a title like "P2: Job queue", else ""."""
        match = _PHASE.match(self.title)
        return match.group(1) if match else ""

    def model_for(self, project: Project) -> str:
        return self.model or project.default_model

    def effort_for(self, project: Project) -> str:
        return self.effort or project.default_effort


def normalise_model(text: str) -> str | None:
    """`Opus`, `Sonnet 5.5`, `claude-haiku-5-5` → CLI alias; anything else → None."""
    match = _MODEL.fullmatch(" ".join(text.lower().split()))
    return match.group(1) if match else None


# --- projects.yaml ------------------------------------------------------------------------------


def _positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _parse_project(entry: object, number: int) -> Project:
    where = f"project #{number}"

    def bad(key: str) -> ProjectsError:
        return ProjectsError(f"projects file: {where} has a missing or invalid `{key}`")

    if not isinstance(entry, dict):
        raise ProjectsError(f"projects file: {where} is not a mapping")
    name = entry.get("name")
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise bad("name")
    where = f"project {name}"

    for key in entry:
        if key in _RENAMED:
            raise ProjectsError(f"projects file: {where}: rename `{key}` to `{_RENAMED[key]}`")
        if key not in _KEYS:
            shown = f" `{key}`" if isinstance(key, str) and _NAME.fullmatch(key) else ""
            raise ProjectsError(f"projects file: {where} has an unknown key{shown}")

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

    model = normalise_model(str(entry.get("default_model") or DEFAULT_MODEL))
    if model is None:
        raise bad("default_model")
    effort = str(entry.get("default_effort") or DEFAULT_EFFORT).strip().lower()
    if effort not in EFFORTS:
        raise bad("default_effort")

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

    emoji = entry.get("emoji") or ""
    # Not isprintable(): joined emoji contain U+200D.
    if not isinstance(emoji, str) or len(emoji) > EMOJI_MAX or len(emoji.split()) > 1:
        raise bad("emoji")

    return Project(
        name=name,
        path=path,
        aliases=tuple(aliases),
        default_model=model,
        default_effort=effort,
        timeout_s=timeout_min * 60,
        max_turns=max_turns,
        permission_mode=mode,
        allowed_tools=list(tools),
        emoji=emoji.strip(),
    )


def load_projects(file: Path) -> list[Project]:
    """Check the file's structure. Folders are checked per project by `check_project`."""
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
    projects = [_parse_project(entry, number) for number, entry in enumerate(entries, 1)]

    taken: set[str] = set()
    for project in projects:
        own = {n.lower() for n in (project.name, *project.aliases)}
        if own & taken:
            raise ProjectsError(
                f"projects file: project {project.name} reuses another project's name or alias"
            )
        taken |= own
    return projects


def find_project(projects: list[Project], name: str) -> Project | None:
    wanted = name.lower()
    for project in projects:
        if wanted in (n.lower() for n in (project.name, *project.aliases)):
            return project
    return None


def check_project(project: Project) -> str | None:
    """Why this project's folder can't be used, or None."""
    try:
        if not project.path.is_dir():
            return "path does not exist or is not a folder"
        # A file in worktrees and submodules, a folder otherwise.
        if not (project.path / ".git").exists():
            return "path is not a git repository (no .git)"
        if not (project.path / "CLAUDE.md").is_file():
            return "no CLAUDE.md in the project folder"
    except OSError as exc:
        return f"cannot read the project folder ({type(exc).__name__})"
    return None


def claude_config_file() -> Path:
    """Claude Code's global state file (holds per-folder trust)."""
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(base).expanduser() / ".claude.json" if base else Path.home() / ".claude.json"


def allowlist_ignored(project: Project, config_file: Path | None = None) -> bool:
    """True when the project's `.claude/settings.json` has allow rules that Claude Code will
    ignore because the folder was never trusted (verified: headless runs then deny every rule).
    Rules also listed in the project's `allowed_tools` are passed on the command line and work
    without trust, so they don't count.

    Any read or parse problem gives False: this only drives a warning.
    """
    try:
        settings = json.loads((project.path / ".claude" / "settings.json").read_text("utf-8"))
        rules = (settings.get("permissions") or {}).get("allow")
        if not rules or all(rule in project.allowed_tools for rule in rules):
            return False
        config = json.loads((config_file or claude_config_file()).read_text("utf-8"))
    except (OSError, ValueError, AttributeError):
        return False
    folders = config.get("projects") if isinstance(config, dict) else None
    if not isinstance(folders, dict):
        return True
    for key in {str(project.path), str(project.path.resolve())}:
        entry = folders.get(key)
        if isinstance(entry, dict) and entry.get("hasTrustDialogAccepted") is True:
            return False
    return True


# --- task table ---------------------------------------------------------------------------------


def _cells(line: str) -> list[str]:
    parts = re.split(r"(?<!\\)\|", line.strip())
    if parts and not parts[0]:
        parts = parts[1:]
    if parts and not parts[-1]:
        parts = parts[:-1]
    return [p.replace("\\|", "|").strip() for p in parts]


def _plain(cell: str) -> str:
    """A cell without Markdown emphasis, code marks, link targets or surrounding quotes. Quotes
    go only when they wrap the whole cell: `prints "hello"` keeps both."""
    cell = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", cell)
    cell = cell.replace("**", "").replace("`", "").strip()
    if len(cell) >= 2 and (cell[0], cell[-1]) in (('"', '"'), ("'", "'"), ("“", "”")):
        cell = cell[1:-1].strip()
    return cell


def _find_table(text: str) -> list[tuple[int, str]]:
    """(line number, line) of the first table under a "Task table" heading."""
    in_fence: str | None = None
    wanted = seen_heading = False
    table: list[tuple[int, str]] = []
    for number, line in enumerate(text.splitlines(), 1):
        if fence := _FENCE.match(line):
            if in_fence is None:
                in_fence = fence.group(1)
            elif in_fence == fence.group(1):
                in_fence = None
            if table:
                break
            continue
        if in_fence:
            continue
        if wanted and line.lstrip().startswith("|"):
            table.append((number, line))
            continue
        if table:
            break
        if heading := _HEADING.match(line):
            wanted = "task table" in heading.group(1).lower()
            seen_heading = seen_heading or wanted
    if table:
        return table
    if seen_heading:
        raise TaskTableError("CLAUDE.md has no table under its Task table heading")
    raise TaskTableError('CLAUDE.md has no heading containing "Task table"')


def _parse_row(values: dict[str, str], line: int) -> Task:
    def bad(what: str, value: str) -> TaskTableError:
        return TaskTableError(f'CLAUDE.md line {line}: {what} "{value[:40]}"')

    def optional(column: str) -> str | None:
        value = _plain(values.get(column, ""))
        return None if value.lower() in _EMPTY else value

    number = _plain(values["#"])
    if not re.fullmatch(r"[0-9]{1,3}", number) or int(number) == 0:
        raise bad("invalid task number", number)
    title = _plain(values["task"])
    if not title:
        raise TaskTableError(f"CLAUDE.md line {line}: empty task title")

    model = optional("model")
    if model is not None:
        alias = normalise_model(model)
        if alias is None:
            raise bad("unknown model", model)
        model = alias
    effort = optional("effort")
    if effort is not None:
        if effort.lower() not in EFFORTS:
            raise bad("unknown effort", effort)
        effort = effort.lower()

    depends: tuple[int, ...] = ()
    if raw := optional("depends"):
        # Only plain lists: a range like "01-03" would otherwise silently lose task 02.
        if not re.fullmatch(r"\d+(?:\s*(?:,|&|\+|and)?\s*\d+)*", raw):
            raise bad("invalid Depends", raw)
        depends = tuple(int(n) for n in re.findall(r"\d+", raw))

    status = bad_status = None
    if raw := optional("status"):
        status = " ".join(raw.lower().split())
        if status not in STATUSES:
            status, bad_status = None, raw[:40]

    return Task(
        number=int(number),
        title=title,
        model=model,
        effort=effort,
        advisor=optional("advisor"),
        prompt_id=optional("prompt id"),
        depends=depends,
        status=status,
        bad_status=bad_status,
        has_status="status" in values,
    )


def parse_task_table(text: str) -> list[Task]:
    """Strict: any bad row rejects the table, so a typo never runs with the wrong model."""
    table = _find_table(text)
    start, header_line = table[0]
    header = [" ".join(_plain(c).lower().split()) for c in _cells(header_line)]
    missing = [shown for key, shown in _REQUIRED_COLUMNS.items() if key not in header]
    if missing:
        raise TaskTableError(
            f"CLAUDE.md line {start}: task table lacks column(s) {', '.join(missing)}"
        )
    if len(set(header)) != len(header):
        raise TaskTableError(f"CLAUDE.md line {start}: task table repeats a column")
    separator = _cells(table[1][1]) if len(table) > 1 else []
    if not separator or not all(_SEPARATOR_CELL.fullmatch(c) for c in separator):
        raise TaskTableError(f"CLAUDE.md line {start}: task table has no |---| separator row")

    tasks: dict[int, Task] = {}
    for number, line in table[2:]:
        cells = _cells(line)
        if len(cells) != len(header):
            raise TaskTableError(
                f"CLAUDE.md line {number}: {len(cells)} cells, the header has {len(header)}"
            )
        task = _parse_row(dict(zip(header, cells, strict=True)), number)
        if task.number in tasks:
            raise TaskTableError(f"CLAUDE.md line {number}: duplicate task {task.number:02d}")
        tasks[task.number] = task
    if not tasks:
        raise TaskTableError("CLAUDE.md: the task table has no rows")
    return list(tasks.values())


def load_tasks(project: Project) -> list[Task]:
    """Check the folder, then read and parse its task table."""
    if problem := check_project(project):
        raise TaskTableError(problem)
    try:
        text = (project.path / "CLAUDE.md").read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise TaskTableError(f"cannot read CLAUDE.md ({type(exc).__name__})") from None
    return parse_task_table(text)
