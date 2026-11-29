"""Outgoing text: redaction, splitting, message formats (docs/architecture.md §9) and sending.

Everything the bot says goes through `Notifier.send`, which redacts first and splits second, so a
secret can't be cut in two and slip past the patterns. Messages are plain text (no parse mode), so
user content can never break them.
"""

from __future__ import annotations

import asyncio
import logging
import re
import shlex
import time
from datetime import datetime, timedelta
from pathlib import Path

from telegram import Bot, LinkPreviewOptions
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError, TimedOut

from ctc.runner import RunOutcome, redact

log = logging.getLogger("ctc.notifier")

MESSAGE_LIMIT = 4000  # UTF-16 units; Telegram's own limit is 4096
QUESTION_MAX = 500
SEND_ATTEMPTS = 3

# --- redaction ----------------------------------------------------------------------------------

_PATTERNS = [
    re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S
    ),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),  # sk-… API keys
    re.compile(r"\bxox[abeoprs]-[A-Za-z0-9-]{10,}"),  # Slack
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),  # AWS access key id
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),  # JWT
]
_URL_CREDENTIALS = re.compile(r"(\b[a-z][a-z0-9+.-]*://)[^\s/@:]*:[^\s/@]+@", re.I)
# `KEY=value` at the start of a line (any upper-case key), or UPPER_SNAKE=value anywhere.
_ENV_LINE = re.compile(
    r"^([ \t]*(?:[-+>*][ \t]*)?(?:export[ \t]+)?[A-Z][A-Z0-9_]+)=(?!<redacted>)[^\n]*\S[^\n]*$",
    re.M,
)
_ENV_INLINE = re.compile(
    r"""\b([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)=(?!<redacted>)("[^"\n]*"|'[^'\n]*'|\S+)"""
)
_LONG_RUN = re.compile(r"(?<![A-Za-z0-9+/=_-])[A-Za-z0-9+/=_-]{40,}")


def _redact_long_run(match: re.Match[str]) -> str:
    run = match.group(0)
    if re.fullmatch(r"[0-9a-fA-F]+", run):
        return "<redacted>"
    # Paths and slugs are made of short parts; keys have a long part mixing letters and digits.
    for part in re.split(r"[/_-]", run):
        if len(part) >= 24 and re.search(r"\d", part) and re.search(r"[A-Za-z]", part):
            return "<redacted>"
    return run


class Redactor:
    def __init__(self, token: str = "", user_id: int | None = None, home: Path | None = None):
        self._token = token
        self._user_id = (
            re.compile(rf"(?<!\d){user_id}(?!\d)") if user_id and len(str(user_id)) >= 5 else None
        )
        home_str = str(home if home is not None else Path.home()).rstrip("/")
        self._home = re.compile(re.escape(home_str) + r"(?![A-Za-z0-9_-])") if home_str else None

    def __call__(self, text: str) -> str:
        if self._token:
            text = text.replace(self._token, "<redacted>")
        for pat in _PATTERNS:
            text = pat.sub("<redacted>", text)
        text = _URL_CREDENTIALS.sub(r"\1<redacted>@", text)
        text = _ENV_LINE.sub(r"\1=<redacted>", text)
        text = _ENV_INLINE.sub(r"\1=<redacted>", text)
        text = redact(text)  # the runner's token shapes
        text = _LONG_RUN.sub(_redact_long_run, text)
        if self._user_id:
            text = self._user_id.sub("<user-id>", text)
        if self._home:
            text = self._home.sub("~", text)
        return text


class RedactingFormatter(logging.Formatter):
    """Redacts the whole formatted record, tracebacks included."""

    def __init__(self, redactor: Redactor, fmt: str):
        super().__init__(fmt)
        self._redactor = redactor

    def format(self, record: logging.LogRecord) -> str:
        return self._redactor(super().format(record))


# --- splitting ----------------------------------------------------------------------------------


def _units(char: str) -> int:
    return 2 if ord(char) > 0xFFFF else 1


def split_message(text: str, limit: int = MESSAGE_LIMIT) -> list[str]:
    """Split into chunks of at most `limit` UTF-16 units, preferably at a newline, then a space."""
    chunks: list[str] = []
    rest = text.strip("\n")
    while rest:
        used, end = 0, 0
        while end < len(rest) and used + _units(rest[end]) <= limit:
            used += _units(rest[end])
            end += 1
        if end == len(rest):
            chunks.append(rest)
            break
        end = max(end, 1)  # always make progress
        cut = rest.rfind("\n", 1, end + 1)
        if cut == -1:
            cut = rest.rfind(" ", 1, end + 1)
        if cut == -1:
            chunk, rest = rest[:end], rest[end:]
        else:
            chunk, rest = rest[:cut], rest[cut + 1 :]
        if chunk.strip():
            chunks.append(chunk)
    return [c for c in chunks if c.strip()]


# --- message formats (§9) -----------------------------------------------------------------------


def task_label(project: str, task: int) -> str:
    return f"{project} · Task {task:02d}"


def start_message(project: str, task: int, model: str, effort: str) -> str:
    return f"▶️ {task_label(project, task)} · {model.capitalize()} · {effort}"


def format_duration(seconds: float) -> str:
    return f"{int(seconds)} s" if seconds < 60 else f"{round(seconds / 60)} min"


def format_clock(when: int, now: float | None = None) -> str:
    at = datetime.fromtimestamp(when).astimezone()
    today = datetime.fromtimestamp(time.time() if now is None else now).astimezone().date()
    return at.strftime("%H:%M" if at.date() == today else "%a %H:%M")


def resume_command(project_dir: Path, session_id: str) -> str:
    """Shell command to open the run's session on the PC. Keeps `~` outside the quotes."""
    try:
        rel = project_dir.relative_to(Path.home())
    except ValueError:
        folder = shlex.quote(str(project_dir))
    else:
        folder = "~" if rel == Path(".") else f"~/{shlex.quote(str(rel))}"
    return f"cd {folder} && claude --resume {session_id}"


def _denials(outcome: RunOutcome) -> str:
    seen: list[str] = []
    for denial in outcome.permission_denials:
        if not isinstance(denial, dict):
            continue
        name = str(denial.get("tool_name") or "?")
        inp = denial.get("tool_input")
        detail = ""
        if isinstance(inp, dict):
            detail = str(inp.get("command") or inp.get("file_path") or inp.get("url") or "")
        detail = " ".join(redact(detail).split())[:80]
        item = f"{name}({detail})" if detail else name
        if item not in seen:
            seen.append(item)
    if not seen:
        return ""
    more = f" (+{len(seen) - 5} more)" if len(seen) > 5 else ""
    return "\n🔐 denied: " + ", ".join(seen[:5]) + more


def outcome_label(outcome: RunOutcome) -> str:
    """One word for `status`."""
    if outcome.kind == "result" and outcome.result:
        return outcome.result.status.lower()
    return outcome.kind.replace("_", " ")


def review_lines(project: str, task: int, summary: str, questions: list[str]) -> list[str]:
    """The ❓ message. Every question is listed (a long message is split when sent)."""
    lines = [f"❓ {task_label(project, task)} needs you:"]
    if summary:
        lines.append(summary)
    for number, question in enumerate(questions, 1):
        if len(question) > QUESTION_MAX:
            question = question[: QUESTION_MAX - 1] + "…"
        lines.append(f"{number}. {question}")
    lines.append(f"Reply to this message, or send: answer {project} {task}: <text>")
    return lines


def outcome_message(
    project: str,
    task: int,
    outcome: RunOutcome,
    project_dir: Path,
    now: float | None = None,
    *,
    follow_up: str | None = None,
    next_up: str | None = None,
) -> str:
    """`follow_up`: how to go on (chain hints from the worker); replaces the single-run hints.
    `next_up`: the chain's next task for ✅, e.g. "02 (Haiku · low)"."""
    label = task_label(project, task)
    result = outcome.result if outcome.kind == "result" else None
    duration = format_duration(outcome.wall_ms / 1000) if outcome.wall_ms is not None else None
    on_pc = (
        f"\nTo continue on the PC: {resume_command(project_dir, outcome.session_id)}"
        if outcome.session_started
        else ""
    )
    again = f"run {project} {task}"
    tail = f"\n{follow_up}" if follow_up else ""

    if result and result.status == "DONE":
        parts = [f"✅ {label} done — {result.summary}"]
        if result.tests:
            parts.append(f"tests {result.tests}")
        if result.commit:
            parts.append(f"commit {result.commit}")
        if duration:
            parts.append(duration)
        if next_up:
            parts.append(f"next: {next_up}")
        return " · ".join(parts) + _denials(outcome) + tail

    if result and result.status == "REVIEW":
        lines = review_lines(project, task, result.summary, result.questions)
        return "\n".join(lines) + tail + on_pc + _denials(outcome)

    if outcome.kind == "usage_limit":
        reset = f", resets {format_clock(outcome.reset_at, now)}" if outcome.reset_at else ""
        text = f"⏸️ {label} — usage limit{reset}."
        text += tail if follow_up else f" Send `{again}` after that."
        return text + on_pc + _denials(outcome)

    if result:  # BLOCKED or FAILED
        head = f"⛔ {label} {result.status.lower()} — {result.summary}"
    elif outcome.kind == "transient":
        head = f"⛔ {label} failed — {outcome.reason}."
        if not follow_up:
            head += f" Send `{again}` to try again."
    elif outcome.kind == "config_error":
        head = f"⛔ {label} could not run — {outcome.reason}"
        if outcome.hold:
            head += "\nFix this on the PC; every run will fail until then."
    elif outcome.kind == "cancelled":
        head = f"⛔ {label} cancelled"
    else:  # timeout, task_failure
        head = f"⛔ {label} failed — {outcome.reason}"
    if duration:
        head += f" · {duration}"
    return head + tail + on_pc + _denials(outcome)


# --- sending ------------------------------------------------------------------------------------


class Notifier:
    """Sends text to the owner's private chat. Never raises for Telegram errors."""

    def __init__(self, bot: Bot, chat_id: int, redactor: Redactor):
        self._bot = bot
        self._chat_id = chat_id
        self.redactor = redactor

    async def send(self, text: str) -> bool:
        ok = True
        for chunk in split_message(self.redactor(text)):
            ok = await self._send_chunk(chunk) is not None and ok
        return ok

    async def send_tracked(self, text: str) -> list[int]:
        """Like `send`, but returns the ids of the messages that arrived (for reply mapping)."""
        ids = []
        for chunk in split_message(self.redactor(text)):
            if (message_id := await self._send_chunk(chunk)) is not None:
                ids.append(message_id)
        return ids

    async def _send_chunk(self, chunk: str) -> int | None:
        timed_out = False
        for attempt in range(1, SEND_ATTEMPTS + 1):
            try:
                sent = await self._bot.send_message(
                    chat_id=self._chat_id,
                    text=chunk,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
                return getattr(sent, "message_id", 0)  # None only from test doubles
            except RetryAfter as exc:
                wait = exc.retry_after
                if isinstance(wait, timedelta):
                    wait = wait.total_seconds()
                error, delay = exc, min(float(wait) + 1, 60.0)
            except BadRequest as exc:  # a NetworkError subclass, but retrying can't help
                log.error("send rejected: %s", exc)
                return None
            except TimedOut as exc:
                # The message may have arrived, so retry only once (a duplicate beats a loss).
                if timed_out:
                    log.error("send timed out twice")
                    return None
                timed_out, error, delay = True, exc, 2.0
            except NetworkError as exc:
                error, delay = exc, 2.0 * attempt
            except TelegramError as exc:
                log.error("send failed: %s", exc)
                return None
            log.warning("send attempt %d failed: %s", attempt, type(error).__name__)
            if attempt < SEND_ATTEMPTS:
                await asyncio.sleep(delay)
        log.error("message not sent after %d attempts", SEND_ATTEMPTS)
        return None
