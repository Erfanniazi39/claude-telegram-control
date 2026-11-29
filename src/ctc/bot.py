"""Telegram application: owner-only filter, command parsing, and one run at a time.

TODO(06): the in-memory run slot and result history move to the SQLite queue and worker.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass

import httpx
from telegram import Update
from telegram.error import TimedOut
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)
from telegram.request import BaseRequest, HTTPXRequest

from ctc.config import Settings
from ctc.notifier import (
    Notifier,
    Redactor,
    format_duration,
    outcome_label,
    outcome_message,
    start_message,
    task_label,
)
from ctc.registry import (
    Project,
    ProjectsError,
    TaskTableError,
    find_project,
    load_projects,
    load_tasks,
)
from ctc.runner import RunOutcome, RunSpec, describe_tool, run_task

log = logging.getLogger("ctc.bot")

IGNORED_LOG_INTERVAL_S = 60.0
SHUTDOWN_MARGIN_S = 10.0

HELP_TEXT = """Commands (plain text or /slash):
ping — alive check
help — this list
status — current run and last results
run <project> <N> — run task N of a project
projects — registered projects and their task counts
tasks <project> — a project's task table"""

# --- command parsing ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Command:
    name: str  # ping | help | status | run | projects | tasks | error
    project: str = ""
    task: int = 0
    error: str = ""


_RUN_USAGE = "Usage: run <project> <N>, for example: run example 3"
_TASKS_USAGE = "Usage: tasks <project>, for example: tasks example"


def parse_command(text: str) -> Command:
    words = text.split()
    unknown = Command("error", error="Unknown command. Send help.")
    if not words:
        return unknown
    verb = words[0].lower()
    if verb.startswith("/"):
        verb = verb[1:].split("@", 1)[0]
    args = words[1:]
    if verb == "start":  # Telegram sends /start (sometimes with a payload) on first contact
        return Command("help")
    if verb in ("ping", "help", "status", "projects") and not args:
        return Command(verb)
    if verb == "tasks":
        if len(args) != 1:
            return Command("error", error=_TASKS_USAGE)
        return Command("tasks", project=args[0])
    if verb != "run":
        return unknown
    if len(args) >= 2 and re.fullmatch(r"\d+(?:\s*[-,]\s*\d*)+", " ".join(args[1:])):
        return Command("error", error="Chains aren't supported yet. Run one task at a time.")
    if len(args) != 2 or not re.fullmatch(r"[0-9]{1,3}", args[1]) or int(args[1]) == 0:
        return Command("error", error=_RUN_USAGE)
    return Command("run", project=args[0], task=int(args[1]))


# --- the bot ------------------------------------------------------------------------------------


@dataclass
class ActiveRun:
    project: Project
    task: int
    model: str
    effort: str
    session_id: str
    started: float
    last_tool: str | None = None

    @property
    def label(self) -> str:
        return task_label(self.project.name, self.task)


RunFunction = Callable[..., Awaitable[RunOutcome]]


def _lookup(projects: list[Project], name: str) -> Project | str:
    """The project, or the reply saying it's unknown."""
    if project := find_project(projects, name):
        return project
    known = ", ".join(p.name for p in projects)
    return f"Unknown project: {name[:40]}. Known: {known}"


class CtcBot:
    def __init__(self, settings: Settings, notifier: Notifier, run: RunFunction = run_task):
        self.settings = settings
        self.notifier = notifier
        self._run_task = run
        self.current: ActiveRun | None = None
        self.run_handle: asyncio.Task | None = None
        self._run_spec: RunSpec | None = None
        self.recent: deque[str] = deque(maxlen=3)
        self._ignored = 0
        self._ignored_logged_at: float | None = None

    def register(self, app: Application) -> None:
        # Group -1 runs before every other handler and sees every update type.
        app.add_handler(TypeHandler(Update, self.guard), group=-1)
        # New messages only: editing an old `run` message must not run it again.
        app.add_handler(MessageHandler(filters.TEXT & filters.UpdateType.MESSAGE, self.on_message))
        app.add_error_handler(self.on_error)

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
        command = parse_command(message.text)
        if command.name == "ping":
            await self.notifier.send("pong 🟢")
        elif command.name == "help":
            await self.notifier.send(HELP_TEXT)
        elif command.name == "status":
            await self.notifier.send(self.status_text())
        elif command.name == "projects":
            await self.notifier.send(self.projects_text())
        elif command.name == "tasks":
            await self.notifier.send(self.tasks_text(command.project))
        elif command.name == "run":
            refusal = self.start_run(command.project, command.task)
            if refusal:
                await self.notifier.send(refusal)
        else:
            await self.notifier.send(command.error)

    async def on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        # Not the update itself: its repr contains the message text.
        update_id = update.update_id if isinstance(update, Update) else None
        log.error("error while handling update %s", update_id, exc_info=context.error)

    def status_text(self) -> str:
        run = self.current
        if run is None:
            lines = ["Idle."]
        else:
            lines = [
                f"Running {run.label} · {run.model.capitalize()} · {run.effort}"
                f" · {format_duration(time.monotonic() - run.started)}"
            ]
            if run.last_tool:
                lines.append(f"Last tool: {run.last_tool}")
        if self.recent:
            lines.append("Recent:")
            lines.extend(self.recent)
        return "\n".join(lines)

    # --- registry (re-read on every command) ----------------------------------------------------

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
        try:
            project = _lookup(load_projects(self.settings.ctc_projects_file), name)
        except ProjectsError as exc:
            return f"⛔ {exc}"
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

    # --- running --------------------------------------------------------------------------------

    def start_run(self, name: str, task: int) -> str | None:
        """Start a run in the background; return a refusal message if it can't start.

        Synchronous on purpose: nothing can slip in between the busy check and taking the slot.
        """
        if self.current is not None:
            return f"⏳ busy: {self.current.label} is still running. Try again when it finishes."
        try:
            projects = load_projects(self.settings.ctc_projects_file)
        except ProjectsError as exc:
            return f"⛔ {exc}"
        project = _lookup(projects, name)
        if isinstance(project, str):
            return project
        try:
            tasks = load_tasks(project)
        except TaskTableError as exc:
            return f"⛔ {project.name}: {exc}"
        row = next((t for t in tasks if t.number == task), None)
        if row is None:
            return f"⛔ {project.name} has no task {task:02d}. Send: tasks {project.name}"

        model, effort = row.model_for(project), row.effort_for(project)
        session_id = str(uuid.uuid4())
        spec = RunSpec(
            project_dir=project.path,
            prompt=f"run task {task:02d}",
            model=model,
            effort=effort,
            session_id=session_id,
            timeout_s=project.timeout_s,
            max_turns=project.max_turns,
            permission_mode=project.permission_mode,
            allowed_tools=project.allowed_tools,
            claude_bin=self.settings.claude_bin,
        )
        run = ActiveRun(project, task, model, effort, session_id, time.monotonic())
        self.current, self._run_spec = run, spec
        self.run_handle = asyncio.create_task(self._execute(run, spec))
        self.run_handle.add_done_callback(self._run_finished)
        return None

    async def _execute(self, run: ActiveRun, spec: RunSpec) -> None:
        name, task = run.project.name, run.task

        def on_event(event: dict) -> None:
            if event.get("type") != "assistant":
                return
            for block in (event.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    run.last_tool = self.notifier.redactor(describe_tool(block))

        try:
            await self.notifier.send(start_message(name, task, spec.model, spec.effort))
            try:
                outcome = await self._run_task(spec, on_event=on_event)
                text = outcome_message(name, task, outcome, spec.project_dir)
                label = outcome_label(outcome)
            except Exception as exc:
                log.exception("run crashed")
                text = f"⛔ {run.label} failed — internal error: {type(exc).__name__}"
                label = "internal error"
            self.recent.appendleft(self.notifier.redactor(f"{run.label} — {label}"))
            # Free the slot before replying, so a quick next `run` isn't refused as busy.
            self._release(run)
            await self.notifier.send(text)
        finally:
            self._release(run)

    def _release(self, run: ActiveRun) -> None:
        if self.current is run:
            self.current = None

    def _run_finished(self, handle: asyncio.Task) -> None:
        # Second line of defence: covers a task cancelled before its first step.
        if handle is not self.run_handle:
            return
        self.current = None
        if not handle.cancelled() and handle.exception() is not None:
            log.error("run task failed", exc_info=handle.exception())

    async def shutdown(self, app: Application | None = None) -> None:
        """post_stop: kill a running claude and wait until it is really gone.

        claude has its own process group, so returning early would leave it running.
        """
        handle, run, spec = self.run_handle, self.current, self._run_spec
        if handle is None or handle.done() or spec is None:
            return
        handle.cancel()
        if run is not None:
            await self.notifier.send(f"⛔ {run.label} stopped — the bot is shutting down.")
        _, pending = await asyncio.wait({handle}, timeout=spec.kill_grace_s + SHUTDOWN_MARGIN_S)
        if pending:
            log.error("run did not stop in time")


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
) -> tuple[Application, CtcBot]:
    """`request` replaces the HTTP layer in tests."""
    builder = Application.builder().token(settings.telegram_bot_token.get_secret_value())
    builder = builder.request(request or _http_request(8))
    builder = builder.get_updates_request(request or _http_request(1))
    holder: dict[str, CtcBot] = {}

    async def post_stop(app: Application) -> None:
        await holder["bot"].shutdown(app)

    app = builder.post_stop(post_stop).build()
    bot = CtcBot(settings, Notifier(app.bot, settings.allowed_user_id, redactor), run=run)
    holder["bot"] = bot
    bot.register(app)
    return app, bot
