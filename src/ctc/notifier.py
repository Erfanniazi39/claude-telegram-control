"""Outgoing text: redaction, splitting, message formats (docs/architecture.md §9) and sending.

Everything the bot says goes through `Notifier.send`, which redacts first and splits second, so a
secret can't be cut in two and slip past the patterns. Messages are plain text (no parse mode), so
user content can never break them.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import shlex
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol

from telegram import (
    Bot,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    ReplyKeyboardMarkup,
)
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError, TimedOut

from ctc.db import Job
from ctc.runner import TOKEN_FIELDS, RunOutcome, redact

log = logging.getLogger("ctc.notifier")

MESSAGE_LIMIT = 4000  # UTF-16 units; Telegram's own limit is 4096
QUESTION_MAX = 500
SEND_ATTEMPTS = 3
OUTBOX_RETRY_S = 30.0  # how often queued messages are retried while Telegram is unreachable
LATE_S = 120  # a queued message delivered this much later says when it was written

Rows = list[list[tuple[str, str]]]  # inline buttons: rows of (label, callback data)
Markup = InlineKeyboardMarkup | ReplyKeyboardMarkup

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


def format_tokens(count: int) -> str:
    """950 → "950", 21_400 → "21k", 1_840_000 → "1.84M"."""
    if count < 1000:
        return str(count)
    if count < 999_500:
        return f"{round(count / 1000)}k"
    return f"{count / 1_000_000:.2f}M"


def total_tokens(job: Job) -> int | None:
    """Input + output + cache write + cache read; None when none of them is known."""
    known = [v for name in TOKEN_FIELDS if (v := getattr(job, name)) is not None]
    return sum(known) if known else None


def _window_delta(name: str, start: float | None, end: float | None) -> str | None:
    if start is None or end is None:
        return None
    delta = round((end - start) * 100)
    return f"{name} reset" if delta < 0 else f"{name} +{delta}%"


def usage_line(job: Job) -> str | None:
    """The 📊 line under ✅ ❓ ⛔: the job's tokens over all launches and how far the usage windows
    moved. Unknown parts are left out; without token counts there is no line."""
    total = total_tokens(job)
    if not total:
        return None
    cache = [
        v for v in (job.cache_creation_input_tokens, job.cache_read_input_tokens) if v is not None
    ]
    split = [
        f"{label} {format_tokens(value)}"
        for label, value in (
            ("in", job.input_tokens),
            ("out", job.output_tokens),
            ("cache", sum(cache) if cache else None),
        )
        if value is not None
    ]
    parts = [
        f"📊 {format_tokens(total)} tokens ({' · '.join(split)})",
        _window_delta("5-hour", job.five_hour_start, job.five_hour_end),
        _window_delta("7-day", job.seven_day_start, job.seven_day_end),
    ]
    return " · ".join(p for p in parts if p)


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
    usage: str | None = None,
) -> str:
    """`follow_up`: how to go on (chain hints from the worker); replaces the single-run hints.
    `next_up`: the chain's next task for ✅, e.g. "02 (Haiku · low)".
    `usage`: the job's 📊 line (`usage_line`), not shown on a usage-limit message."""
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
    spent = f"\n{usage}" if usage else ""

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
        return " · ".join(parts) + spent + _denials(outcome) + tail

    if result and result.status == "REVIEW":
        lines = review_lines(project, task, result.summary, result.questions)
        return "\n".join(lines) + spent + tail + on_pc + _denials(outcome)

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
    return head + spent + tail + on_pc + _denials(outcome)


# --- sending ------------------------------------------------------------------------------------


class Outbox(Protocol):
    """Where undeliverable messages wait (the SQLite store implements it)."""

    def now(self) -> int: ...
    def outbox_add(
        self, texts: list[str], job_id: int | None = None, round_: int | None = None
    ) -> None: ...
    def outbox_size(self) -> int: ...
    def outbox_entries(self, limit: int = 20) -> list: ...
    def outbox_delivered(self, entry_id: int, message_id: int) -> None: ...
    def outbox_drop(self, entry_id: int) -> None: ...


class Notifier:
    """Sends text to the owner's private chat. Never raises for Telegram errors.

    With an outbox (task 08): a message that can't be sent because Telegram is unreachable is
    stored, and so is every later one while the outbox is not empty (order is kept). A background
    flusher retries every `retry_s`; `flush()` is also called when an update arrives, which proves
    the network is back. A message delivered more than `late_s` late says when it was written.
    """

    def __init__(
        self,
        bot: Bot,
        chat_id: int,
        redactor: Redactor,
        outbox: Outbox | None = None,
        *,
        retry_s: float = OUTBOX_RETRY_S,
        late_s: int = LATE_S,
        sleep: Callable[[float], Awaitable[object]] | None = None,
    ):
        self._bot = bot
        self._chat_id = chat_id
        self.redactor = redactor
        self._outbox = outbox
        self._retry_s = retry_s
        self._late_s = late_s
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None

    @property
    def pending(self) -> int:
        """Messages waiting in the outbox."""
        return self._outbox.outbox_size() if self._outbox is not None else 0

    async def send(
        self,
        text: str,
        *,
        buttons: Rows | None = None,
        keyboard: list[list[str]] | None = None,
    ) -> bool:
        """True if every part arrived now (False also when it was queued for later). `buttons`
        (inline) or `keyboard` (the persistent reply keyboard) go on the last part; a part that
        has to wait in the outbox loses them (a button tapped hours later is worse than none)."""
        markup: Markup | None = None
        if buttons:
            markup = self._inline(buttons)
        elif keyboard:
            markup = ReplyKeyboardMarkup(keyboard, resize_keyboard=True, is_persistent=True)
        _, ok = await self._deliver(text, None, markup)
        return ok

    async def send_tracked(
        self,
        text: str,
        track: tuple[int, int] | None = None,
        *,
        buttons: Rows | None = None,
    ) -> list[int]:
        """Like `send`, but returns the ids of the messages that arrived (for reply mapping).
        `track` = (job id, question round): parts that are queued get mapped when delivered."""
        ids, _ = await self._deliver(text, track, self._inline(buttons) if buttons else None)
        return ids

    def _inline(self, rows: Rows) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(self.redactor(label), callback_data=data)
                    for label, data in row
                ]
                for row in rows
            ]
        )

    async def _deliver(
        self, text: str, track: tuple[int, int] | None, markup: Markup | None = None
    ) -> tuple[list[int], bool]:
        chunks = split_message(self.redactor(text))
        ids: list[int] = []
        ok = True
        for index, chunk in enumerate(chunks):
            if self.pending:  # older messages wait: stay behind them
                self._queue(chunks[index:], track)
                return ids, False
            last = markup if index == len(chunks) - 1 else None
            message_id, retryable = await self._send_chunk(chunk, reply_markup=last)
            if message_id is not None:
                ids.append(message_id)
                continue
            ok = False
            if retryable and self._outbox is not None:
                self._queue(chunks[index:], track)
                return ids, False
        return ids, ok

    async def send_buttons(self, text: str, rows: Rows) -> int | None:
        """One message with inline buttons, rows of (label, callback data). Not queued in the
        outbox (a button tapped hours later is worse than none): returns None if it can't be
        sent now. Text beyond one message is cut."""
        chunks = split_message(self.redactor(text))
        chunk = chunks[0] if chunks else "…"
        if len(chunks) > 1:
            chunk += "\n…"
        message_id, _ = await self._send_chunk(chunk, reply_markup=self._inline(rows))
        return message_id

    async def edit(self, message_id: int, text: str, rows: Rows | None = None) -> bool:
        """Replace a message's text and inline buttons (none: they go away). Never raises."""
        chunks = split_message(self.redactor(text))
        try:
            await self._bot.edit_message_text(
                text=chunks[0] if chunks else "…",
                chat_id=self._chat_id,
                message_id=message_id,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
                reply_markup=self._inline(rows) if rows else None,
            )
        except TelegramError as exc:
            if "not modified" in str(exc).lower():  # a refresh with nothing new
                return True
            log.warning("edit failed: %s", type(exc).__name__)
            return False
        return True

    async def remove_buttons(self, message_id: int) -> None:
        """Take the inline buttons off a message, keeping its text. Never raises."""
        try:
            await self._bot.edit_message_reply_markup(chat_id=self._chat_id, message_id=message_id)
        except TelegramError as exc:
            if "not modified" not in str(exc).lower():
                log.warning("removing buttons failed: %s", type(exc).__name__)

    def _queue(self, chunks: list[str], track: tuple[int, int] | None) -> None:
        assert self._outbox is not None
        job_id, round_ = track if track else (None, None)
        self._outbox.outbox_add(chunks, job_id, round_)
        log.warning("Telegram unreachable: %d message part(s) queued", len(chunks))

    # --- the outbox -----------------------------------------------------------------------------

    async def flush(self) -> bool:
        """Send queued messages in order. True when the outbox is empty afterwards."""
        if self._outbox is None:
            return True
        async with self._lock:
            sent = 0
            while entries := self._outbox.outbox_entries(20):
                for entry in entries:
                    text = entry.text
                    if self._outbox.now() - entry.created_at >= self._late_s:
                        text = f"🕓 from {format_clock(entry.created_at)}: {text}"
                    message_id, retryable = await self._send_chunk(text)
                    if message_id is not None:
                        self._outbox.outbox_delivered(entry.id, message_id)
                        sent += 1
                    elif retryable:
                        return False
                    else:  # Telegram refuses it for good; waiting won't help
                        self._outbox.outbox_drop(entry.id)
            if sent:
                log.info("outbox flushed: %d message part(s) delivered", sent)
            return True

    def wake_flush(self) -> None:
        self._wake.set()

    def start(self) -> None:
        if self._outbox is not None and self._task is None:
            self._task = asyncio.create_task(self._flush_loop(), name="ctc-outbox")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _flush_loop(self) -> None:
        while True:
            self._wake.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self._retry_s)
            if self.pending:
                try:
                    await self.flush()
                except Exception:
                    log.exception("outbox flush failed")

    # --- one message part -----------------------------------------------------------------------

    async def _send_chunk(
        self, chunk: str, reply_markup: Markup | None = None
    ) -> tuple[int | None, bool]:
        """(message id or None, whether a later try could work)."""
        timed_out = False
        extra = {"reply_markup": reply_markup} if reply_markup is not None else {}
        for attempt in range(1, SEND_ATTEMPTS + 1):
            try:
                sent = await self._bot.send_message(
                    chat_id=self._chat_id,
                    text=chunk,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                    **extra,
                )
                return getattr(sent, "message_id", 0), False  # None only from test doubles
            except RetryAfter as exc:
                wait = exc.retry_after
                if isinstance(wait, timedelta):
                    wait = wait.total_seconds()
                error, delay = exc, min(float(wait) + 1, 60.0)
            except BadRequest as exc:  # a NetworkError subclass, but retrying can't help
                log.error("send rejected: %s", exc)
                return None, False
            except TimedOut as exc:
                # The message may have arrived, so retry only once (a duplicate beats a loss).
                if timed_out:
                    log.error("send timed out twice")
                    return None, True
                timed_out, error, delay = True, exc, 2.0
            except NetworkError as exc:
                error, delay = exc, 2.0 * attempt
            except TelegramError as exc:
                log.error("send failed: %s", exc)
                return None, False
            log.warning("send attempt %d failed: %s", attempt, type(error).__name__)
            if attempt < SEND_ATTEMPTS:
                await (self._sleep or asyncio.sleep)(delay)
        log.error("message not sent after %d attempts", SEND_ATTEMPTS)
        return None, True
