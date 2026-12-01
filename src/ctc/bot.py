"""Telegram application: owner-only filter, command parsing, and the queue commands (§9).

Commands only write to the SQLite store and wake the worker; the worker runs the jobs.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import secrets
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

import httpx
from telegram import BotCommand, Update
from telegram.error import BadRequest, NetworkError, TelegramError, TimedOut
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)
from telegram.request import BaseRequest, HTTPXRequest

from ctc import menus
from ctc.answers import parse_answers, question_message, questions_of, unanswered
from ctc.approvals import CALLBACK_PREFIX, SOCKET_FILE, Approvals
from ctc.config import Settings, env_file_path
from ctc.db import DB_FILE, PAUSING, TIMERS, Job, NewJob, Store
from ctc.digest import (
    DIGEST_KEY,
    day_of,
    day_start,
    digest_text,
    due,
    parse_time,
    passed,
    settings_of,
)
from ctc.notifier import Notifier, Redactor, format_clock, format_duration, task_label
from ctc.permissions import deny_rules, protected_paths
from ctc.registry import (
    Project,
    ProjectsError,
    Task,
    TaskTableError,
    allowlist_ignored,
    find_project,
    load_projects,
    load_tasks,
)
from ctc.retry import RetryPolicy
from ctc.runner import run_task
from ctc.watchdog import (
    RESTART_WINDOW_S,
    STARTS_KEY,
    Heartbeat,
    note_start,
    watchdog_interval,
)
from ctc.worker import (
    RATE_KEY,
    WINDOW_NAMES,
    RunFunction,
    Worker,
    continue_prompt,
    job_label,
    model_effort,
    usage_suffix,
)

log = logging.getLogger("ctc.bot")

IGNORED_LOG_INTERVAL_S = 60.0
SHUTDOWN_MARGIN_S = 10.0
MAX_CHAIN = 30
DIGEST_CHECK_S = 30.0
MENU_MEMORY = 50  # confirm screens and tick lists remembered; older ones count as out of date

HELP_TEXT = """Commands (plain text or /slash):
menu — run and manage tasks with buttons
ping — alive check
help — this list
status — current job, queue, paused chains, last results
digest — today's summary · digest on|off|HH:MM — the daily one
run <project> <N> — run task N of a project
run <project> N-M · run <project> N,M,K — a chain; it pauses on review, blocked or failed
next <project> — run the next unfinished task
queue — waiting jobs · clear — remove them
stop — finish the current job, then hold · resume — release the hold, or end a usage-limit wait
cancel — kill the current job now, or drop one waiting to retry
continue <chain> — resume a paused chain
questions — tasks waiting for your answers
answer <project> <N>: <text> — or reply to the ❓ message
skip <project> <N> — leave a paused task and go on with its chain
projects — registered projects and their task counts
tasks <project> — a project's task table"""

_UNKNOWN = "Unknown command. Send help."
_KEYBOARD_TEXT = "Buttons are ready below. Send help for the text commands."

# Telegram's `/` list (setMyCommands). Commands with arguments answer with their usage.
BOT_COMMANDS = (
    ("menu", "Run and manage tasks with buttons"),
    ("status", "Current job, queue and last results"),
    ("questions", "Tasks waiting for your answers"),
    ("queue", "Waiting jobs"),
    ("run", "run <project> <N>"),
    ("next", "next <project>"),
    ("tasks", "tasks <project>"),
    ("projects", "Registered projects"),
    ("answer", "answer <project> <N>: <text>"),
    ("skip", "skip <project> <N>"),
    ("continue", "continue <chain>"),
    ("cancel", "Kill the current job"),
    ("stop", "Finish the current job, then hold"),
    ("resume", "Release the hold"),
    ("clear", "Remove waiting jobs"),
    ("digest", "Today's summary"),
    ("ping", "Alive check"),
    ("help", "All commands"),
)

# --- command parsing ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Command:
    # ping | help | status | run | next | queue | clear | stop | resume | cancel | continue
    # | projects | tasks | questions | answer | skip | digest | start | menu | pick | error
    name: str
    project: str = ""
    tasks: tuple[int, ...] = ()
    chain: int = 0  # continue: 0 = the only paused chain
    error: str = ""
    body: str = ""  # answer: the text, newlines kept


_RUN_USAGE = "Usage: run <project> <N>, N-M or N,M,K, for example: run example 3-5"
_TASKS_USAGE = "Usage: tasks <project>, for example: tasks example"
_NEXT_USAGE = "Usage: next <project>, for example: next example"
_CONTINUE_USAGE = "Usage: continue <chain>, for example: continue 3"
_ANSWER_USAGE = "Usage: answer <project> <N>: <text>, for example: answer example 3: yes"
_SKIP_USAGE = "Usage: skip <project> <N>, for example: skip example 3"
_DIGEST_USAGE = "Usage: digest, digest on, digest off or digest HH:MM"
_NO_ARGS = ("ping", "help", "status", "projects", "queue", "clear", "stop", "resume", "cancel") + (
    "questions",
    "menu",
)
# Matched on the raw message, so the answer keeps its line breaks.
_ANSWER = re.compile(r"\s*\S+\s+(\S+)\s+#?([0-9]{1,3})(?:\s*:|(?=\s))(.*)", re.S)
_ITEM = re.compile(r"([0-9]{1,3})(?:-([0-9]{1,3}))?")


def parse_tasks(text: str) -> tuple[int, ...] | str:
    """'3' · '3-5' · '3,5,8' · '1-3,7' → task numbers in order, or an error text."""
    numbers: list[int] = []
    for item in text.split(","):
        match = _ITEM.fullmatch(item)
        if not match:
            return _RUN_USAGE
        first = int(match.group(1))
        last = int(match.group(2)) if match.group(2) else first
        if first == 0 or last < first:
            return _RUN_USAGE
        if last - first >= MAX_CHAIN:
            return f"A chain can have at most {MAX_CHAIN} tasks."
        numbers.extend(range(first, last + 1))
    if len(numbers) > MAX_CHAIN:
        return f"A chain can have at most {MAX_CHAIN} tasks."
    if len(set(numbers)) != len(numbers):
        return "A task appears twice in that list."
    return tuple(numbers)


def parse_command(text: str) -> Command:
    if name := menus.KEYBOARD_COMMANDS.get(text.strip()):
        return Command(name)
    words = text.split()
    unknown = Command("error", error=_UNKNOWN)
    if not words:
        return unknown
    verb = words[0].lower()
    if verb.startswith("/"):
        verb = verb[1:].split("@", 1)[0]
    args = words[1:]
    if verb == "start":  # Telegram sends /start (sometimes with a payload) on first contact
        return Command("start")
    if verb in _NO_ARGS and not args:
        return Command(verb)
    if verb == "digest":
        arg = args[0].lower() if len(args) == 1 else ""
        if not args:
            return Command("digest")
        if arg in ("on", "off") or (arg := parse_time(arg)):
            return Command("digest", body=arg)
        return Command("error", error=_DIGEST_USAGE)
    if verb == "answer":
        match = _ANSWER.fullmatch(text)
        if match is None or not match.group(3).strip():
            return Command("error", error=_ANSWER_USAGE)
        task = (int(match.group(2)),)
        return Command("answer", project=match.group(1), tasks=task, body=match.group(3).strip())
    if verb == "skip":
        if len(args) != 2 or not re.fullmatch(r"#?[0-9]{1,3}:?", args[1]):
            return Command("error", error=_SKIP_USAGE)
        return Command("skip", project=args[0], tasks=(int(args[1].strip("#:")),))
    if verb in ("tasks", "next"):
        if len(args) != 1:
            return Command("error", error=_TASKS_USAGE if verb == "tasks" else _NEXT_USAGE)
        return Command(verb, project=args[0])
    if verb == "continue":
        if not args:
            return Command("continue")
        if len(args) == 1 and re.fullmatch(r"#?[0-9]{1,9}", args[0]):
            return Command("continue", chain=int(args[0].lstrip("#")))
        return Command("error", error=_CONTINUE_USAGE)
    if verb != "run":
        return unknown
    if len(args) < 2:
        return Command("error", error=_RUN_USAGE)
    tasks = parse_tasks("".join(args[1:]))  # "1, 2" and "1 - 3" work too
    if isinstance(tasks, str):
        return Command("error", error=tasks)
    return Command("run", project=args[0], tasks=tasks)


# --- the bot ------------------------------------------------------------------------------------


def _lookup(projects: list[Project], name: str) -> Project | str:
    """The project, or the reply saying it's unknown."""
    if project := find_project(projects, name):
        return project
    known = ", ".join(p.name for p in projects)
    return f"Unknown project: {name[:40]}. Known: {known}"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


@dataclass(frozen=True)
class Confirm:
    """A confirm screen waiting for its tap. Used once; forgotten after a restart."""

    message_id: int
    project: str = ""  # "" = the clear confirmation
    numbers: tuple[int, ...] = ()
    shown: tuple = ()  # `_as_shown` when the screen was made
    back: str = ""
    job: tuple[int, int] = (0, 0)  # clear: (job id, finished_at) it was asked from


def _remember(memory: dict, key: object, value: object) -> None:
    memory.pop(key, None)
    memory[key] = value
    while len(memory) > MENU_MEMORY:
        del memory[next(iter(memory))]


def _as_shown(project: Project, board: menus.Board, numbers: list[int]) -> tuple:
    """What a confirm screen says about its tasks; Start is refused if any of it changed."""
    views = [board.view(n) for n in numbers]
    rows = tuple(
        (v.task.model_for(project), v.task.effort_for(project), v.state, v.stale_done)
        for v in views
    )
    return rows, tuple(board.warnings(numbers))


class Reply(str):
    """A text reply that may carry one row of inline buttons."""

    buttons: list[tuple[str, str]] = []


class CtcBot:
    def __init__(
        self,
        settings: Settings,
        notifier: Notifier,
        store: Store,
        run: RunFunction = run_task,
    ):
        self.settings = settings
        self.notifier = notifier
        self.store = store
        protected = protected_paths(settings.ctc_data_dir, env_file_path())
        timeout_s = settings.ctc_permission_timeout_minutes * 60
        self.approvals: Approvals | None = (
            Approvals(
                settings.ctc_data_dir / SOCKET_FILE,
                notifier,
                timeout_s=timeout_s,
                protected=protected,
            )
            if timeout_s > 0
            else None
        )
        self.worker = Worker(
            store,
            notifier,
            self.resolve_project,
            run=run,
            claude_bin=settings.claude_bin,
            policy=RetryPolicy.from_settings(settings),
            approvals=self.approvals,
            deny_rules=deny_rules(protected),
        )
        self._ignored = 0
        self._ignored_logged_at: float | None = None
        self._digest_task: asyncio.Task | None = None
        self._beat_task: asyncio.Task | None = None
        self.heartbeat: Heartbeat | None = None
        self._confirms: dict[str, Confirm] = {}
        self._used: dict[str, str] = {}  # nonce → the toast for a second tap
        self._chosen: dict[tuple[int, str], set[int]] = {}  # (message id, project) → ticks
        self._commands_task: asyncio.Task | None = None

    def register(self, app: Application) -> None:
        # Group -1 runs before every other handler and sees every update type.
        app.add_handler(TypeHandler(Update, self.guard), group=-1)
        # New messages only: editing an old `run` message must not run it again.
        app.add_handler(MessageHandler(filters.TEXT & filters.UpdateType.MESSAGE, self.on_message))
        app.add_handler(CallbackQueryHandler(self.on_callback, pattern=rf"^{CALLBACK_PREFIX}:"))
        app.add_handler(CallbackQueryHandler(self.on_menu, pattern=menus.CALLBACK_PATTERN))
        app.add_error_handler(self.on_error)

    # --- lifecycle ------------------------------------------------------------------------------

    async def start(self, app: Application | None = None) -> None:
        """post_init: recover from a crash, say hello, start the outbox and the worker."""
        recovered = await self.worker.recover()
        queued = sum(j.status == "QUEUED" for j in self.store.waiting_jobs())
        parts = []
        if recovered:
            parts.append(f"{_plural(len(recovered), 'interrupted job')} recovered")
        if queued:
            parts.append(f"{queued} queued")
        if paused := len(self.store.paused_chains()):
            parts.append(_plural(paused, "paused chain"))
        announce, starts = note_start(self.store.get_kv(STARTS_KEY), self.store.now())
        self.store.set_kv(STARTS_KEY, starts)
        text = "🟢 CTC online" + (f" — {', '.join(parts)}" if parts else "")
        if self.approvals is not None and (problem := await self.approvals.start()):
            log.error("permission buttons off: %s", problem)
            text += f"\n⚠️ Permission buttons are off ({problem}); such calls are denied."
        later = self.worker.held or self.worker.limit_pause
        for item in recovered:
            job = item.job
            if job.status == "FAILED":
                text += (
                    f"\n⛔ {job_label(job)} was {job.reason}, so it stopped."
                    f" Send: continue {job.chain_id} · or skip {job.project} {job.task}"
                    f"{usage_suffix(job)}"
                )
                continue
            when = "when the queue runs again" if later else "now"
            text += f"\n🔁 {job_label(job)} was interrupted by the restart and resumes {when}."
            if item.dirty:
                text += (
                    " Its project has uncommitted changes, so it will check git status and"
                    " finish or clean up."
                )
        recovered_ids = {item.job.id for item in recovered}
        now = self.store.now()
        for job in self.store.timer_jobs():
            if job.status == "RETRY_WAIT" and job.id not in recovered_ids:
                at = format_clock(job.not_before or now, now)
                text += f"\n⏳ {job_label(job)} retries at {at} ({job.reason})."
        if line := self._limit_line():
            text += f"\n{line}"
        if self.worker.held:
            text += f"\n⏸️ Queue held: {self.worker.held}. Send resume when ready."
        if announce == "hello":
            await self.notifier.send(text, keyboard=menus.KEYBOARD)
        else:  # crash loop: one warning, then quiet. A job given up on is still reported.
            log.warning("restart %d within the window", len(starts["times"]))
            lines = [line for line in text.splitlines() if line.startswith("⛔")]
            if announce == "warn":
                lines.insert(
                    0,
                    f"⚠️ CTC restarted {len(starts['times'])} times in"
                    f" {RESTART_WINDOW_S // 60} min. No more online messages until it settles;"
                    " check the log: journalctl --user -u ctc",
                )
            if lines:
                await self.notifier.send("\n".join(lines))
        for job in self.store.review_jobs():  # a ❓ lost to a crash or a failed send
            if not self.store.questions_sent(job):
                await self.ask(job)
        self.notifier.start()
        self.worker.start()
        self._digest_task = asyncio.create_task(self._digest_loop(), name="ctc-digest")
        if app is not None:  # in the background: Telegram being slow must not delay the worker
            self._commands_task = asyncio.create_task(self._set_commands(app), name="ctc-commands")
        if self.heartbeat is None and (interval := watchdog_interval()):
            self.heartbeat = Heartbeat(interval)
            self.heartbeat.start()
        if self.heartbeat is not None:
            self._beat_task = asyncio.create_task(self._beat_loop(), name="ctc-heartbeat")

    async def _set_commands(self, app: Application) -> None:
        try:
            await app.bot.set_my_commands([BotCommand(c, d) for c, d in BOT_COMMANDS])
        except TelegramError as exc:
            log.warning("setMyCommands failed: %s", type(exc).__name__)

    async def _beat_loop(self) -> None:
        """Runs on the event loop: no beats if the loop hangs or the worker has died."""
        while self.worker.task is not None and not self.worker.task.done():
            self.heartbeat.beat()
            await asyncio.sleep(self.heartbeat.interval)
        log.error("worker loop ended; the watchdog will restart the bot")

    async def stop_timers(self) -> None:
        timers = (self._digest_task, self._beat_task, self._commands_task)
        tasks = [t for t in timers if t is not None]
        self._digest_task = self._beat_task = self._commands_task = None
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # --- the digest (task 11) -------------------------------------------------------------------

    def digest_now(self) -> str:
        now = self.store.now()
        text = digest_text(
            now,
            self.store.jobs_since(day_start(now)),
            self.store.paused_chains(),
            len(self.store.waiting_jobs()),
            self._usage_line(),
        )
        return self.notifier.redactor(text)

    async def send_due_digest(self) -> bool:
        now = self.store.now()
        settings = settings_of(self.store.get_kv(DIGEST_KEY))
        if not due(settings, now):
            return False
        # Marked first: a crash while sending must not repeat it (the outbox keeps it anyway).
        self.store.set_kv(DIGEST_KEY, {**settings, "last": day_of(now)})
        await self.notifier.send(self.digest_now())
        return True

    async def _digest_loop(self) -> None:
        while True:
            await asyncio.sleep(DIGEST_CHECK_S)
            try:
                await self.send_due_digest()
            except Exception:
                log.exception("digest failed")

    def digest_command(self, arg: str) -> str:
        if not arg:
            return self.digest_now()
        settings = settings_of(self.store.get_kv(DIGEST_KEY))
        if arg == "off":
            self.store.set_kv(DIGEST_KEY, {**settings, "enabled": False})
            return "🌙 Daily digest off."
        if arg != "on":
            settings["time"] = arg
        settings["enabled"] = True
        # A time already past today starts tomorrow; a later one still fires today.
        now = self.store.now()
        later = not passed(settings, now)
        settings["last"] = None if later else day_of(now)
        self.store.set_kv(DIGEST_KEY, settings)
        day = "today" if later else "tomorrow"
        return f"🌙 Daily digest at {settings['time']}, next {day}."

    async def shutdown(self, app: Application | None = None) -> None:
        """post_stop: kill a running claude and wait until it is really gone.

        claude has its own process group, so returning early would leave it running. The job
        stays RUNNING in the database and is resumed at the next start.
        """
        await self.stop_timers()
        current = self.worker.current
        if current is not None:
            await self.notifier.send(
                f"⛔ {current.label} stopped — the bot is shutting down."
                " It resumes automatically after the restart."
            )
        grace = current.spec.kill_grace_s if current else 0.0
        if not await self.worker.stop(grace + SHUTDOWN_MARGIN_S):
            log.error("run did not stop in time")
        if self.approvals is not None:
            await self.approvals.stop()
        await self.notifier.stop()
        with contextlib.suppress(Exception):
            self.store.close()

    # --- access control (D6) --------------------------------------------------------------------

    def is_owner(self, update: Update) -> bool:
        user, chat = update.effective_user, update.effective_chat
        owner = self.settings.allowed_user_id
        return (
            user is not None
            and chat is not None
            and user.id == owner
            and chat.type == "private"
            and chat.id == owner
        )

    async def guard(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if self.is_owner(update):
            return
        self._log_ignored(update)
        raise ApplicationHandlerStop

    def _log_ignored(self, update: Update) -> None:
        """Ids only, never the text; at most once a minute so strangers can't flood the log."""
        self._ignored += 1
        now = time.monotonic()
        last = self._ignored_logged_at
        if last is not None and now - last < IGNORED_LOG_INTERVAL_S:
            return
        user, chat = update.effective_user, update.effective_chat
        log.warning(
            "ignored update from user=%s chat_type=%s (%d since last report)",
            user.id if user else None,
            chat.type if chat else None,
            self._ignored,
        )
        self._ignored, self._ignored_logged_at = 0, now

    # --- commands -------------------------------------------------------------------------------

    async def on_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.effective_message
        if message is None or not message.text:
            return
        if self.notifier.pending:  # an update arrived, so Telegram is reachable again
            await self.notifier.flush()
        # A reply to a ❓ message is always an answer, whatever it says.
        replied = message.reply_to_message
        asked = self.store.message_job(replied.message_id) if replied else None
        if asked:
            reply = self.answer_reply(*asked, message.text)
        else:
            command = parse_command(message.text)
            if command.name == "questions":
                await self.send_questions()
                return
            if command.name == "status":
                await self.notifier.send(self.status_text(), buttons=menus.REFRESH_ROWS)
                return
            if command.name in ("start", "menu", "pick"):
                await self.send_menu(command.name)
                return
            reply = self.handle(command, " ".join(message.text.split()))
        if reply:
            buttons = reply.buttons if isinstance(reply, Reply) else []
            await self.notifier.send(reply, buttons=[buttons] if buttons else None)

    def handle(self, command: Command, text: str) -> str | None:
        """Synchronous on purpose: nothing can slip in between a check and the write after it."""
        name = command.name
        if name == "ping":
            return "pong 🟢"
        if name == "help":
            return HELP_TEXT
        if name == "digest":
            return self.digest_command(command.body)
        if name == "projects":
            return self.projects_text()
        if name == "tasks":
            return self.tasks_text(command.project)
        if name == "run":
            return self.enqueue(command.project, command.tasks, text)
        if name == "next":
            return self.enqueue_next(command.project, text)
        if name == "queue":
            return self.queue_text()
        if name == "clear":
            return self.clear()
        if name == "stop":
            return self.stop()
        if name == "resume":
            return self.resume()
        if name == "cancel":
            return self.cancel()
        if name == "continue":
            return self.continue_chain(command.chain)
        if name == "answer":
            return self.answer(command.project, command.tasks[0], command.body)
        if name == "skip":
            return self.skip(command.project, command.tasks[0])
        if command.error == _UNKNOWN:
            return _UNKNOWN + self._answer_tip()
        return command.error

    async def on_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """A tap on a 🔐 button. The guard already dropped anyone but the owner."""
        query = update.callback_query
        if query is None:
            return
        parts = (query.data or "").split(":")
        toast = "This request is no longer open."
        if self.approvals is not None and len(parts) == 3:
            message_id = query.message.message_id if query.message else None
            toast = self.approvals.decide(parts[1], parts[2], message_id)
        with contextlib.suppress(TelegramError):
            await query.answer(toast)

    async def on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        # Not the update itself: its repr contains the message text.
        update_id = update.update_id if isinstance(update, Update) else None
        error = context.error
        if (
            update_id is None
            and isinstance(error, NetworkError)
            and not isinstance(error, BadRequest)
        ):
            # Polling while Telegram is unreachable: PTB retries on its own; no traceback spam.
            log.warning("Telegram unreachable while polling: %s", error)
            return
        log.error("error while handling update %s", update_id, exc_info=context.error)

    # --- registry (re-read on every command) ----------------------------------------------------

    def resolve_project(self, name: str) -> Project | str:
        try:
            return _lookup(load_projects(self.settings.ctc_projects_file), name)
        except ProjectsError as exc:
            return f"⛔ {exc}"

    def projects_text(self) -> str:
        try:
            projects = load_projects(self.settings.ctc_projects_file)
        except ProjectsError as exc:
            return f"⛔ {exc}"
        lines = ["Projects:"]
        for project in projects:
            aliases = f" ({', '.join(project.aliases)})" if project.aliases else ""
            try:
                count = len(load_tasks(project))
                detail = f"{count} task{'' if count == 1 else 's'}"
            except TaskTableError as exc:
                detail = f"⚠️ {exc}"
            lines.append(f"{project.name}{aliases} · {detail}")
        return "\n".join(lines)

    def tasks_text(self, name: str) -> str:
        project = self.resolve_project(name)
        if isinstance(project, str):
            return project
        try:
            tasks = load_tasks(project)
        except TaskTableError as exc:
            return f"⛔ {project.name}: {exc}"
        lines = [f"{project.name}:"]
        lines.extend(
            f"{t.number:02d} · {t.title} · "
            f"{t.model_for(project).capitalize()}·{t.effort_for(project)}"
            for t in tasks
        )
        lines.extend(menus.status_warnings(tasks))
        return "\n".join(lines)

    # --- queueing -------------------------------------------------------------------------------

    def enqueue(self, name: str, numbers: tuple[int, ...], text: str) -> str | None:
        """`run`: one chain with a job per task. Replies only when the run won't start at once
        (the ▶️ message follows immediately otherwise) or when there is something to warn about."""
        project = self.resolve_project(name)
        if isinstance(project, str):
            return project
        try:
            rows = {t.number: t for t in load_tasks(project)}
        except TaskTableError as exc:
            return f"⛔ {project.name}: {exc}"
        missing = [n for n in numbers if n not in rows]
        if missing:
            listed = ", ".join(f"{n:02d}" for n in missing)
            return f"⛔ {project.name} has no task {listed}. Send: tasks {project.name}"

        ahead = self.worker.current is not None or self.store.next_job() is not None
        held = self.worker.held
        blocked = self._blocked()
        jobs = [
            NewJob(n, rows[n].title, rows[n].model_for(project), rows[n].effort_for(project))
            for n in numbers
        ]
        chain, created = self.store.add_chain(project.name, text, jobs)
        self.worker.wake()

        lines = []
        if len(created) > 1 or ahead or held or blocked:
            if len(created) > 1:
                order = " → ".join(j.task_no for j in created)
                head = f"📥 Chain {chain.id}: {project.name} {order} ({len(created)} tasks)"
            else:
                head = f"📥 Queued {job_label(created[0])} (chain {chain.id})"
            if held:
                head += f" — queue held ({held}); send resume to start"
            elif self.worker.current is not None:
                head += f" — after {self.worker.current.label}"
            elif blocked:
                head += f" — {blocked}"
            lines.append(head)
        if allowlist_ignored(project):
            lines.append(
                f"⚠️ Claude Code hasn't trusted {project.name}'s folder yet, so its"
                " .claude/settings.json allowlist is ignored and commands will be denied."
                " Open claude there once and accept the trust prompt."
            )
        return "\n".join(lines) or None

    def enqueue_next(self, name: str, text: str) -> str | None:
        """`next`: the first task not done whose dependencies are done (D29, D47)."""
        project = self.resolve_project(name)
        if isinstance(project, str):
            return project
        try:
            tasks = load_tasks(project)
        except TaskTableError as exc:
            return f"⛔ {project.name}: {exc}"
        board = self._board(project, tasks)
        candidate = board.next()
        if candidate is None:
            return board.no_next(project.name)
        if candidate.live is not None:
            return self._already(candidate.live)
        if candidate.stale_done:
            n = candidate.number
            return (
                f"⛔ CTC already finished {task_label(project.name, n)}, but its table says"
                f" {candidate.state_text}. Update the Status column, or send:"
                f" run {project.name} {n}"
            )
        reply = self.enqueue(project.name, (candidate.number,), text)
        if candidate.state in ("in progress", "review", "blocked"):
            warning = "\n".join(board.warnings([candidate.number]))
            reply = f"{warning}\n{reply}" if reply else warning
        return reply

    def _board(self, project: Project, tasks: list[Task]) -> menus.Board:
        return menus.Board(
            tasks,
            self.store.live_jobs(project.name),
            self.store.latest_status_by_task(project.name),
        )

    def _already(self, job: Job) -> Reply:
        hint = f" Send: continue {job.chain_id}" if job.status in PAUSING else ""
        reply = Reply(
            f"⏳ {job_label(job)} is already {job.status.lower()} (chain {job.chain_id}).{hint}"
        )
        # The same callbacks as under a ❓ or ⛔ message, so `_paused_tap` checks the state.
        if job.status in PAUSING and self.store.chain(job.chain_id).status == "PAUSED":
            mark = (job.id, job.finished_at or 0)
            reply.buttons = [
                ("🔁 Continue", menus.encode("co", *mark)),
                ("⏭ Skip", menus.encode("sk", *mark)),
            ]
        return reply

    def clear(self) -> str:
        jobs, chains = self.store.clear()
        self.worker.wake()
        text = f"🧹 Cleared {_plural(jobs, 'waiting job')} ({_plural(chains, 'chain')} closed)."
        if self.worker.current is not None:
            text += f"\n{self.worker.current.label} keeps running; send cancel to stop it."
        return text

    def stop(self) -> str:
        if self.worker.held:
            return f"Already held ({self.worker.held}). Send resume to release."
        self.worker.hold("stop")
        if self.worker.current is not None:
            return (
                f"⏸️ Holding: {self.worker.current.label} finishes, then nothing new starts."
                " Send resume to go on."
            )
        return "⏸️ Holding: nothing new starts until you send resume."

    def resume(self) -> str:
        released = self.worker.release()
        lifted = self.worker.lift_limit()
        if not released and not lifted:
            return "Not held."
        waiting = len(self.store.waiting_jobs())
        lines = []
        if lifted:
            lines.append("🟢 Usage-limit pause lifted — trying again now.")
        if released or not lifted:
            lines.append(f"🟢 Released — {_plural(waiting, 'job')} waiting.")
        return "\n".join(lines)

    def cancel(self) -> str:
        current = self.worker.cancel_current()
        if current is not None:
            return f"Cancelling {current.label}…"
        timers = self.store.timer_jobs()
        if not timers:
            return "Nothing is running."
        return self._cancel_waiting(timers[0])

    def _cancel_waiting(self, waiting: Job) -> str:
        what = "retry" if waiting.status == "RETRY_WAIT" else "resume after the usage limit"
        job, chain = self.store.cancel_waiting(waiting.id)
        self.worker.wake()
        return (
            f"⛔ {job_label(job)} cancelled (it was waiting to {what})."
            + usage_suffix(job)
            + self.worker._follow_up(job, chain)
        )

    def continue_chain(self, chain_id: int) -> str | None:
        paused = self.store.paused_chains()
        if chain_id == 0:
            if len(paused) != 1:
                ids = ", ".join(str(c.id) for c, _, _ in paused) or "none"
                return f"{_CONTINUE_USAGE}. Paused chains: {ids}"
            chain_id = paused[0][0].id
        chain = self.store.chain(chain_id)
        if chain is None:
            return f"No chain {chain_id}."
        if chain.status != "PAUSED":
            return f"Chain {chain_id} is {chain.status.lower()}, not paused."
        job = self.store.continue_chain(chain_id, continue_prompt)
        self.worker.wake()
        blocked = self._blocked()
        if self.worker.current is not None or self.worker.held or blocked:
            target = job_label(job) if job else "the next task"
            if self.worker.held:
                why = f"queue held ({self.worker.held})"
            elif self.worker.current is not None:
                why = "waits for the current job"
            else:
                why = blocked
            return f"🔁 Chain {chain_id} continues with {target} — {why}."
        return None  # ▶️ follows

    # --- questions and answers (task 07) --------------------------------------------------------

    async def ask(self, job: Job) -> None:
        """Send a job's ❓ message and remember its id, so a reply to it answers the job."""
        chain = self.store.chain(job.chain_id)
        ids = await self.notifier.send_tracked(
            question_message(job),
            (job.id, job.review_round),
            buttons=menus.outcome_buttons(job, chain),
        )
        self.store.record_messages(ids, job)

    async def send_questions(self) -> None:
        jobs = self.store.review_jobs()
        if not jobs:
            await self.notifier.send("No questions are waiting.")
        for job in jobs:
            await self.ask(job)

    def _project_name(self, name: str) -> str:
        """Resolves an alias; a project since removed from the file is still found by name."""
        project = self.resolve_project(name)
        return name if isinstance(project, str) else project.name

    def answer(self, name: str, task: int, body: str) -> str | None:
        project = self._project_name(name)
        job = self.store.latest_job(project, task, ("REVIEW",))
        label = task_label(project[:40], task)
        if job is None:
            return f"{label} isn't waiting for an answer. Send: questions"
        return self._answer_job(job, body)

    def answer_reply(self, job: Job, round_: int, text: str) -> str | None:
        if job.status != "REVIEW" or job.review_round != round_:
            return (
                f"That question round of {job_label(job)} is closed, so nothing was saved."
                " Send: questions"
            )
        return self._answer_job(job, text)

    def _answer_job(self, job: Job, body: str) -> str | None:
        """Returns None when the ▶️ message follows at once."""
        label = job_label(job)
        if self.store.chain(job.chain_id).status != "PAUSED":
            return (
                f"The chain of {label} was cleared, so nothing can be resumed."
                f" Send: run {job.project} {job.task}"
            )
        total = len(questions_of(job))
        parsed = parse_answers(body, total, self.store.pending_answers(job.id))
        if isinstance(parsed, str):
            return parsed
        queued = self.store.add_answers(
            job.id, parsed, lambda pending: not unanswered(total, pending)
        )
        if not queued:
            missing = unanswered(total, self.store.pending_answers(job.id))
            listed = ", ".join(str(n) for n in missing)
            return f"📝 Saved for {label}. Still needed: {listed}"
        self.worker.wake()
        if self.worker.held:
            return (
                f"📝 Answers saved. {label} resumes after you send resume"
                f" (queue held: {self.worker.held})."
            )
        if self.worker.current is not None:
            return f"📝 Answers saved. {label} resumes after {self.worker.current.label}."
        if blocked := self._blocked():
            return f"📝 Answers saved. {label} resumes later — {blocked}."
        return None

    def _answer_tip(self) -> str:
        """For plain text sent while a question waits: it was probably meant as the answer."""
        jobs = self.store.review_jobs()
        if not jobs:
            return ""
        job = jobs[0]
        return (
            "\nTo answer a question, reply to its ❓ message or send:"
            f" answer {job.project} {job.task}: <text>"
        )

    def skip(self, name: str, task: int) -> str:
        project = self._project_name(name)
        job = self.store.latest_job(project, task, PAUSING)
        if job is None or self.store.chain(job.chain_id).status != "PAUSED":
            return f"{task_label(project[:40], task)} isn't paused, so there is nothing to skip."
        return self._skip_job(job)

    def _skip_job(self, job: Job) -> str:
        job, chain = self.store.skip_job(job.id)
        self.worker.wake()
        text = f"⏭️ Skipped {job_label(job)}."
        waiting = [j for j in self.store.chain_jobs(chain.id) if j.status == "QUEUED"]
        if chain.status == "DONE":
            text += f" Chain {chain.id} is finished."
        elif waiting:
            text += f" Chain {chain.id} goes on with {job_label(waiting[0])}."
        if waiting and self.worker.held:
            text += f"\n⏸️ Queue held: {self.worker.held}. Send resume when ready."
        elif waiting and (blocked := self._blocked()):
            text += f"\nIt starts later — {blocked}."
        return text

    # --- button menus (task 13) -----------------------------------------------------------------

    async def send_menu(self, name: str) -> None:
        """`/start`, `menu` and the keyboard's ▶️ Run: a new menu message."""
        if name == "start":  # one message can't carry the keyboard and inline buttons
            await self.notifier.send(_KEYBOARD_TEXT, keyboard=menus.KEYBOARD)
        screen = self._projects_screen() if name == "pick" else menus.home()
        await self.notifier.send_buttons(screen.text, screen.rows)

    async def _show(self, message_id: int, screen: menus.Screen) -> None:
        await self.notifier.edit(message_id, screen.text, screen.rows)

    async def _new_message(self, screen: menus.Screen) -> int | None:
        return await self.notifier.send_buttons(screen.text, screen.rows)

    async def on_menu(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """A tap on a menu button. The guard already dropped anyone but the owner."""
        query = update.callback_query
        if query is None:
            return
        toast = menus.STALE
        try:
            parts = (query.data or "").split(":")
            message = query.message
            if message is not None and len(parts) >= 2 and parts[0] == menus.VERSION:
                toast = await self._tap(parts[1], parts[2:], message.message_id)
        except (ValueError, IndexError):
            log.warning("unreadable menu button")
        except Exception:
            toast = "Something went wrong; see the log."
            raise
        finally:  # always answered, or the phone's spinner hangs
            with contextlib.suppress(TelegramError):
                await query.answer(toast or None)

    async def _tap(self, verb: str, args: list[str], message_id: int) -> str:
        """Do one tap and return the toast ("" = none). Anything that changes the queue is
        checked and written before the first await, so two taps can't both pass the check."""
        if verb == "x":  # a phase header
            return ""
        if verb in ("h", "p", "s", "sr", "q"):
            await self._show(message_id, self._plain_screen(verb))
            return ""
        if verb == "ss":
            await self.notifier.send(self.status_text(), buttons=menus.REFRESH_ROWS)
            return ""
        if verb == "qs":
            jobs = self.store.review_jobs()
            for job in jobs:
                await self.ask(job)
            return "" if jobs else "No questions are waiting."
        if verb in ("go", "no"):
            return await self._confirm_tap(verb, args[0], message_id)
        if verb == "cx":
            return await self._cancel_tap(int(args[0]), message_id)
        if verb in ("sk", "co", "cl"):
            return await self._paused_tap(verb, int(args[0]), int(args[1]), message_id)
        if verb in ("l", "c", "ch", "t", "cr", "n", "ne", "r", "re", "rn"):
            return await self._project_tap(verb, args, message_id)
        return menus.STALE

    def _plain_screen(self, verb: str) -> menus.Screen:
        home = menus.encode("h")
        if verb == "h":
            return menus.home()
        if verb == "p":
            return self._projects_screen()
        if verb == "s":
            return menus.with_back(self.status_text(), home, ("🔄 Refresh", menus.encode("s")))
        if verb == "q":
            return menus.with_back(self.queue_text(), home, ("🔄 Refresh", menus.encode("q")))
        return menus.Screen(self.status_text(), menus.REFRESH_ROWS)

    def _projects_screen(self) -> menus.Screen:
        try:
            projects = load_projects(self.settings.ctc_projects_file)
        except ProjectsError as exc:
            return menus.with_back(f"⛔ {exc}", menus.encode("h"))
        entries = []
        for project in projects:
            try:
                detail = f"{self._board(project, load_tasks(project)).open_count} open"
            except TaskTableError:
                detail = "⚠️"
            entries.append((project, detail))
        return menus.projects(entries)

    async def _project_tap(self, verb: str, args: list[str], message_id: int) -> str:
        """Every screen of one project; it is re-read on each tap."""
        project = self.resolve_project(args[0])
        if isinstance(project, str):
            if verb != "rn":
                await self._show(message_id, self._projects_screen())
            return menus.STALE
        try:
            board = self._board(project, load_tasks(project))
        except TaskTableError as exc:
            screen = menus.with_back(f"⛔ {project.name}: {exc}", menus.encode("p"))
            if verb == "rn":  # keep the ✅ report as it is
                await self._new_message(screen)
            else:
                await self._show(message_id, screen)
            return ""
        name = project.name

        if verb == "l":
            await self._show(message_id, menus.task_list(name, board, int(args[1])))
            return ""
        if verb == "ch":
            ticks = self._chosen.get((message_id, name), set())
            await self._show(message_id, menus.choose(name, board, int(args[1]), ticks))
            return ""
        if verb == "t":
            number, page = int(args[1]), int(args[2])
            ticks = set(self._chosen.get((message_id, name), set()))
            view = board.view(number)
            toast = ""
            if view is None:
                toast = menus.STALE
            elif view.live is not None:
                toast = f"{number:02d} is {view.state_text}"
            elif number in ticks:
                ticks.discard(number)
            elif len(ticks) >= MAX_CHAIN:
                toast = f"A chain can have at most {MAX_CHAIN} tasks."
            else:
                ticks.add(number)
            _remember(self._chosen, (message_id, name), ticks)
            await self._show(message_id, menus.choose(name, board, page, ticks))
            return toast
        if verb == "cr":
            ticks = self._chosen.get((message_id, name), set())
            numbers = [v.number for v in board.views if v.number in ticks and v.live is None]
            if not numbers or len(numbers) != int(args[1]):
                _remember(self._chosen, (message_id, name), set(numbers))
                await self._show(message_id, menus.choose(name, board, 0, set(numbers)))
                return menus.STALE
            back = menus.encode("ch", name, 0)
            await self._ask_confirm(message_id, project, board, numbers, back)
            return ""
        if verb in ("c", "r", "re"):
            view = board.view(int(args[1]))
            if view is None or (verb != "c" and view.live is not None):
                screen = (
                    menus.card(project, board, view) if view else menus.task_list(name, board, 0)
                )
                await self._show(message_id, screen)
                return menus.STALE
            if verb == "c":
                await self._show(message_id, menus.card(project, board, view))
                return ""
            back = menus.encode("c", name, view.number)
            numbers, notes = [view.number], []
            if verb == "re":  # the chosen task, then whatever can follow it
                index = board.index(view.number)
                numbers, notes = board.chain_from(index, MAX_CHAIN, chosen=True)
            await self._ask_confirm(message_id, project, board, numbers, back, notes)
            return ""

        # n / ne (from the task list) and rn (under a ✅ message, which is kept)
        back = menus.encode("l", name, 0)
        candidate = board.next()
        notes: list[str] = []
        problem = ""
        extra: list[tuple[str, str]] = []
        numbers: list[int] = []
        if verb == "ne":
            if not board.knows_nothing:
                numbers, notes = board.chain_from(board.start, MAX_CHAIN)
            if not numbers:
                problem = "; ".join(notes[:5]) or board.no_next(name)
        elif candidate is None:
            problem = board.no_next(name)
        elif candidate.live is not None:
            problem = self._already(candidate.live)
            extra = problem.buttons
        else:
            numbers = [candidate.number]
        if verb == "rn":
            await self.notifier.remove_buttons(message_id)
            if problem:
                await self._new_message(menus.with_back(problem, back, *extra))
                return ""
            sent = await self.notifier.send_buttons(f"{name}…", [[("⬅️ Back", back)]])
            if sent is None:
                return "Couldn't send the confirmation."
            message_id = sent
        elif problem:
            await self._show(message_id, menus.with_back(problem, back, *extra))
            return ""
        await self._ask_confirm(message_id, project, board, numbers, back, notes)
        return ""

    async def _ask_confirm(
        self,
        message_id: int,
        project: Project,
        board: menus.Board,
        numbers: list[int],
        back: str,
        notes: list[str] | None = None,
    ) -> None:
        nonce = secrets.token_urlsafe(9)
        shown = _as_shown(project, board, numbers)
        _remember(
            self._confirms,
            nonce,
            Confirm(message_id, project.name, tuple(numbers), shown, back),
        )
        screen = menus.confirm(project, board, numbers, nonce, back, notes or [])
        await self._show(message_id, screen)

    async def _confirm_tap(self, verb: str, nonce: str, message_id: int) -> str:
        if nonce in self._used:
            return self._used[nonce]  # a double tap: leave the screen as the first one left it
        confirm = self._confirms.pop(nonce, None)
        if confirm is None or confirm.message_id != message_id:
            await self._show(message_id, menus.home())
            return menus.STALE
        if confirm.project == "":
            return await self._confirm_clear(verb, nonce, confirm)
        if verb == "no":
            _remember(self._used, nonce, "Cancelled")
            await self._back_to(message_id, confirm.back)
            return "Cancelled"
        problem = self._changed(confirm)
        if problem:
            await self._show(message_id, menus.with_back(f"{menus.STALE}: {problem}", confirm.back))
            return menus.STALE
        _remember(self._used, nonce, "Already started")
        self._chosen.pop((message_id, confirm.project), None)
        listed = ",".join(str(n) for n in confirm.numbers)
        reply = self.enqueue(confirm.project, confirm.numbers, f"run {confirm.project} {listed}")
        if reply is None:  # ▶️ follows at once
            reply = f"▶️ Starting {confirm.project} {menus.nn(confirm.numbers)}…"
        back = menus.encode("l", confirm.project, 0)
        await self._show(message_id, menus.with_back(reply, back))
        return ""

    def _changed(self, confirm: Confirm) -> str:
        """Why what the confirm screen showed is no longer true, or ""."""
        project = self.resolve_project(confirm.project)
        if isinstance(project, str):
            return "the project is gone."
        try:
            board = self._board(project, load_tasks(project))
        except TaskTableError as exc:
            return str(exc)
        numbers = list(confirm.numbers)
        for number in numbers:
            view = board.view(number)
            if view is None:
                return f"task {number:02d} is no longer in the table."
            if view.live is not None:
                return f"task {number:02d} is already {view.live.status.lower()}."
        if _as_shown(project, board, numbers) != confirm.shown:
            return "the tasks changed (model, effort, status or dependencies)."
        return ""

    async def _back_to(self, message_id: int, back: str) -> None:
        _, verb, *args = back.split(":")
        await self._project_tap(verb, args, message_id)

    async def _confirm_clear(self, verb: str, nonce: str, confirm: Confirm) -> str:
        if verb == "no":
            _remember(self._used, nonce, "Kept")
            await self.notifier.edit(confirm.message_id, "Kept; nothing was cleared.")
            return "Kept"
        if self._paused_job(*confirm.job) is None:
            await self.notifier.edit(confirm.message_id, f"{menus.STALE}; nothing was cleared.")
            return menus.STALE
        _remember(self._used, nonce, "Already cleared")
        await self.notifier.edit(confirm.message_id, self.clear())
        return ""

    def _paused_job(self, job_id: int, finished_at: int) -> Job | None:
        """The job, if its chain is still paused at the outcome a button was made for."""
        job = self.store.job(job_id)
        if job is None or (job.finished_at or 0) != finished_at:
            return None
        if self.store.chain(job.chain_id).status != "PAUSED":
            return None
        if job.status not in PAUSING and job.cancel_reason != "cancelled":
            return None
        return job

    async def _paused_tap(self, verb: str, job_id: int, finished_at: int, message_id: int) -> str:
        """⏭ Skip, 🔁 Continue and 🧹 Clear under a ❓ or ⛔ message."""
        job = self._paused_job(job_id, finished_at)
        if job is None or (verb == "sk" and job.status not in PAUSING):
            await self.notifier.remove_buttons(message_id)
            return menus.STALE
        if verb == "cl":
            nonce = secrets.token_urlsafe(9)
            waiting = len(self.store.waiting_jobs())
            text = (
                f"🧹 Clear removes {_plural(waiting, 'waiting job')} and closes every open chain,"
                " not only this one. Sure?"
            )
            rows = [
                [("✅ Clear", menus.encode("go", nonce)), ("✖ Keep", menus.encode("no", nonce))]
            ]
            sent = await self.notifier.send_buttons(text, rows)
            if sent is not None:
                _remember(self._confirms, nonce, Confirm(sent, job=(job_id, finished_at)))
            return ""
        if verb == "sk":
            reply = self._skip_job(job)
        else:
            reply = self.continue_chain(job.chain_id)
        await self.notifier.remove_buttons(message_id)
        if reply:
            await self.notifier.send(reply)
        return "Skipped" if verb == "sk" else "Continuing"

    async def _cancel_tap(self, job_id: int, message_id: int) -> str:
        """⏹ Cancel under a ▶️ message: only ever cancels that job."""
        current = self.worker.current
        if current is not None and current.job.id == job_id:
            self.worker.cancel_current()
            await self.notifier.remove_buttons(message_id)
            return f"Cancelling {current.label}…"
        job = self.store.job(job_id)
        if job is not None and job.status in TIMERS:
            reply = self._cancel_waiting(job)
            await self.notifier.remove_buttons(message_id)
            await self.notifier.send(reply)
            return "Cancelled"
        await self.notifier.remove_buttons(message_id)
        return menus.STALE

    # --- status ---------------------------------------------------------------------------------

    def _blocked(self) -> str | None:
        """Why a new job won't start now, apart from `stop` and a running job (task 08)."""
        now = self.store.now()
        if pause := self.worker.limit_pause:
            at = format_clock(pause["until"], now)
            return (
                f"usage limit, the queue resumes at {at}"
                if pause.get("known")
                else f"usage limit, next check at {at}"
            )
        timers = self.store.timer_jobs()
        if timers and self.worker.current is None:
            first = timers[0]
            at = format_clock(first.not_before or now, now)
            return f"after {job_label(first)}, which retries at {at}"
        return None

    def _limit_line(self) -> str | None:
        pause = self.worker.limit_pause
        if pause is None:
            return None
        at = format_clock(pause["until"], self.store.now())
        if pause.get("known"):
            return f"⏸️ Usage limit — resuming at {at}. Send resume to try now."
        return f"⏸️ Usage limit — reset time unknown, next check at {at}. Send resume to try now."

    def _timer_lines(self) -> list[str]:
        now = self.store.now()
        lines = []
        for job in self.store.timer_jobs():
            if job.status == "RETRY_WAIT":
                at = format_clock(job.not_before or now, now)
                lines.append(f"⏳ {job_label(job)} retries at {at} — {job.reason}")
            else:
                lines.append(f"⏸️ {job_label(job)} waits for the usage limit")
        return lines

    def _usage_line(self) -> str | None:
        windows = self.store.get_kv(RATE_KEY)
        if not isinstance(windows, dict):
            return None
        now = self.store.now()
        parts = []
        for name, window in windows.items():
            utilization = window.get("utilization") if isinstance(window, dict) else None
            if not isinstance(utilization, int | float):
                continue
            label = WINDOW_NAMES.get(name, name)
            reset, seen = window.get("resetsAt"), window.get("seenAt")
            if isinstance(reset, int | float) and reset <= now:
                parts.append(f"{label} reset")  # the stored figure belongs to the old period
                continue
            part = f"{label} {round(utilization * 100)}%"
            if not isinstance(reset, int | float) and isinstance(seen, int | float):
                part += f" · as of {datetime.fromtimestamp(seen).astimezone():%-d %b}"
            parts.append(part)
        return "Usage: " + " · ".join(parts) if parts else None

    def _paused_lines(self) -> list[str]:
        lines = []
        for chain, job, left in self.store.paused_chains():
            at = f" at {job_label(job)} ({job.status.lower()})" if job else ""
            more = f", {left} waiting" if left else ""
            lines.append(f"Paused: chain {chain.id}{at}{more} — continue {chain.id}")
        return lines

    def status_text(self) -> str:
        current = self.worker.current
        if current is None:
            lines = ["Idle."]
        else:
            line = (
                f"Running {current.label} · {model_effort(current.job)}"
                f" · {format_duration(time.monotonic() - current.started)}"
            )
            if current.chain_size > 1:
                line += (
                    f" · chain {current.job.chain_id}"
                    f" ({current.job.position + 1}/{current.chain_size})"
                )
            lines = [line]
            if current.last_tool:
                lines.append(f"Last tool: {current.last_tool}")
            if self.approvals is not None:
                for label in self.approvals.waiting(current.job.id):
                    lines.append(f"🔐 Waiting for your tap: {label}")
        lines.extend(self._timer_lines())
        waiting = self.store.waiting_jobs()
        if waiting:
            lines.append(f"Queue: {_plural(len(waiting), 'job')} waiting")
        if self.worker.held:
            lines.append(f"⏸️ Held: {self.worker.held} — send resume")
        if limit := self._limit_line():
            lines.append(limit)
        lines.extend(self._paused_lines())
        if usage := self._usage_line():
            lines.append(usage)
        recent = self.store.recent_results(3)
        if recent:
            lines.append("Recent:")
            lines.extend(self.notifier.redactor(_result_line(job)) for job in recent)
        return "\n".join(lines)

    def queue_text(self) -> str:
        lines = []
        if self.worker.current is not None:
            lines.append(f"Running: {self.worker.current.label}")
        waiting = self.store.waiting_jobs()
        paused_ids = {c.id for c, _, _ in self.store.paused_chains()}
        if waiting:
            lines.append(f"Queue ({len(waiting)}):")
            now = self.store.now()
            for job in waiting:
                note = " (paused)" if job.chain_id in paused_ids else ""
                if job.status == "RETRY_WAIT":
                    note = f" (retry at {format_clock(job.not_before or now, now)})"
                elif job.status == "LIMIT_WAIT":
                    note = " (usage limit)"
                lines.append(f"chain {job.chain_id} · {job_label(job)} · {model_effort(job)}{note}")
        else:
            lines.append("Queue is empty.")
        lines.extend(self._paused_lines())
        if self.worker.held:
            lines.append(f"⏸️ Held: {self.worker.held} — send resume")
        if limit := self._limit_line():
            lines.append(limit)
        return "\n".join(lines)


def _result_line(job: Job) -> str:
    status = job.status.lower()
    if job.cancel_reason == "skipped":
        status = "skipped"
    if job.status in ("FAILED", "INTERRUPTED") and job.reason:
        status += f": {job.reason[:60]}"
    return f"{task_label(job.project, job.task)} — {status}"


# --- HTTP ---------------------------------------------------------------------------------------


def proxy_from_env(env: Mapping[str, str]) -> str | None:
    """The proxy for Telegram. httpx rejects the common `socks://` spelling, so normalise it."""
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        if url := env.get(name, "").strip():
            return f"socks5://{url[8:]}" if url.startswith("socks://") else url
    return None


class SelfHealingRequest(HTTPXRequest):
    """HTTPXRequest that replaces its httpx client when the connection pool is stuck.

    Behind an HTTP proxy, a tunnel the proxy drops mid-request is never returned to httpcore's
    pool. With the one-connection getUpdates pool, every later poll then fails with a pool timeout,
    which PTB retries silently (DEBUG level) forever: the bot stays up but goes deaf. A pool
    timeout here means the pool is broken, so a fresh client is built and the next retry works.
    """

    async def do_request(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        try:
            return await super().do_request(*args, **kwargs)
        except TimedOut as err:
            if isinstance(err.__cause__, httpx.PoolTimeout):
                log.warning("Telegram connection pool stuck; rebuilding the HTTP client")
                old, self._client = self._client, self._build_client()
                with contextlib.suppress(Exception):
                    await old.aclose()
            raise


# PTB's 5 s defaults are too short behind a proxy: a new tunnel plus TLS took ~7.5 s in the field.
# The pool timeout stays at PTB's 1 s: SelfHealingRequest relies on it to spot a stuck pool.
HTTP_TIMEOUT_S = 30.0


def _http_request(pool_size: int) -> HTTPXRequest:
    # trust_env=False: otherwise httpx parses ALL_PROXY itself and fails on `socks://`.
    return SelfHealingRequest(
        connection_pool_size=pool_size,
        proxy=proxy_from_env(os.environ),
        connect_timeout=HTTP_TIMEOUT_S,
        read_timeout=HTTP_TIMEOUT_S,
        write_timeout=HTTP_TIMEOUT_S,
        httpx_kwargs={"trust_env": False},
    )


def build_application(
    settings: Settings,
    redactor: Redactor,
    *,
    request: BaseRequest | None = None,
    run: RunFunction = run_task,
    store: Store | None = None,
) -> tuple[Application, CtcBot]:
    """`request` replaces the HTTP layer in tests. The store defaults to $CTC_DATA_DIR/ctc.db."""
    builder = Application.builder().token(settings.telegram_bot_token.get_secret_value())
    builder = builder.request(request or _http_request(8))
    builder = builder.get_updates_request(request or _http_request(1))
    holder: dict[str, CtcBot] = {}

    async def post_init(app: Application) -> None:
        await holder["bot"].start(app)

    async def post_stop(app: Application) -> None:
        await holder["bot"].shutdown(app)

    app = builder.post_init(post_init).post_stop(post_stop).build()
    store = store or Store(settings.ctc_data_dir / DB_FILE)
    notifier = Notifier(app.bot, settings.allowed_user_id, redactor, outbox=store)
    bot = CtcBot(settings, notifier, store, run=run)
    holder["bot"] = bot
    bot.register(app)
    return app, bot
