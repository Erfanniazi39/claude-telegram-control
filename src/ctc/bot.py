"""Telegram application: owner-only filter, command parsing, and the queue commands (§9).

Commands only write to the SQLite store and wake the worker; the worker runs the jobs.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass

import httpx
from telegram import Update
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

from ctc.answers import parse_answers, question_message, questions_of, unanswered
from ctc.approvals import CALLBACK_PREFIX, SOCKET_FILE, Approvals
from ctc.config import Settings, env_file_path
from ctc.db import DB_FILE, PAUSING, Job, NewJob, Store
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
)

log = logging.getLogger("ctc.bot")

IGNORED_LOG_INTERVAL_S = 60.0
SHUTDOWN_MARGIN_S = 10.0
MAX_CHAIN = 30
DIGEST_CHECK_S = 30.0

HELP_TEXT = """Commands (plain text or /slash):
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

# --- command parsing ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Command:
    # ping | help | status | run | next | queue | clear | stop | resume | cancel | continue
    # | projects | tasks | questions | answer | skip | digest | error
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
    words = text.split()
    unknown = Command("error", error=_UNKNOWN)
    if not words:
        return unknown
    verb = words[0].lower()
    if verb.startswith("/"):
        verb = verb[1:].split("@", 1)[0]
    args = words[1:]
    if verb == "start":  # Telegram sends /start (sometimes with a payload) on first contact
        return Command("help")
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

    def register(self, app: Application) -> None:
        # Group -1 runs before every other handler and sees every update type.
        app.add_handler(TypeHandler(Update, self.guard), group=-1)
        # New messages only: editing an old `run` message must not run it again.
        app.add_handler(MessageHandler(filters.TEXT & filters.UpdateType.MESSAGE, self.on_message))
        app.add_handler(CallbackQueryHandler(self.on_callback, pattern=rf"^{CALLBACK_PREFIX}:"))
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
            await self.notifier.send(text)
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
        if self.heartbeat is None and (interval := watchdog_interval()):
            self.heartbeat = Heartbeat(interval)
            self.heartbeat.start()
        if self.heartbeat is not None:
            self._beat_task = asyncio.create_task(self._beat_loop(), name="ctc-heartbeat")

    async def _beat_loop(self) -> None:
        """Runs on the event loop: no beats if the loop hangs or the worker has died."""
        while self.worker.task is not None and not self.worker.task.done():
            self.heartbeat.beat()
            await asyncio.sleep(self.heartbeat.interval)
        log.error("worker loop ended; the watchdog will restart the bot")

    async def stop_timers(self) -> None:
        tasks = [t for t in (self._digest_task, self._beat_task) if t is not None]
        self._digest_task = self._beat_task = None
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
            reply = self.handle(command, " ".join(message.text.split()))
        if reply:
            await self.notifier.send(reply)

    def handle(self, command: Command, text: str) -> str | None:
        """Synchronous on purpose: nothing can slip in between a check and the write after it."""
        name = command.name
        if name == "ping":
            return "pong 🟢"
        if name == "help":
            return HELP_TEXT
        if name == "status":
            return self.status_text()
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
        """`next`: the first task after the last one CTC saw finish DONE (D29)."""
        project = self.resolve_project(name)
        if isinstance(project, str):
            return project
        try:
            tasks = load_tasks(project)
        except TaskTableError as exc:
            return f"⛔ {project.name}: {exc}"
        latest = self.store.latest_status_by_task(project.name)
        if not latest:
            return (
                f"⛔ CTC hasn't run any task of {project.name} yet, so it can't tell which one is"
                f" next. Start with: run {project.name} <N>"
            )
        done = {n for n, status in latest.items() if status == "DONE"}
        last_done = max((i for i, t in enumerate(tasks) if t.number in done), default=-1)
        candidate = next((t for t in tasks[last_done + 1 :] if t.number not in done), None)
        if candidate is None:
            return f"✅ {project.name}: every task after the last finished one is done."
        open_job = self.store.open_job_for_task(project.name, candidate.number)
        if open_job is not None:
            hint = f" Send: continue {open_job.chain_id}" if open_job.status in PAUSING else ""
            return (
                f"⏳ {job_label(open_job)} is already {open_job.status.lower()}"
                f" (chain {open_job.chain_id}).{hint}"
            )
        return self.enqueue(project.name, (candidate.number,), text)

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
        what = "retry" if timers[0].status == "RETRY_WAIT" else "resume after the usage limit"
        job, chain = self.store.cancel_waiting(timers[0].id)
        self.worker.wake()
        return (
            f"⛔ {job_label(job)} cancelled (it was waiting to {what})."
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
        ids = await self.notifier.send_tracked(question_message(job), (job.id, job.review_round))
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
        parts = []
        for name, window in windows.items():
            utilization = window.get("utilization") if isinstance(window, dict) else None
            if isinstance(utilization, int | float):
                parts.append(f"{WINDOW_NAMES.get(name, name)} {round(utilization * 100)}%")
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
