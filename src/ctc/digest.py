"""The evening digest: what finished today, what waits for the owner, failures, usage (task 11)."""

from __future__ import annotations

import re
from datetime import datetime

from ctc.db import Chain, Job
from ctc.notifier import format_duration, format_tokens, task_label, total_tokens

DIGEST_KEY = "digest"
DEFAULT_TIME = "21:00"
MAX_LINES = 15  # per section
_TIME = re.compile(r"([01]?[0-9]|2[0-3]):([0-5][0-9])")


def parse_time(text: str) -> str | None:
    """'9:05' → '09:05'; None if it isn't a time."""
    match = _TIME.fullmatch(text)
    return f"{int(match.group(1)):02d}:{match.group(2)}" if match else None


def settings_of(value: object) -> dict:
    stored = value if isinstance(value, dict) else {}
    return {"enabled": True, "time": DEFAULT_TIME, "last": None, **stored}


def _local(now: float) -> datetime:
    return datetime.fromtimestamp(now).astimezone()


def day_of(now: float) -> str:
    return _local(now).date().isoformat()


def day_start(now: float) -> int:
    """Local midnight of `now`'s day."""
    midnight = _local(now).replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
    return int(midnight.timestamp())


def passed(settings: dict, now: float) -> bool:
    return _local(now).strftime("%H:%M") >= settings["time"]


def due(settings: dict, now: float) -> bool:
    return settings["enabled"] and settings["last"] != day_of(now) and passed(settings, now)


def _section(title: str, lines: list[str]) -> list[str]:
    more = len(lines) - MAX_LINES
    return [title, *lines[:MAX_LINES], *([f"… and {more} more"] if more > 0 else [])]


def digest_text(
    now: float,
    jobs: list[Job],
    paused: list[tuple[Chain, Job | None, int]],
    queued: int,
    usage_line: str | None = None,
) -> str:
    """`jobs`: every job touched since local midnight. Their totals are whole-job."""
    since = day_start(now)
    finished = [j for j in jobs if j.finished_at is not None and j.finished_at >= since]
    done: dict[str, list[str]] = {}
    for job in finished:
        if job.status == "DONE":
            done.setdefault(job.project, []).append(job.task_no)
    lines = [f"🌙 CTC digest — {_local(now).strftime('%a %d %b')}"]
    if done:
        lines += _section(
            f"✅ Finished today: {sum(map(len, done.values()))}",
            [f"{project}: {', '.join(sorted(tasks))}" for project, tasks in sorted(done.items())],
        )
    else:
        lines.append("✅ Finished today: none")

    waiting = []
    for chain, job, left in paused:
        what = "paused"
        if job is not None:
            what = f"{task_label(job.project, job.task)} — {job.status.lower()}"
        more = f", {left} waiting" if left else ""
        waiting.append(f"chain {chain.id}: {what}{more}")
    if waiting:
        lines += _section("❓ Waiting for you:", waiting)
    else:
        lines.append("❓ Nothing is waiting for you.")

    failed = [
        f"{task_label(j.project, j.task)} — {(j.reason or j.status.lower())[:80]}"
        for j in finished
        if j.status in ("FAILED", "INTERRUPTED")
    ]
    if failed:
        lines += _section(f"⛔ Failures today: {len(failed)}", failed)
    if queued:
        lines.append(f"📥 Queued: {queued}")

    ran = [j for j in jobs if j.duration_ms]
    if ran:
        seconds = sum(j.duration_ms for j in ran) / 1000
        turns = sum(j.num_turns or 0 for j in ran)
        cost = sum(j.cost_usd or 0 for j in ran)
        tokens = sum(total_tokens(j) or 0 for j in ran)
        lines.append(
            f"📊 {len(ran)} job{'' if len(ran) == 1 else 's'} ran · {format_duration(seconds)}"
            f" · {turns} turns · ≈${cost:.2f} (notional)"
            + (f" · {format_tokens(tokens)} tokens" if tokens else "")
        )
    if usage_line:
        lines.append(usage_line)
    return "\n".join(lines)
