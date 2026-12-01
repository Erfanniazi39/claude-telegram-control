"""The single worker: picks the next job, runs it, stores the outcome, notifies (§3, §7).

One job at a time, globally (D5/D17). Every state change is committed before the worker acts:
`start_job` before the process is spawned, `finish_job` / `wait_job` before a message is sent.

Task 08: a transient error or a first timeout puts the job in RETRY_WAIT (backoff from
`RetryPolicy`); a usage limit puts it in LIMIT_WAIT and pauses the whole queue until the reset
(kv `limit_pause`); a job found RUNNING at startup is resumed automatically. All waiting uses the
store's clock, so tests drive time instead of sleeping.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from pathlib import Path

from ctc.answers import fresh_prompt, resume_prompt
from ctc.approvals import Approvals
from ctc.db import PAUSING, WAITING, Chain, Finish, Job, Store
from ctc.menus import outcome_buttons, start_buttons
from ctc.notifier import (
    Notifier,
    format_clock,
    outcome_message,
    start_message,
    task_label,
    usage_line,
)
from ctc.registry import Project
from ctc.retry import ERROR_CLASS, Plan, RetryPolicy, finish_from, plan_outcome
from ctc.runner import (
    TOKEN_FIELDS,
    RunOutcome,
    RunSpec,
    TaskResult,
    describe_tool,
    run_task,
)

log = logging.getLogger("ctc.worker")

__all__ = ["Worker", "continue_prompt", "finish_from", "interrupted_prompt"]

HOLD_KEY = "worker_hold"
LIMIT_KEY = "limit_pause"  # {"until": unix s, "known": bool}: nothing starts before `until`
RATE_KEY = "rate_limit"  # latest rate_limit_info per window
WARNED_KEY = "usage_warned"  # window → resetsAt already warned about
WARN_UTILIZATION = 0.75
IDLE_POLL_S = 60.0  # safety net; the bot wakes the worker on every change
LEFTOVER_GRACE_S = 5.0
GIT_TIMEOUT_S = 20.0

RunFunction = Callable[..., Awaitable[RunOutcome]]
ProjectResolver = Callable[[str], "Project | str"]  # name → project, or an error text
DirtyCheck = Callable[[Path], Awaitable[bool]]

WINDOW_NAMES = {
    "five_hour": "5-hour",
    "seven_day": "7-day",
    "seven_day_opus": "7-day Opus",
    "seven_day_sonnet": "7-day Sonnet",
}

# --- resume prompts (§3) ------------------------------------------------------------------------


def interrupted_prompt(job: Job, reason: str | None = None) -> str:
    return (
        f"CTC: the previous run of task {job.task_no} was interrupted"
        f" ({reason or job.reason or 'unknown'})."
        " Continue the task from where you stopped. First check git status, recent commits and the"
        " tracker task, so you don't redo or duplicate finished steps."
    )


def dirty_prompt(job: Job) -> str:
    """Restart recovery when the project's working tree has uncommitted changes."""
    return (
        f"CTC: you were interrupted while working on task {job.task_no} (the bot restarted), and"
        " the working tree has uncommitted changes. Check git status and git diff first: finish"
        " the task if the changes are yours and sound, or clean up what is half-done, then"
        " continue per CLAUDE.md. Don't redo finished steps or create duplicate commits or"
        " reports."
    )


def continue_prompt(job: Job) -> str:
    """Prompt for `continue <chain>` (used only when the session exists; else a fresh launch)."""
    if job.status == "INTERRUPTED":
        return interrupted_prompt(job)
    if job.status == "REVIEW":
        return (
            f"CTC: the owner says continue task {job.task_no} without answering your questions."
            " Make reasonable choices yourself and record them in the report."
        )
    return (
        f"CTC: the owner says continue task {job.task_no}."
        " Re-check what blocked you before retrying."
    )


def stopped_outcome(outcome: RunOutcome, label: str) -> RunOutcome:
    """The owner tapped Deny + stop: the run was interrupted; the job ends BLOCKED, so its chain
    pauses (continue / skip as usual)."""
    summary = f"stopped by you on Telegram after denying {label}"
    result = TaskResult(status="BLOCKED", summary=summary, questions=[], commit=None, tests=None)
    return replace(outcome, kind="result", result=result, reason=summary, hold=False)


async def git_is_dirty(folder: Path) -> bool:
    """True if `git status --porcelain` lists anything. Errors count as clean."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "git",
            "-C",
            str(folder),
            "status",
            "--porcelain",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return False
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), GIT_TIMEOUT_S)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        return False
    return proc.returncode == 0 and bool(out.strip())


def window_utilization(info: dict) -> dict[str, float]:
    """The 5-hour and 7-day utilization a `rate_limit_info` reports (0..1), if it does."""
    windows = info.get("unifiedWindows")
    windows = windows if isinstance(windows, dict) else {}
    found = {}
    for name in ("five_hour", "seven_day"):
        window = windows.get(name)
        if not isinstance(window, dict):
            window = info if info.get("rateLimitType") == name else {}
        value = window.get("utilization")
        if isinstance(value, int | float):
            found[name] = float(value)
    return found


# --- leftover processes after a crash (§7.3) ----------------------------------------------------


def _is_claude_group(pgid: int) -> bool:
    try:
        cmdline = Path(f"/proc/{pgid}/cmdline").read_bytes()
    except OSError:
        return False
    return b"claude" in cmdline


async def kill_leftover(pgid: int, grace_s: float = LEFTOVER_GRACE_S) -> bool:
    """SIGTERM a process group left over from before a restart if it still runs claude."""
    if pgid <= 1 or not _is_claude_group(pgid):
        return False
    log.warning("killing leftover claude process group %d", pgid)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGTERM)
    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except (ProcessLookupError, PermissionError):
            return True
        await asyncio.sleep(0.1)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGKILL)
    return True


# --- the worker ---------------------------------------------------------------------------------


@dataclass
class Current:
    job: Job
    spec: RunSpec
    started: float  # monotonic
    cancel: asyncio.Event
    chain_size: int
    last_tool: str | None = None
    from_status: str = "QUEUED"  # the state the job was launched from

    @property
    def label(self) -> str:
        return task_label(self.job.project, self.job.task)


@dataclass
class Recovered:
    """A job found RUNNING at startup and what was done with it."""

    job: Job  # after recovery: RETRY_WAIT (resumes now) or FAILED (too many restarts)
    dirty: bool  # the project's working tree had uncommitted changes


def job_label(job: Job) -> str:
    return task_label(job.project, job.task)


def usage_suffix(job: Job) -> str:
    """The 📊 line to append to a message about `job` ("" when there is nothing to show)."""
    line = usage_line(job)
    return f"\n{line}" if line else ""


def model_effort(job: Job) -> str:
    return f"{job.model.capitalize()} · {job.effort}"


class Worker:
    def __init__(
        self,
        store: Store,
        notifier: Notifier,
        resolve_project: ProjectResolver,
        *,
        run: RunFunction = run_task,
        claude_bin: str | None = None,
        idle_poll_s: float = IDLE_POLL_S,
        policy: RetryPolicy | None = None,
        git_dirty: DirtyCheck = git_is_dirty,
        approvals: Approvals | None = None,
        deny_rules: list[str] | None = None,
    ):
        self.store = store
        self.notifier = notifier
        self._resolve = resolve_project
        self._run_task = run
        self._claude_bin = claude_bin
        self._idle_poll_s = idle_poll_s
        self.policy = policy or RetryPolicy()
        self._git_dirty = git_dirty
        self.approvals = approvals
        self._deny_rules = deny_rules  # None → the runner's defaults
        self._wake = asyncio.Event()
        self._background: set[asyncio.Task] = set()
        self.current: Current | None = None
        self.task: asyncio.Task | None = None

    # --- control --------------------------------------------------------------------------------

    @property
    def held(self) -> str | None:
        """Why the queue is held (`stop`, an auth problem), or None."""
        value = self.store.get_kv(HOLD_KEY)
        return value.get("reason", "held") if isinstance(value, dict) else None

    def hold(self, reason: str) -> None:
        self.store.set_kv(HOLD_KEY, {"reason": reason, "since": self.store.now()})

    def release(self) -> bool:
        was_held = self.held is not None
        self.store.delete_kv(HOLD_KEY)
        self.wake()
        return was_held

    @property
    def limit_pause(self) -> dict | None:
        """The usage-limit pause while it lasts: {"until": unix s, "known": bool}."""
        value = self.store.get_kv(LIMIT_KEY)
        if isinstance(value, dict) and value.get("until", 0) > self.store.now():
            return value
        return None

    def lift_limit(self) -> bool:
        """`resume` during a usage-limit pause: try again now. True if a pause was lifted."""
        lifted = self.limit_pause is not None
        self.store.delete_kv(LIMIT_KEY)
        if lifted:
            self.store.limit_waits_due_now()
        self.wake()
        return lifted

    def wake(self) -> None:
        self._wake.set()

    def cancel_current(self) -> Current | None:
        current = self.current
        if current is not None:
            current.cancel.set()
        return current

    def next_runnable(self) -> Job | None:
        """The job the worker would launch now, or None (held, limit pause, nothing due)."""
        if self.held or self.limit_pause:
            return None
        return self.store.next_job()

    def start(self) -> asyncio.Task:
        self.task = asyncio.create_task(self._loop(), name="ctc-worker")
        return self.task

    async def stop(self, timeout: float) -> bool:
        """Shutdown: cancel the loop, which kills a running claude. The job stays RUNNING in
        the database and is resumed after the restart. True if it stopped."""
        for task in list(self._background):
            task.cancel()
        task = self.task
        if task is None or task.done():
            return True
        task.cancel()
        _, pending = await asyncio.wait({task}, timeout=timeout)
        return not pending

    async def recover(self) -> list[Recovered]:
        """Startup (§7.3): leftover claude groups are killed; every job found RUNNING goes to
        RETRY_WAIT, due now, to be resumed (or FAILED after too many restarts in a row). If the
        project's working tree is dirty, the resume prompt says to finish or clean up."""
        jobs = self.store.running_jobs()
        for job in jobs:
            if job.pid:
                await kill_leftover(job.pid)
        recovered = []
        for job in jobs:
            project = self._resolve(job.project)
            dirty = not isinstance(project, str) and await self._git_dirty(project.path)
            prompt = dirty_prompt(job) if dirty else interrupted_prompt(job, "bot restarted")
            after = self.store.recover_job(job.id, prompt, self.policy.max_restarts)
            log.warning(
                "recovered job %d (%s): %s%s",
                job.id,
                job_label(job),
                after.status,
                ", working tree dirty" if dirty else "",
            )
            recovered.append(Recovered(after, dirty))
        return recovered

    # --- the loop -------------------------------------------------------------------------------

    def _wait_s(self) -> float:
        """How long to sleep when nothing can start: until the next timer, at most the poll."""
        now = self.store.now()
        wait = self._idle_poll_s
        if pause := self.limit_pause:
            wait = min(wait, pause["until"] - now)
        elif not self.held and (timers := self.store.timer_jobs()):
            wait = min(wait, (timers[0].not_before or now) - now)
        return max(wait, 0.0)

    async def _loop(self) -> None:
        while True:
            self._wake.clear()
            job = self.next_runnable()
            if job is not None and job.status == "QUEUED" and await self._limit_precheck():
                job = None
            if job is None:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), self._wait_s())
                continue
            try:
                await self.run_job(job)
            except asyncio.CancelledError:
                raise
            except Exception:  # never let one job kill the loop
                log.exception("worker step failed")
                await asyncio.sleep(1)

    def _spec(self, job: Job, project: Project) -> RunSpec:
        resume = bool(job.session_started)
        prompt = (job.next_prompt or job.prompt) if resume else job.prompt
        original = job.prompt  # for a fresh start when the session can't be resumed
        # Undelivered answers win over any other resume prompt, until a run returns a result.
        if answers := self.store.pending_answers(job.id):
            original = fresh_prompt(job, answers)
            prompt = resume_prompt(job, answers) if resume else original
        extra = {} if self._deny_rules is None else {"disallowed_tools": list(self._deny_rules)}
        return RunSpec(
            project_dir=project.path,
            prompt=prompt,
            original_prompt=original,
            model=job.model,
            effort=job.effort,
            session_id=job.session_id,
            resume=resume,
            timeout_s=project.timeout_s,
            max_turns=project.max_turns,
            permission_mode=project.permission_mode,
            allowed_tools=list(project.allowed_tools),
            claude_bin=self._claude_bin,
            **extra,
        )

    async def run_job(self, job: Job) -> None:
        project = self._resolve(job.project)
        from_status = job.status
        self.store.start_job(job.id)  # written before acting
        if isinstance(project, str):
            finished, chain = self.store.finish_job(
                job.id, Finish(status="FAILED", reason=project[:200])
            )
            await self.notifier.send(
                f"⛔ {job_label(job)} could not run — {project}"
                + usage_suffix(finished)
                + self._follow_up(finished, chain),
                buttons=outcome_buttons(finished, chain),
            )
            return

        spec = self._spec(job, project)
        chain_jobs = self.store.chain_jobs(job.chain_id)
        current = Current(
            job, spec, time.monotonic(), asyncio.Event(), len(chain_jobs), from_status=from_status
        )
        self.current = current
        try:
            await self._run(current, project)
        finally:
            self.current = None

    async def _run(self, current: Current, project: Project) -> None:
        job, spec = current.job, current.spec
        # Retries, limit waits and restart recovery launch silently: ⏳ / ⏸️ / 🟢 said so already.
        if current.from_status == "QUEUED":
            start = start_message(job.project, job.task, job.model, job.effort)
            if current.chain_size > 1:
                start += f" · chain {job.chain_id} ({job.position + 1}/{current.chain_size})"
            await self.notifier.send(start, buttons=start_buttons(job))

        def on_event(event: dict) -> None:
            kind = event.get("type")
            if kind == "system" and event.get("subtype") == "init" and not job.session_started:
                job.session_started = 1
                self.store.mark_session_started(job.id)
            elif kind == "assistant":
                for block in (event.get("message") or {}).get("content") or []:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        current.last_tool = self.notifier.redactor(describe_tool(block))
            elif kind == "rate_limit_event" and isinstance(event.get("rate_limit_info"), dict):
                info = event["rate_limit_info"]
                self.store.note_utilization(job.id, **window_utilization(info))
                self._note_rate_limit(info)

        ticket = None
        if self.approvals is not None:
            ticket = self.approvals.open(job.id, job.project, job.task, spec.project_dir)
            if ticket is not None:
                spec.permission_tool = self.approvals.tool_for(ticket)
        try:
            try:
                outcome = await self._run_task(
                    spec,
                    cancel=current.cancel,
                    on_event=on_event,
                    on_spawn=lambda pid: self.store.set_pid(job.id, pid),
                )
            finally:
                stopped = self.approvals.close(ticket) if ticket is not None else None
            if stopped and outcome.kind != "cancelled":
                outcome = stopped_outcome(outcome, stopped)
        except asyncio.CancelledError:
            raise  # shutdown: the job stays RUNNING and is recovered at startup
        except Exception as exc:
            log.exception("run crashed")
            finish = Finish(status="FAILED", reason=f"internal error: {type(exc).__name__}")
            finished, chain = self.store.finish_job(job.id, finish)
            await self.notifier.send(
                f"⛔ {job_label(job)} failed — {finish.reason}"
                + usage_suffix(finished)
                + self._follow_up(finished, chain),
                buttons=outcome_buttons(finished, chain),
            )
            return

        plan = plan_outcome(outcome, job, self.policy, self.store.now())
        if plan.action == "retry":
            await self._retry(current, outcome, plan)
        elif plan.action == "limit":
            await self._limit(current, outcome, plan)
        else:
            await self._finish(current, outcome, plan)

    def _counters(self, outcome: RunOutcome) -> Finish:
        return Finish(
            status="RUNNING",
            num_turns=outcome.num_turns,
            duration_ms=outcome.wall_ms,
            cost_usd=outcome.cost_usd,
            session_started=outcome.session_started,
            **{name: getattr(outcome, name) for name in TOKEN_FIELDS},
        )

    async def _retry(self, current: Current, outcome: RunOutcome, plan: Plan) -> None:
        job = current.job
        error_class = ERROR_CLASS.get(outcome.kind, outcome.kind)
        updated = self.store.wait_job(
            job.id,
            "RETRY_WAIT",
            plan.not_before,
            reason=f"{error_class}: {plan.reason}",
            next_prompt=interrupted_prompt(job, f"{error_class}: {plan.reason}"),
            finish=self._counters(outcome),
            attempt=True,
            timeout=plan.timeout,
        )
        log.warning(
            "job %d %s, retry %d/%d at %s",
            job.id,
            error_class,
            updated.attempts,
            self.policy.max_retries,
            plan.not_before,
        )
        if updated.attempts == 1:  # one ⏳ per series of retries, not one per attempt
            await self.notifier.send(
                f"⏳ {job_label(job)} — {error_class}: {plan.reason}."
                f" Retrying at {format_clock(plan.not_before, self.store.now())}"
                f" (1/{self.policy.max_retries}). Next message when it ends or gives up."
            )

    async def _limit(self, current: Current, outcome: RunOutcome, plan: Plan) -> None:
        job = current.job
        # The exact usage-limit text is unverified (§7.1): keep the raw line for the docs.
        log.warning("usage limit; raw result line: %s", json.dumps(outcome.raw_result)[:4000])
        self.store.log_event("limit_raw", job_id=job.id, result=outcome.raw_result)
        previous = self.store.get_kv(LIMIT_KEY)
        self.store.wait_job(
            job.id,
            "LIMIT_WAIT",
            plan.not_before,
            reason="usage limit",
            next_prompt=interrupted_prompt(job, "usage limit"),
            finish=self._counters(outcome),
        )
        # A probe that finds the limit still on, with the reset time still unknown, stays quiet.
        quiet = (
            current.from_status == "LIMIT_WAIT"
            and isinstance(previous, dict)
            and not previous.get("known")
            and not plan.reset_known
        )
        await self._pause_for_limit(plan.not_before, plan.reset_known, job, notify=not quiet)

    async def _pause_for_limit(
        self, until: int, known: bool, job: Job | None, *, notify: bool = True
    ) -> None:
        self.store.set_kv(LIMIT_KEY, {"until": until, "known": known, "since": self.store.now()})
        if not notify:
            return
        at = format_clock(until, self.store.now())
        if known:
            text = f"⏸️ Usage limit — resuming at {at}"
        else:
            every = round(self.policy.limit_probe_s / 60)
            text = f"⏸️ Usage limit — reset time unknown, checking at {at} and every {every} min"
        if job is not None:
            text += f"\n{job_label(job)} waits; nothing else starts until then."
        else:
            text += "\nThe last usage report says the limit is reached, so nothing was started."
        text += " Send resume to try earlier."
        await self.notifier.send(text)

    async def _limit_precheck(self) -> bool:
        """Before a new job (§7.1): a stored window that is `rejected` and resets in the future
        means the next launch would hit the limit at once, so pause instead. True if paused."""
        windows = self.store.get_kv(RATE_KEY)
        if not isinstance(windows, dict):
            return False
        now = self.store.now()
        resets = [
            int(w["resetsAt"])
            for w in windows.values()
            if isinstance(w, dict)
            and w.get("status") == "rejected"
            and isinstance(w.get("resetsAt"), int | float)
            and w["resetsAt"] > now
        ]
        if not resets:
            return False
        await self._pause_for_limit(max(resets) + self.policy.limit_margin_s, True, None)
        return True

    async def _finish(self, current: Current, outcome: RunOutcome, plan: Plan) -> None:
        job, spec = current.job, current.spec
        finish, hold = plan.finish, plan.hold
        assert finish is not None
        if outcome.kind in ERROR_CLASS:  # retries used up: say so in the ⛔ message
            outcome.reason = finish.reason or outcome.reason
        had_answers = bool(self.store.pending_answers(job.id))
        finished, chain = self.store.finish_job(job.id, finish)
        if hold:
            self.hold(hold)
        follow_up = self._follow_up(finished, chain).lstrip("\n")
        if hold:
            follow_up += f"\n⏸️ Queue held: {hold}. Send resume when ready."
        text = outcome_message(
            job.project,
            job.task,
            outcome,
            spec.project_dir,
            follow_up=follow_up.strip("\n") or None,
            next_up=self._next_up(finished, chain),
            usage=usage_line(finished),
        )
        if outcome.resume_lost and had_answers:
            text = (
                f"⚠️ {job_label(job)}: the old session was gone, so this was a fresh run with your"
                f" questions and answers.\n{text}"
            )
        buttons = outcome_buttons(finished, chain)
        if finished.status == "REVIEW":
            track = (finished.id, finished.review_round)
            ids = await self.notifier.send_tracked(text, track, buttons=buttons)
            self.store.record_messages(ids, finished)
        else:
            await self.notifier.send(text, buttons=buttons)

    # --- usage windows (§7.1) -------------------------------------------------------------------

    def _note_rate_limit(self, info: dict) -> None:
        """Store the latest state of every window (for the pre-start check and `status`), and
        warn once per reset period when a window passes 75 %."""
        windows: dict[str, dict] = {}
        if isinstance(info.get("rateLimitType"), str):
            windows[info["rateLimitType"]] = info
        for name, window in (info.get("unifiedWindows") or {}).items():
            if isinstance(window, dict):
                windows[name] = window
        if not windows:
            return
        stored = self.store.get_kv(RATE_KEY)
        stored = stored if isinstance(stored, dict) else {}
        warned = self.store.get_kv(WARNED_KEY)
        warned = warned if isinstance(warned, dict) else {}
        warnings = []
        for name, window in windows.items():
            entry = {k: window.get(k) for k in ("status", "resetsAt", "utilization")}
            entry["seenAt"] = self.store.now()
            stored[name] = entry
            utilization = entry["utilization"]
            high = isinstance(utilization, int | float) and utilization >= WARN_UTILIZATION
            reset = entry["resetsAt"]
            if (entry["status"] == "allowed_warning" or high) and warned.get(name) != reset:
                warned[name] = reset
                pct = (
                    f" at {round(utilization * 100)}%"
                    if isinstance(utilization, int | float)
                    else ""
                )
                when = (
                    f", resets {format_clock(int(reset), self.store.now())}"
                    if isinstance(reset, int | float)
                    else ""
                )
                warnings.append(f"⚠️ Usage: {WINDOW_NAMES.get(name, name)} window{pct}{when}")
        self.store.set_kv(RATE_KEY, stored)
        if warnings:
            self.store.set_kv(WARNED_KEY, warned)
            task = asyncio.get_running_loop().create_task(self.notifier.send("\n".join(warnings)))
            self._background.add(task)
            task.add_done_callback(self._background.discard)

    # --- message parts --------------------------------------------------------------------------

    def _next_up(self, job: Job, chain: Chain) -> str | None:
        if job.status != "DONE" or chain.status != "ACTIVE":
            return None
        nxt = next((j for j in self.store.chain_jobs(chain.id) if j.status in WAITING), None)
        return f"{nxt.task_no} ({model_effort(nxt)})" if nxt else None

    def _follow_up(self, job: Job, chain: Chain) -> str:
        """How to go on after this job, from the chain's state ("" when nothing to say)."""
        jobs = self.store.chain_jobs(chain.id)
        if chain.status == "DONE":
            done = sum(j.status == "DONE" for j in jobs)
            return f"\n🏁 Chain {chain.id} done: {done}/{len(jobs)} tasks." if len(jobs) > 1 else ""
        if chain.status == "PAUSED" and (job.status in PAUSING or job.status == "CANCELLED"):
            left = sum(j.status in WAITING for j in jobs)
            if left:
                return (
                    f"\nChain {chain.id} paused, {left} more waiting."
                    f" Send: continue {chain.id} · or clear"
                )
            again = "re-run it" if job.status != "CANCELLED" else "close it"
            return f"\nSend: continue {chain.id} to {again}."
        return ""
