"""The only module that talks to the Claude CLI.

`run_task(spec)` launches one headless `claude -p` run, reads its stream-json output, enforces a
wall-clock timeout, and turns whatever happened into a `RunOutcome`
(docs/architecture.md §4, §5, §7).
It never raises for run problems: a missing binary, a bad flag, a crash or a missing result all come
back as an outcome. It only re-raises `asyncio.CancelledError` (after killing the process group).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ValidationError

from ctc.permissions import deny_rules, protected_paths

log = logging.getLogger("ctc.runner")

EFFORTS = ("low", "medium", "high", "xhigh", "max")
SUMMARY_MAX = 300
STDERR_CAP = 64 * 1024
DEFAULT_TIMEOUT_S = 90 * 60
DEFAULT_KILL_GRACE_S = 30.0
DEFAULT_MAX_TURNS = 300
DEFAULT_PERMISSION_MODE = "acceptEdits"
# After the claude process exits, how long to wait for its pipes to close before killing leftovers.
DRAIN_TIMEOUT_S = 5.0
# The token counts CTC keeps from a result line's `usage` (the same names in the database).
TOKEN_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)

OutcomeKind = Literal[
    "result", "transient", "usage_limit", "task_failure", "config_error", "cancelled", "timeout"
]

# --- result protocol (§5) -----------------------------------------------------------------------

RESULT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["DONE", "REVIEW", "BLOCKED", "FAILED"]},
        "summary": {
            "type": "string",
            "description": "1-2 plain sentences for Telegram, max 300 chars",
        },
        "questions": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Owner questions; non-empty only when status is REVIEW",
        },
        "commit": {"type": ["string", "null"], "description": "Short hash of the task's commit"},
        "tests": {"type": ["string", "null"], "description": "e.g. '42 passed, 0 failed'"},
    },
    "required": ["status", "summary", "questions", "commit", "tests"],
    "additionalProperties": False,
}
RESULT_SCHEMA_JSON = json.dumps(RESULT_SCHEMA, separators=(",", ":"))


class TaskResult(BaseModel):
    status: Literal["DONE", "REVIEW", "BLOCKED", "FAILED"]
    summary: str
    questions: list[str] = []
    commit: str | None = None
    tests: str | None = None


# --- run rules (§6) -----------------------------------------------------------------------------

# Kept word-for-word in sync with docs/architecture.md §6.
RUN_RULES = (Path(__file__).parent / "run_rules.md").read_text(encoding="utf-8")


# --- public types -------------------------------------------------------------------------------


def default_deny_rules() -> list[str]:
    """The hard deny rules for CTC's default folders (the worker passes the configured ones)."""
    return deny_rules(protected_paths(Path("~/.local/share/ctc"), Path("~/.config/ctc/.env")))


@dataclass(frozen=True)
class PermissionTool:
    """Task 10: the run asks the owner through this MCP tool instead of denying silently."""

    mcp_config: str  # JSON for --mcp-config
    tool: str  # for --permission-prompt-tool, e.g. mcp__ctc__approve


@dataclass
class RunSpec:
    project_dir: Path
    prompt: str
    model: str
    effort: str
    session_id: str
    resume: bool = False
    # Prompt for the fresh relaunch when `--resume` finds no conversation (§3).
    # Defaults to `prompt`.
    original_prompt: str | None = None
    append_system_prompt: str = RUN_RULES
    timeout_s: float = DEFAULT_TIMEOUT_S
    permission_mode: str = DEFAULT_PERMISSION_MODE
    max_turns: int = DEFAULT_MAX_TURNS
    allowed_tools: list[str] = field(default_factory=list)
    # --disallowedTools: the hard deny list (§13); deny rules win over every allow rule.
    disallowed_tools: list[str] = field(default_factory=default_deny_rules)
    # None → --permission-prompts none: calls outside the allowlist are denied without asking.
    permission_tool: PermissionTool | None = None
    extra_args: list[str] = field(default_factory=list)
    claude_bin: str | None = None  # None → $CLAUDE_BIN → "claude"
    kill_grace_s: float = DEFAULT_KILL_GRACE_S


@dataclass
class RunOutcome:
    kind: OutcomeKind
    result: TaskResult | None
    reason: str  # short, redacted, for Telegram
    session_id: str
    reset_at: int | None = None  # unix seconds, for usage_limit (None = unknown)
    permission_denials: list[dict] = field(default_factory=list)
    exit_code: int | None = None
    num_turns: int | None = None
    duration_ms: int | None = None
    cost_usd: float | None = None
    # `usage` summed over the launch's result lines (None = not reported). Excludes subagents.
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_creation_input_tokens: int | None = None
    cache_read_input_tokens: int | None = None
    # Extras for the worker (06/08):
    hold: bool = False  # config error that needs the global hold + alert (auth, missing binary)
    session_started: bool = False  # system/init seen → later launches use --resume
    model: str | None = None  # actual model from system/init
    rate_limits: list[dict] = field(default_factory=list)  # every rate_limit_info seen
    last_tool: str | None = None  # last tool call, redacted, for `status`
    raw_result: dict | None = None  # the final `result` line as parsed
    wall_ms: int | None = None  # measured by CTC
    resume_lost: bool = False  # the session to resume was gone; ran fresh instead


# --- redaction ----------------------------------------------------------------------------------

_SECRET_PATTERNS = [
    re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b"),  # Telegram bot token
    re.compile(r"\bsk-ant-[A-Za-z0-9_-]{10,}"),  # Anthropic keys / OAuth tokens
    re.compile(r"\b(?:ghp|gho|ghs|github_pat)_[A-Za-z0-9_]{20,}"),  # GitHub tokens
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/-]{16,}=*", re.I),
    re.compile(r"(?i)\b([A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|API_KEY))\s*[=:]\s*\S+"),
]


def redact(text: str) -> str:
    for pat in _SECRET_PATTERNS:
        text = pat.sub(lambda m: f"{m.group(1)}=<redacted>" if m.groups() else "<redacted>", text)
    return text


def _short(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _first_line(text: str) -> str:
    for line in text.splitlines():
        if line.strip():
            return line.strip()
    return ""


# --- command line -------------------------------------------------------------------------------


def resolve_bin(spec: RunSpec) -> str:
    return spec.claude_bin or os.environ.get("CLAUDE_BIN") or "claude"


def build_argv(spec: RunSpec, *, prompt: str, resume: bool) -> list[str]:
    argv = [
        resolve_bin(spec),
        "-p",
        prompt,
        "--model",
        spec.model.strip().lower(),
        "--effort",
        spec.effort,
        "--output-format",
        "stream-json",
        "--verbose",
        "--json-schema",
        RESULT_SCHEMA_JSON,
        "--append-system-prompt",
        spec.append_system_prompt,
        "--permission-mode",
        spec.permission_mode,
    ]
    if spec.permission_tool is not None:
        argv += [
            "--mcp-config",
            spec.permission_tool.mcp_config,
            "--permission-prompt-tool",
            spec.permission_tool.tool,
        ]
    else:
        argv += ["--permission-prompts", "none"]
    argv += ["--max-turns", str(spec.max_turns)]
    if spec.allowed_tools:
        argv += ["--allowedTools", *spec.allowed_tools]
    if spec.disallowed_tools:
        argv += ["--disallowedTools", *spec.disallowed_tools]
    argv += ["--resume" if resume else "--session-id", spec.session_id]
    argv += spec.extra_args
    return argv


def format_argv_for_log(argv: list[str]) -> str:
    """Command line for logs: prompt truncated, long constants abbreviated, secrets redacted."""
    out: list[str] = []
    prev = None
    rules: int | None = None  # counting the values after --disallowedTools (logged as a count)
    for arg in argv:
        if rules is not None:
            if not arg.startswith("-"):
                rules += 1
                continue
            out.append(f"<{rules} deny rules>")
            rules = None
        if arg == "--disallowedTools":
            out.append(arg)
            rules, prev = 0, arg
            continue
        if prev == "-p":
            shown = repr(_short(arg, 80))
        elif prev == "--json-schema":
            shown = "<RESULT_SCHEMA>"
        elif prev == "--append-system-prompt":
            shown = f"<RUN_RULES {len(arg)} chars>"
        elif prev == "--mcp-config":  # holds the run's permission token
            shown = "<MCP_CONFIG>"
        else:
            shown = arg
        out.append(redact(shown))
        prev = arg
    if rules is not None:
        out.append(f"<{rules} deny rules>")
    return " ".join(out)


def child_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """The service environment minus CTC's own secrets (§4)."""
    src = os.environ if base is None else base
    return {
        k: v
        for k, v in src.items()
        if k not in ("TELEGRAM_BOT_TOKEN", "ALLOWED_USER_ID", "NOTIFY_SOCKET")
        and not k.startswith(("CTC_", "WATCHDOG_"))  # systemd's heartbeat is the bot's alone
    }


# --- process handling ---------------------------------------------------------------------------


@dataclass
class _Raw:
    exit_code: int | None = None
    result_line: dict | None = None
    tokens: dict[str, int] = field(default_factory=dict)
    rate_limits: list[dict] = field(default_factory=list)
    session_started: bool = False
    model: str | None = None
    last_tool: str | None = None
    stderr: str = ""
    killed: Literal["cancel", "timeout"] | None = None
    spawn_error: str | None = None


EventCallback = Callable[[dict], None]
SpawnCallback = Callable[[int], None]


def _handle_line(raw: _Raw, line: bytes, on_event: EventCallback | None) -> None:
    line = line.strip()
    if not line:
        return
    try:
        obj = json.loads(line)
    except ValueError:
        log.debug("non-JSON stdout line ignored (%d bytes)", len(line))
        return
    if not isinstance(obj, dict):
        return
    kind = obj.get("type")
    if kind == "system" and obj.get("subtype") == "init":
        raw.session_started = True
        raw.model = obj.get("model")
        log.info("run started: model=%s permissionMode=%s", raw.model, obj.get("permissionMode"))
    elif kind == "assistant":
        content = (obj.get("message") or {}).get("content") or []
        for block in content if isinstance(content, list) else []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                raw.last_tool = describe_tool(block)
    elif kind == "rate_limit_event":
        info = obj.get("rate_limit_info")
        if isinstance(info, dict):
            raw.rate_limits.append(info)
    elif kind == "result":
        raw.result_line = obj
        _add_usage(raw.tokens, obj.get("usage"))
    if on_event is not None:
        try:
            on_event(obj)
        except Exception:  # a broken callback must not break the run
            log.exception("on_event callback failed")


def _add_usage(totals: dict[str, int], usage: Any) -> None:
    """A launch can print several result lines (e.g. after a background subagent), each with the
    `usage` of its own part only (docs/cli-findings.md §1), so they are added up."""
    if not isinstance(usage, dict):
        return
    for name in TOKEN_FIELDS:
        value = usage.get(name)
        if type(value) is int and value >= 0:
            totals[name] = totals.get(name, 0) + value


def describe_tool(block: dict) -> str:
    name = str(block.get("name", "?"))
    inp = block.get("input") or {}
    detail = ""
    if isinstance(inp, dict):
        for key in ("command", "file_path", "pattern", "url", "description"):
            if isinstance(inp.get(key), str):
                detail = inp[key]
                break
    return redact(f"{name}({_short(detail, 60)})" if detail else name)


async def _read_stdout(stream: asyncio.StreamReader, raw: _Raw, on_event: EventCallback | None):
    # Own line splitting: stream-json lines can exceed StreamReader's readline limit.
    buf = b""
    while chunk := await stream.read(65536):
        buf += chunk
        *lines, buf = buf.split(b"\n")
        for line in lines:
            _handle_line(raw, line, on_event)
    if buf:
        _handle_line(raw, buf, on_event)


async def _read_stderr(stream: asyncio.StreamReader, raw: _Raw):
    data = bytearray()
    while chunk := await stream.read(65536):
        if len(data) < STDERR_CAP:
            data += chunk[: STDERR_CAP - len(data)]
    raw.stderr = data.decode("utf-8", "replace")


def _signal_group(pid: int, sig: int) -> None:
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


async def _kill_group(proc: asyncio.subprocess.Process, grace_s: float) -> None:
    """SIGTERM the process group, wait `grace_s`, then SIGKILL it."""
    _signal_group(proc.pid, signal.SIGTERM)
    try:
        await asyncio.wait_for(proc.wait(), grace_s)
    except TimeoutError:
        log.warning("claude did not exit %.0fs after SIGTERM; sending SIGKILL", grace_s)
    # SIGKILL whatever is left in the group (tool children), even if claude itself exited.
    _signal_group(proc.pid, signal.SIGKILL)
    await proc.wait()


async def _drain(readers: asyncio.Future, proc: asyncio.subprocess.Process) -> None:
    """Wait for the pipes to close; a leftover child holding them open gets killed."""
    try:
        await asyncio.wait_for(asyncio.shield(readers), DRAIN_TIMEOUT_S)
        return
    except TimeoutError:
        log.warning("pipes still open after claude exited; killing leftover process group")
    _signal_group(proc.pid, signal.SIGKILL)
    try:
        await asyncio.wait_for(asyncio.shield(readers), 2.0)
    except TimeoutError:
        readers.cancel()


async def _run_once(
    spec: RunSpec,
    argv: list[str],
    env: dict[str, str],
    cancel: asyncio.Event | None,
    on_event: EventCallback | None,
    on_spawn: SpawnCallback | None = None,
) -> _Raw:
    raw = _Raw()
    log.info("launch (cwd=%s): %s", spec.project_dir, format_argv_for_log(argv))
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=spec.project_dir,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            start_new_session=True,
        )
    except OSError as exc:
        raw.spawn_error = f"{type(exc).__name__}: {exc.strerror or exc}"
        return raw
    if on_spawn is not None:
        on_spawn(proc.pid)  # = the process group id (start_new_session)

    assert proc.stdout is not None and proc.stderr is not None
    readers = asyncio.gather(
        _read_stdout(proc.stdout, raw, on_event), _read_stderr(proc.stderr, raw)
    )
    waiter = asyncio.ensure_future(proc.wait())
    cancel_waiter = asyncio.ensure_future(cancel.wait()) if cancel is not None else None
    try:
        watch = {waiter} | ({cancel_waiter} if cancel_waiter else set())
        done, _ = await asyncio.wait(
            watch, timeout=spec.timeout_s, return_when=asyncio.FIRST_COMPLETED
        )
        if waiter not in done:
            raw.killed = "cancel" if cancel_waiter in done else "timeout"
            log.info("killing run (%s)", raw.killed)
            await _kill_group(proc, spec.kill_grace_s)
        await _drain(readers, proc)
    except asyncio.CancelledError:
        await asyncio.shield(_kill_group(proc, spec.kill_grace_s))
        readers.cancel()
        raise
    finally:
        if cancel_waiter is not None:
            cancel_waiter.cancel()
        waiter.cancel()
    raw.exit_code = proc.returncode
    return raw


# --- classification (§7) ------------------------------------------------------------------------

_LIMIT_TEXT = re.compile(r"usage limit|hit your .*limit|limit reached", re.I)
_AUTH_TEXT = re.compile(r"/login|authentication|oauth token", re.I)
_TRANSIENT_STATUS = {None, 408, 409, 429, 529}
_RESET_TEXT = re.compile(
    r"resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?(?:\s*\(([A-Za-z_]+/[A-Za-z_/]+)\))?",
    re.I,
)


def parse_reset_text(text: str, now: datetime | None = None) -> int | None:
    """Parse '… resets 3pm (Europe/Berlin)' / 'resets 11:30' → next such time, unix seconds."""
    m = _RESET_TEXT.search(text)
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2) or 0)
    ampm = (m.group(3) or "").lower()
    if ampm == "pm" and hour < 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    if hour > 23 or minute > 59:
        return None
    tz = None
    if m.group(4):
        try:
            tz = ZoneInfo(m.group(4))
        except (ZoneInfoNotFoundError, ValueError):
            tz = None
    if now is None:
        now = datetime.now().astimezone()
    base = now.astimezone(tz) if tz is not None else now
    when = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if when <= base:
        when += timedelta(days=1)
    return int(when.timestamp())


def _reset_time(rate_limits: list[dict], text: str, now_s: float) -> int | None:
    """Reset time of a usage limit: the rejected window's `resetsAt`, else a time parsed from the
    text, else None (unknown: the worker probes, task 08)."""
    for info in reversed(rate_limits):
        if info.get("status") == "rejected" and isinstance(info.get("resetsAt"), int | float):
            return int(info["resetsAt"])
        for window in (info.get("unifiedWindows") or {}).values():
            if (
                isinstance(window, dict)
                and window.get("status") == "rejected"
                and isinstance(window.get("resetsAt"), int | float)
            ):
                return int(window["resetsAt"])
    return parse_reset_text(text, datetime.fromtimestamp(now_s).astimezone())


def _limit_rejected(rate_limits: list[dict]) -> bool:
    for info in rate_limits:
        if info.get("status") == "rejected":
            return True
        for window in (info.get("unifiedWindows") or {}).values():
            if isinstance(window, dict) and window.get("status") == "rejected":
                return True
    return False


def _parse_task_result(res: dict) -> TaskResult | None:
    candidates: list[Any] = []
    if isinstance(res.get("structured_output"), dict):
        candidates.append(res["structured_output"])
    text = res.get("result")
    if isinstance(text, str) and text.strip().startswith("{"):
        try:
            candidates.append(json.loads(text))
        except ValueError:
            pass
    for cand in candidates:
        try:
            return TaskResult.model_validate(cand)
        except ValidationError:
            continue
    return None


def classify(raw: _Raw, spec: RunSpec, now_s: float | None = None) -> RunOutcome:
    """Turn a finished (or killed) run into an outcome, per the table in docs/architecture.md §7."""
    now_s = time.time() if now_s is None else now_s
    res = raw.result_line
    out = RunOutcome(
        kind="task_failure",
        result=None,
        reason="",
        session_id=spec.session_id,
        exit_code=raw.exit_code,
        session_started=raw.session_started,
        model=raw.model,
        rate_limits=raw.rate_limits,
        last_tool=raw.last_tool,
        raw_result=res,
        **raw.tokens,
    )
    if res is not None:
        denials = res.get("permission_denials")
        out.permission_denials = denials if isinstance(denials, list) else []
        out.num_turns = res.get("num_turns")
        out.duration_ms = res.get("duration_ms")
        out.cost_usd = res.get("total_cost_usd")

    def done(kind: OutcomeKind, reason: str, **kw: Any) -> RunOutcome:
        out.kind = kind
        out.reason = _short(redact(reason), SUMMARY_MAX)
        for k, v in kw.items():
            setattr(out, k, v)
        return out

    # 12. spawn error
    if raw.spawn_error:
        return done(
            "config_error", f"cannot start {resolve_bin(spec)}: {raw.spawn_error}", hold=True
        )
    # 1-2. killed by CTC
    if raw.killed == "cancel":
        return done("cancelled", "cancelled")
    if raw.killed == "timeout":
        return done("timeout", f"timeout after {spec.timeout_s / 60:g} min")

    is_error = bool(res.get("is_error")) if res is not None else None
    text = ""
    if res is not None:
        text = str(res.get("result") or "")
        errors = res.get("errors")
        if not text and isinstance(errors, list) and errors:
            text = str(errors[0])
    status = res.get("api_error_status") if res is not None else None
    stderr = raw.stderr

    # 3. usage limit (a rejected window only counts if the run didn't finish cleanly).
    # Verified 2026-11-29: `api_error: "usage_limit_reached"` with status 429.
    if (
        (_limit_rejected(raw.rate_limits) and is_error is not False)
        or (is_error and res.get("api_error") == "usage_limit_reached")
        or (is_error and status == 429 and _LIMIT_TEXT.search(text))
    ):
        reset = _reset_time(raw.rate_limits, text + "\n" + stderr, now_s)
        return done("usage_limit", _first_line(text) or "usage limit", reset_at=reset)

    if res is not None and is_error:
        # 4. auth
        if status in (401, 403) or _AUTH_TEXT.search(text):
            return done(
                "config_error",
                f"auth problem: {_first_line(text)}. Run `claude /login` on the PC, then `resume`",
                hold=True,
            )
        # 5. unknown model
        if status == 404:
            return done("config_error", f"unknown model {spec.model}")
        # 6. API error that may pass
        if res.get("terminal_reason") == "api_error" and (
            status in _TRANSIENT_STATUS or (isinstance(status, int) and 500 <= status < 600)
        ):
            return done("transient", _first_line(text) or "API error")
        # 7. max turns
        if res.get("subtype") == "error_max_turns":
            return done("task_failure", f"hit max turns {spec.max_turns}")
        # 8. other error result
        return done("task_failure", _first_line(text) or str(res.get("subtype") or "error"))

    if res is None:
        code = raw.exit_code
        # 9. killed by a signal we didn't send
        if code is not None and (code < 0 or code in (137, 143)):
            return done("transient", f"claude was killed (exit {code})")
        # 10. resume target missing (the caller relaunches once)
        if code == 1 and "No conversation found" in stderr:
            return done("config_error", "no conversation found for this session")
        # 11. startup error
        if code not in (0, None):
            return done("config_error", _first_line(stderr) or f"claude exited with {code}")
        # exit 0 but no result line
        return done("task_failure", "no result (claude printed no result line)")

    # 13-14. clean finish
    result = _parse_task_result(res)
    if result is None:
        return done("task_failure", "no result (no valid structured output)")
    result.summary = _short(redact(result.summary), SUMMARY_MAX)
    result.questions = [redact(q) for q in result.questions if q.strip()]
    out.result = result
    if result.status == "REVIEW" and not result.questions:
        return done("task_failure", "REVIEW without questions")
    return done("result", result.summary)


# --- entry point --------------------------------------------------------------------------------


def _check_spec(spec: RunSpec) -> str | None:
    if spec.effort not in EFFORTS:
        return f"invalid effort {spec.effort!r} (use {'|'.join(EFFORTS)})"
    try:
        uuid.UUID(spec.session_id)
    except ValueError:
        return f"invalid session id {spec.session_id!r}"
    if not Path(spec.project_dir).is_dir():
        return f"project folder not found: {spec.project_dir}"
    if not spec.model.strip():
        return "no model given"
    return None


async def run_task(
    spec: RunSpec,
    *,
    cancel: asyncio.Event | None = None,
    on_event: EventCallback | None = None,
    env: Mapping[str, str] | None = None,
    on_spawn: SpawnCallback | None = None,
) -> RunOutcome:
    """Run one task.

    Set `cancel` to stop it (outcome `cancelled`); `on_event` sees every parsed JSON line;
    `on_spawn` gets the process group id of each launch (the worker stores it for recovery).
    """
    started = time.monotonic()
    problem = _check_spec(spec)
    if problem:
        return RunOutcome(
            kind="config_error", result=None, reason=problem, session_id=spec.session_id
        )

    child = child_env(env)
    argv = build_argv(spec, prompt=spec.prompt, resume=spec.resume)
    raw = await _run_once(spec, argv, child, cancel, on_event, on_spawn)
    resume_lost = False

    if (
        spec.resume
        and raw.result_line is None
        and raw.exit_code == 1
        and not raw.killed
        and "No conversation found" in raw.stderr
    ):
        log.warning("resume found no conversation; relaunching once with --session-id")
        resume_lost = True
        argv = build_argv(spec, prompt=spec.original_prompt or spec.prompt, resume=False)
        raw = await _run_once(spec, argv, child, cancel, on_event, on_spawn)

    outcome = classify(raw, spec)
    outcome.resume_lost = resume_lost
    outcome.wall_ms = int((time.monotonic() - started) * 1000)
    log.info(
        "run finished: kind=%s exit=%s turns=%s reason=%s",
        outcome.kind,
        outcome.exit_code,
        outcome.num_turns,
        outcome.reason,
    )
    return outcome
