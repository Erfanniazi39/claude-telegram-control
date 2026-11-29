"""Permission policy for task 10: the hard deny list and the safe view of a tool request.

Pure functions, standard library only: the stdio MCP server (`permission_mcp.py`) imports this
module, and it must start fast and must not pull in the bot's dependencies.

Two layers enforce the hard deny list (docs/architecture.md §13):

1. `deny_rules()` → `--disallowedTools` rules for every run. Claude Code checks deny rules before
   its allowlist and before asking the permission tool, so these hold even for calls that never
   reach the tool (in-project reads are allowed without asking, and a `Read(...)` deny rule also
   stops `cat`/`head` of that file; verified 2026-11-29).
2. `hard_deny()` → checked in the permission tool (and again in the bot) before anything is sent
   to Telegram. It covers what a glob rule can't express: force-push in any spelling, `rm -r`
   outside the project, any path that resolves into a protected folder.
"""

from __future__ import annotations

import json
import os
import re
import shlex
from pathlib import Path

SERVER_NAME = "ctc"
TOOL_NAME = "approve"
PERMISSION_TOOL = f"mcp__{SERVER_NAME}__{TOOL_NAME}"

VIEW_MAX = 700  # characters of the main detail (command, path, …) shown on the phone
EXTRA_MAX = 300  # characters of secondary detail (description, content preview, …)

# --- protected paths ----------------------------------------------------------------------------


def protected_paths(data_dir: Path, env_file: Path, home: Path | None = None) -> list[Path]:
    """Folders and files a task must never read or write: SSH keys, CTC's config and data
    (bot token, database, the approval socket)."""
    home = home or Path.home()
    paths = [home / ".ssh", home / ".config" / "ctc", data_dir.expanduser(), env_file.expanduser()]
    out: list[Path] = []
    for path in paths:
        norm = Path(os.path.normpath(path))
        if not any(_inside(norm, earlier) for earlier in out):  # the .env inside ~/.config/ctc
            out.append(norm)
    return out


def _rule_path(path: Path, home: Path) -> str:
    """Claude Code rule syntax: `~/…` under the home folder, `//abs/…` for absolute paths."""
    try:
        return "~/" + str(path.relative_to(home))
    except ValueError:
        return "/" + str(path)


def deny_rules(protected: list[Path], home: Path | None = None) -> list[str]:
    """`--disallowedTools` rules passed to every run."""
    home = home or Path.home()
    rules: list[str] = []
    for path in protected:
        target = _rule_path(path, home)
        # A missing path is treated as a folder: rules for both shapes cost nothing.
        if not path.is_file():
            rules += [f"Read({target}/**)", f"Edit({target}/**)"]
        rules += [f"Read({target})", f"Edit({target})"]
    rules += ["Read(**/.env)", "Read(**/.env.*)"]
    rules += [
        "Bash(git push --force*)",
        "Bash(git push -f*)",
        "Bash(git push * --force*)",
        "Bash(git push * -f*)",
        "Bash(git push +*)",
        "Bash(git push * +*)",
    ]
    return rules


# --- the hard deny check ------------------------------------------------------------------------

_PATH_KEYS = ("file_path", "path", "notebook_path")
_ENV_NAME = re.compile(r"\.env(?:\.[^/\s]*)?")
_SPLIT = re.compile(r"&&|\|\||[;|\n&]")
_SHORT_FLAGS = re.compile(r"-[A-Za-z]+")
_UNKNOWN = re.compile(r"[$`]|\$\(")
_GLOB = re.compile(r"[*?\[]")


def _expand(token: str, home: Path) -> str:
    token = token.strip()
    for prefix in ("$HOME", "${HOME}"):
        if token == prefix or token.startswith(prefix + "/"):
            token = str(home) + token[len(prefix) :]
    if token == "~" or token.startswith("~/"):
        token = str(home) + token[1:]
    return token


def _resolve(token: str, cwd: Path | None, home: Path) -> Path | None:
    """Absolute, normalised path of a token, or None when it can't be known (variables, an
    unknown working folder)."""
    token = _expand(token, home)
    if _UNKNOWN.search(token) or token.startswith("~"):
        return None
    path = Path(token)
    if not path.is_absolute():
        if cwd is None:
            return None
        path = cwd / path
    return Path(os.path.normpath(path))


def _inside(path: Path, folder: Path) -> bool:
    return path == folder or folder in path.parents


def _protected_hit(path: Path, protected: list[Path]) -> Path | None:
    candidates = [path]
    try:
        real = Path(os.path.realpath(path))  # a symlink into ~/.ssh counts as ~/.ssh
        if real != path:
            candidates.append(real)
    except (OSError, ValueError):
        pass
    for candidate in candidates:
        for folder in protected:
            if _inside(candidate, folder):
                return folder
    return None


def _shown(path: Path, home: Path) -> str:
    try:
        return "~/" + str(path.relative_to(home))
    except ValueError:
        return str(path)


def _check_path(token: str, cwd: Path | None, protected: list[Path], home: Path) -> str | None:
    """Reason to deny a path, or None. Glob characters: only the part before them is checked."""
    raw = _expand(token, home)
    if _ENV_NAME.fullmatch(os.path.basename(raw.rstrip("/"))):
        return "reads or writes a .env file"
    glob = _GLOB.search(raw)
    if glob:
        raw = raw[: glob.start()]
        if not raw:
            return None
    path = _resolve(raw, cwd, home)
    if path is None:
        return None
    folder = _protected_hit(path, protected)
    if folder is not None:
        return f"touches {_shown(folder, home)}"
    return None


def _words(segment: str) -> list[str]:
    try:
        return shlex.split(segment, comments=True)
    except ValueError:  # unbalanced quotes: fall back to plain splitting
        return segment.split()


def _command_words(words: list[str]) -> list[str]:
    """Drop leading `VAR=value`, `sudo`, `env`, `command`, `nohup`, `time` wrappers."""
    i = 0
    while i < len(words):
        word = words[i]
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", word) or word in (
            "sudo",
            "env",
            "command",
            "nohup",
            "time",
            "exec",
        ):
            i += 1
            continue
        break
    return words[i:]


def _is_force_push(words: list[str]) -> bool:
    if not words or os.path.basename(words[0]) != "git" or "push" not in words[1:]:
        return False
    for word in words[words.index("push", 1) + 1 :]:
        if word.startswith("--force"):  # --force, --force-with-lease, --force-if-includes
            return True
        if _SHORT_FLAGS.fullmatch(word) and "f" in word:  # -f, -uf, …
            return True
        if word.startswith("+") and len(word) > 1:  # a +refspec forces that ref
            return True
    return False


def _rm_targets(words: list[str]) -> list[str] | None:
    """Targets of a recursive `rm`, or None when the command isn't one."""
    if not words or os.path.basename(words[0]) != "rm":
        return None
    recursive, targets, options = False, [], True
    for word in words[1:]:
        if options and word == "--":
            options = False
        elif options and word.startswith("--"):
            recursive |= word in ("--recursive",)
        elif options and word.startswith("-") and len(word) > 1:
            recursive |= "r" in word or "R" in word
        else:
            targets.append(word)
    return targets if recursive else None


def _check_bash(command: str, project: Path, protected: list[Path], home: Path) -> str | None:
    cwd: Path | None = project
    for segment in _SPLIT.split(command):
        words = _command_words(_words(segment))
        if not words:
            continue
        if _is_force_push(words):
            return "force-push is never allowed"
        if words[0] == "cd":
            target = words[1] if len(words) > 1 else "~"
            cwd = _resolve(target, cwd, home) if target != "-" else None
            continue
        if words[0] == "git" and "-C" in words:  # git -C <dir> …: later relative paths unknown
            index = words.index("-C")
            if index + 1 < len(words):
                cwd = _resolve(words[index + 1], cwd, home)
        targets = _rm_targets(words)
        if targets is not None:
            for target in targets:
                path = _resolve(target, cwd, home)
                if path is None:
                    return f"recursive delete of {target!r}, which may be outside the project"
                if path == project:
                    return "recursive delete of the whole project folder"
                if not _inside(path, project):
                    return f"recursive delete outside the project ({_shown(path, home)})"
        for word in words[1:]:
            # `--file=.env` style options carry a path after '='.
            for token in (word, word.split("=", 1)[1] if "=" in word else ""):
                if token and (reason := _check_path(token, cwd, protected, home)):
                    return reason
    return None


def hard_deny(
    tool_name: str,
    tool_input: object,
    project: Path,
    protected: list[Path],
    home: Path | None = None,
) -> str | None:
    """Why this call is refused without asking the owner, or None if the owner may be asked."""
    home = home or Path.home()
    project = Path(os.path.normpath(project))
    if tool_name.startswith(f"mcp__{SERVER_NAME}__"):
        return "CTC's permission tool can't be called directly"
    inp = tool_input if isinstance(tool_input, dict) else {}
    if tool_name == "Bash":
        command = inp.get("command")
        if isinstance(command, str):
            return _check_bash(command, project, protected, home)
        return None
    for key in _PATH_KEYS:
        value = inp.get(key)
        if isinstance(value, str) and (reason := _check_path(value, project, protected, home)):
            return reason
    pattern = inp.get("pattern")
    if tool_name == "Glob" and isinstance(pattern, str):
        return _check_path(pattern, project, protected, home)
    return None


# --- the view sent to the phone -----------------------------------------------------------------

# Bidi overrides and zero-width characters can make a command look like something else.
_INVISIBLE = re.compile("[​-‏‪-‮⁠-⁩﻿]")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def _clean(text: str) -> str:
    text = _INVISIBLE.sub("�", text)
    return _CONTROL.sub("�", text.replace("\r\n", "\n").replace("\t", "  "))


def _cut(text: str, limit: int) -> str:
    text = _clean(text).strip()
    if len(text) <= limit:
        return text
    return f"{text[: limit - 1]}… ({len(text)} chars in all)"


def tool_label(tool_name: str, tool_input: object, limit: int = 60) -> str:
    """One line, e.g. `Bash(docker compose up)`, for status lines and message edits."""
    inp = tool_input if isinstance(tool_input, dict) else {}
    for key in ("command", "file_path", "path", "notebook_path", "url", "pattern"):
        value = inp.get(key)
        if isinstance(value, str) and value.strip():
            detail = " ".join(_clean(value).split())
            if len(detail) > limit:
                detail = detail[: limit - 1] + "…"
            return f"{tool_name}({detail})"
    return tool_name


def request_view(tool_name: str, tool_input: object) -> str:
    """The tool name and a truncated, cleaned view of its input (not yet redacted: the notifier
    redacts every outgoing text)."""
    inp = tool_input if isinstance(tool_input, dict) else {}
    lines = [_cut(tool_name, 120)]
    if tool_name == "Bash" and isinstance(inp.get("command"), str):
        lines.append(_cut(inp["command"], VIEW_MAX))
        if isinstance(inp.get("description"), str) and inp["description"].strip():
            lines.append(f"Why: {_cut(inp['description'], EXTRA_MAX)}")
        return "\n".join(lines)
    main = next(
        (k for k in ("file_path", "notebook_path", "url", "path", "pattern") if k in inp), None
    )
    if main is not None:
        lines.append(_cut(str(inp[main]), VIEW_MAX))
    rest = {k: v for k, v in inp.items() if k != main}
    if rest:
        try:
            shown = json.dumps(rest, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            shown = str(rest)
        lines.append(_cut(shown, EXTRA_MAX if main else VIEW_MAX))
    return "\n".join(lines)
