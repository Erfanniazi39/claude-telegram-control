"""The single worker: picks the next job, runs it, stores the outcome, notifies (§3).

One job at a time, globally (D5/D17). Every state change is committed before the worker acts:
`start_job` before the process is spawned, `finish_job` before the outcome is sent. Retries,
usage-limit waits and automatic restart recovery come in task 08; until then a transient error or a
usage limit ends the job as FAILED (the limit also holds the queue) and a job found RUNNING at
startup becomes INTERRUPTED.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from ctc.answers import fresh_prompt, resume_prompt
from ctc.db import PAUSING, WAITING, Chain, Finish, Job, Store
from ctc.notifier import (
    Notifier,
    format_clock,
    outcome_message,
    start_message,
    task_label,
)
from ctc.registry import Project
from ctc.runner import RunOutcome, RunSpec, describe_tool, run_task

log = logging.getLogger("ctc.worker")

HOLD_KEY = "worker_hold"
IDLE_POLL_S = 60.0  # safety net; the bot wakes the worker on every change
LEFTOVER_GRACE_S = 5.0

RunFunction = Callable[..., Awaitable[RunOutcome]]
ProjectResolver = Callable[[str], "Project | str"]  # name → project, or an error text

# --- resume prompts (§3) ------------------------------------------------------------------------


def interrupted_prompt(job: Job) -> str:
    return (
        f"CTC: the previous run of task {job.task_no} was interrupted ({job.reason or 'unknown'})."
        " Continue the task from where you stopped. First check git status, recent commits and the"
        " tracker task, so you don't redo or duplicate finished steps."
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


# --- outcome → job state ------------------------------------------------------------------------


def finish_from(outcome: RunOutcome, now: float | None = None) -> tuple[Finish, str | None]:
    """The job's final state for an outcome, and a reason to hold the queue (or None)."""
    common = {
        "num_turns": outcome.num_turns,
        "duration_ms": outcome.wall_ms,
        "cost_usd": outcome.cost_usd,
        "session_started": outcome.session_started,
    }
    result = outcome.result
    if outcome.kind == "result" and result is not None:
        return (
            Finish(
                status=result.status,
                reason=None if result.status == "DONE" else result.summary,
                result_json=result.model_dump_json(),
                summary=result.summary,
                commit_hash=result.commit,
                tests=result.tests,
                **common,
            ),
            None,
        )
    if outcome.kind == "cancelled":
        return Finish(
            status="CANCELLED", cancel_reason="cancelled", reason="cancelled", **common
        ), None
    hold = None
    if outcome.kind == "usage_limit":
        reset = f", resets {format_clock(outcome.reset_at, now)}" if outcome.reset_at else ""
        hold = f"usage limit{reset}"
    elif outcome.kind == "config_error" and outcome.hold:
        hold = f"fix on the PC: {outcome.reason}"
    summary = result.summary if result is not None else None
    return Finish(status="FAILED", reason=outcome.reason, summary=summary, **common), hold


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

    @property
    def label(self) -> str:
        return task_label(self.job.project, self.job.task)


def job_label(job: Job) -> str:
    return task_label(job.project, job.task)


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
    ):
        self.store = store
        self.notifier = notifier
        self._resolve = resolve_project
        self._run_task = run
        self._claude_bin = claude_bin
        self._idle_poll_s = idle_poll_s
        self._wake = asyncio.Event()
        self.current: Current | None = None
        self.task: asyncio.Task | None = None

    # --- control --------------------------------------------------------------------------------

    @property
    def held(self) -> str | None:
        """Why the queue is held (`stop`, a usage limit, an auth problem), or None."""
        value = self.store.get_kv(HOLD_KEY)
        return value.get("reason", "held") if isinstance(value, dict) else None

    def hold(self, reason: str) -> None:
        self.store.set_kv(HOLD_KEY, {"reason": reason, "since": self.store.now()})

    def release(self) -> bool:
        was_held = self.held is not None
        self.store.delete_kv(HOLD_KEY)
        self.wake()
        return was_held

    def wake(self) -> None:
        self._wake.set()

    def cancel_current(self) -> Current | None:
        current = self.current
        if current is not None:
            current.cancel.set()
        return current

    def start(self) -> asyncio.Task:
        self.task = asyncio.create_task(self._loop(), name="ctc-worker")
        return self.task

    async def stop(self, timeout: float) -> bool:
        """Shutdown: cancel the loop, which kills a running claude. The job stays RUNNING in
        the database and is reported as INTERRUPTED after the restart. True if it stopped."""
        task = self.task
        if task is None or task.done():
            return True
        task.cancel()
        _, pending = await asyncio.wait({task}, timeout=timeout)
        return not pending

    async def recover(self) -> list[Job]:
        """Startup: RUNNING jobs → INTERRUPTED (chains paused); leftover claude groups killed."""
        jobs = self.store.recover_interrupted()
        for job in jobs:
            if job.pid:
                await kill_leftover(job.pid)
        return jobs

    # --- the loop -------------------------------------------------------------------------------

    async def _loop(self) -> None:
        while True:
            self._wake.clear()
            job = None if self.held else self.store.next_job()
            if job is None:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), self._idle_poll_s)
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
        )

    async def run_job(self, job: Job) -> None:
        project = self._resolve(job.project)
        self.store.start_job(job.id)  # written before acting
        if isinstance(project, str):
            finished, chain = self.store.finish_job(
                job.id, Finish(status="FAILED", reason=project[:200])
            )
            await self.notifier.send(
                f"⛔ {job_label(job)} could not run — {project}" + self._follow_up(finished, chain)
            )
            return

        spec = self._spec(job, project)
        chain_jobs = self.store.chain_jobs(job.chain_id)
        current = Current(job, spec, time.monotonic(), asyncio.Event(), len(chain_jobs))
        self.current = current
        try:
            await self._run(current, project)
        finally:
            self.current = None

    async def _run(self, current: Current, project: Project) -> None:
        job, spec = current.job, current.spec
        start = start_message(job.project, job.task, job.model, job.effort)
        if current.chain_size > 1:
            start += f" · chain {job.chain_id} ({job.position + 1}/{current.chain_size})"
        await self.notifier.send(start)

        def on_event(event: dict) -> None:
            kind = event.get("type")
            if kind == "system" and event.get("subtype") == "init" and not job.session_started:
                job.session_started = 1
                self.store.mark_session_started(job.id)
            elif kind == "assistant":
                for block in (event.get("message") or {}).get("content") or []:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        current.last_tool = self.notifier.redactor(describe_tool(block))

        try:
            outcome = await self._run_task(
                spec,
                cancel=current.cancel,
                on_event=on_event,
                on_spawn=lambda pid: self.store.set_pid(job.id, pid),
            )
        except asyncio.CancelledError:
            raise  # shutdown: the job stays RUNNING and is recovered at startup
        except Exception as exc:
            log.exception("run crashed")
            finish = Finish(status="FAILED", reason=f"internal error: {type(exc).__name__}")
            finished, chain = self.store.finish_job(job.id, finish)
            await self.notifier.send(
                f"⛔ {job_label(job)} failed — {finish.reason}" + self._follow_up(finished, chain)
            )
            return

        had_answers = bool(self.store.pending_answers(job.id))
        finish, hold = finish_from(outcome)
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
        )
        if outcome.resume_lost and had_answers:
            text = (
                f"⚠️ {job_label(job)}: the old session was gone, so this was a fresh run with your"
                f" questions and answers.\n{text}"
            )
        if finished.status == "REVIEW":
            self.store.record_messages(await self.notifier.send_tracked(text), finished)
        else:
            await self.notifier.send(text)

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
