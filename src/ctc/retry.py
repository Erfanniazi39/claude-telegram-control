"""Retry and usage-limit policy (docs/architecture.md §7.1–§7.3, task 08).

`plan_outcome` decides what happens to a job after one launch: finish it (a final or owner-waiting
state), retry it later (transient error, first timeout) or wait for the usage limit to reset.
Pure functions over an injected `now`, so every path is testable without sleeping.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from ctc.db import Finish, Job
from ctc.runner import TOKEN_FIELDS, RunOutcome

DEFAULT_BACKOFF_MINUTES = "2,10,30"
LIMIT_MARGIN_S = 120  # after the reported reset time, before trying again
LIMIT_PROBE_S = 30 * 60  # reset time unknown: try again this often
MAX_RESTARTS = 3  # restarts in a row that find the same job RUNNING → FAILED
TIMEOUT_RETRIES = 1  # a wall-clock timeout is retried once, then FAILED
MIN_LIMIT_WAIT_S = 60  # never relaunch sooner than this after a limit hit


def parse_minutes(text: str) -> tuple[int, ...]:
    """'2,10,30' → (120, 600, 1800) seconds. Raises ValueError on anything else."""
    values = []
    for part in str(text).split(","):
        minutes = float(part.strip())  # ValueError for junk
        if not 0 < minutes <= 24 * 60:
            raise ValueError("each backoff must be between 0 and 1440 minutes")
        values.append(max(1, round(minutes * 60)))
    if not values or len(values) > 10:
        raise ValueError("give 1 to 10 backoff values")
    return tuple(values)


@dataclass(frozen=True)
class RetryPolicy:
    backoff_s: tuple[int, ...] = (120, 600, 1800)
    limit_margin_s: int = LIMIT_MARGIN_S
    limit_probe_s: int = LIMIT_PROBE_S
    max_restarts: int = MAX_RESTARTS
    timeout_retries: int = TIMEOUT_RETRIES

    @property
    def max_retries(self) -> int:
        return len(self.backoff_s)

    def backoff(self, attempts: int) -> int:
        """Delay before the retry that follows `attempts` earlier retries."""
        return self.backoff_s[min(attempts, len(self.backoff_s) - 1)]

    @classmethod
    def from_settings(cls, settings) -> RetryPolicy:
        return cls(
            backoff_s=parse_minutes(settings.ctc_retry_backoff_minutes),
            limit_probe_s=max(60, round(settings.ctc_limit_probe_minutes * 60)),
        )


ERROR_CLASS = {"transient": "transient error", "timeout": "timeout"}


@dataclass
class Plan:
    action: Literal["finish", "retry", "limit"]
    finish: Finish | None = None
    hold: str | None = None  # finish only: reason to hold the whole queue
    not_before: int | None = None  # retry / limit: when to launch again
    reason: str = ""
    reset_known: bool = True  # limit: False = the reset time is a guess, we probe
    timeout: bool = False  # retry: this retry is for a timeout


def finish_from(outcome: RunOutcome) -> tuple[Finish, str | None]:
    """The job's final state for an outcome that is not retried, and a reason to hold the queue."""
    common = {
        "num_turns": outcome.num_turns,
        "duration_ms": outcome.wall_ms,
        "cost_usd": outcome.cost_usd,
        "session_started": outcome.session_started,
        **{name: getattr(outcome, name) for name in TOKEN_FIELDS},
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
    if outcome.kind == "config_error" and outcome.hold:
        hold = f"fix on the PC: {outcome.reason}"
    summary = result.summary if result is not None else None
    return Finish(status="FAILED", reason=outcome.reason, summary=summary, **common), hold


def plan_outcome(outcome: RunOutcome, job: Job, policy: RetryPolicy, now: int) -> Plan:
    """What to do after one launch of `job` (its counters are the values before this launch).

    Task failures and config errors are never retried automatically.
    """
    kind = outcome.kind
    if kind == "usage_limit":
        known = outcome.reset_at is not None
        until = outcome.reset_at + policy.limit_margin_s if known else now + policy.limit_probe_s
        if until < now + MIN_LIMIT_WAIT_S:  # reset time already passed but still limited
            until, known = now + policy.limit_probe_s, False
        return Plan("limit", not_before=until, reason="usage limit", reset_known=known)

    if kind == "transient" and job.attempts < policy.max_retries:
        return Plan("retry", not_before=now + policy.backoff(job.attempts), reason=outcome.reason)
    if (
        kind == "timeout"
        and job.timeouts < policy.timeout_retries
        and job.attempts < policy.max_retries
    ):
        return Plan(
            "retry",
            not_before=now + policy.backoff(job.attempts),
            reason=outcome.reason,
            timeout=True,
        )

    finish, hold = finish_from(outcome)
    if kind == "transient":
        finish.reason = f"transient error, gave up after {job.attempts} retries: {outcome.reason}"
    elif kind == "timeout" and job.timeouts:
        finish.reason = f"{outcome.reason}, again after a retry"
    return Plan("finish", finish=finish, hold=hold, reason=finish.reason or "")
