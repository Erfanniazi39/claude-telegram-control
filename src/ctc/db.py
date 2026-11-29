"""SQLite store for chains, jobs and small global state (docs/architecture.md §3, §8).

Every state change is committed before the worker acts on it, so a crash never loses a job.
All methods are synchronous: each is a few small statements on a local WAL database.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, fields
from importlib import resources
from pathlib import Path

DB_FILE = "ctc.db"

TERMINAL = ("DONE", "CANCELLED")
# Owner-waiting states: the job's chain is PAUSED until `continue` (or 07's answer / skip).
PAUSING = ("REVIEW", "BLOCKED", "FAILED", "INTERRUPTED")
WAITING = ("QUEUED", "RETRY_WAIT", "LIMIT_WAIT")  # not started yet, or waiting for a timer

Clock = Callable[[], float]


@dataclass
class Chain:
    id: int
    project: str
    command: str
    status: str
    created_at: int
    updated_at: int


@dataclass
class Job:
    id: int
    chain_id: int
    position: int
    project: str
    task_no: str
    task_title: str | None
    model: str
    effort: str
    prompt: str
    status: str
    session_id: str
    session_started: int
    next_prompt: str | None
    attempts: int
    not_before: int | None
    pid: int | None
    reason: str | None
    cancel_reason: str | None
    result_json: str | None
    summary: str | None
    commit_hash: str | None
    tests: str | None
    num_turns: int | None
    duration_ms: int | None
    cost_usd: float | None
    created_at: int
    started_at: int | None
    finished_at: int | None
    updated_at: int
    review_round: int

    @property
    def task(self) -> int:
        return int(self.task_no)


@dataclass(frozen=True)
class NewJob:
    task: int
    title: str | None
    model: str
    effort: str


@dataclass
class Finish:
    """What the worker learned from a run, written in one transaction by `finish_job`."""

    status: str
    reason: str | None = None
    cancel_reason: str | None = None
    result_json: str | None = None
    summary: str | None = None
    commit_hash: str | None = None
    tests: str | None = None
    num_turns: int | None = None
    duration_ms: int | None = None
    cost_usd: float | None = None
    session_started: bool = False


def _row(cls, row: sqlite3.Row | None):
    if row is None:
        return None
    return cls(**{f.name: row[f.name] for f in fields(cls)})


def task_prompt(task: int) -> str:
    return f"run task {task:02d}"


class Store:
    def __init__(self, path: Path | str, clock: Clock = time.time):
        self.path = Path(path)
        self._clock = clock
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None: no implicit transactions; `tx()` opens them explicitly.
        self.conn = sqlite3.connect(str(path), isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.migrate()

    def close(self) -> None:
        self.conn.close()

    def now(self) -> int:
        return int(self._clock())

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")

    # --- migrations (§8) ------------------------------------------------------------------------

    @staticmethod
    def migrations() -> list[tuple[int, str]]:
        folder = resources.files("ctc") / "migrations"
        found = []
        for entry in folder.iterdir():
            name = entry.name
            if name.endswith(".sql") and name[:4].isdigit():
                found.append((int(name[:4]), entry.read_text(encoding="utf-8")))
        return sorted(found)

    def schema_version(self) -> int:
        return self.conn.execute("PRAGMA user_version").fetchone()[0]

    def migrate(self) -> None:
        current = self.schema_version()
        for version, sql in self.migrations():
            if version <= current:
                continue
            # executescript commits on its own, so BEGIN/COMMIT are part of the script.
            self.conn.executescript(f"BEGIN;\n{sql}\nPRAGMA user_version = {version};\nCOMMIT;")
            current = version

    # --- events and kv --------------------------------------------------------------------------

    def _event(
        self, kind: str, *, job_id: int | None = None, chain_id: int | None = None, **data
    ) -> None:
        self.conn.execute(
            "INSERT INTO events (ts, job_id, chain_id, kind, data) VALUES (?, ?, ?, ?, ?)",
            (self.now(), job_id, chain_id, kind, json.dumps(data) if data else None),
        )

    def get_kv(self, key: str):
        row = self.conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def set_kv(self, key: str, value) -> None:
        with self.tx():
            self.conn.execute(
                "INSERT INTO kv (key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, json.dumps(value)),
            )

    def delete_kv(self, key: str) -> None:
        with self.tx():
            self.conn.execute("DELETE FROM kv WHERE key = ?", (key,))

    # --- reading --------------------------------------------------------------------------------

    def chain(self, chain_id: int) -> Chain | None:
        return _row(
            Chain, self.conn.execute("SELECT * FROM chains WHERE id = ?", (chain_id,)).fetchone()
        )

    def job(self, job_id: int) -> Job | None:
        return _row(Job, self.conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone())

    def chain_jobs(self, chain_id: int) -> list[Job]:
        rows = self.conn.execute(
            "SELECT * FROM jobs WHERE chain_id = ? ORDER BY position", (chain_id,)
        ).fetchall()
        return [_row(Job, r) for r in rows]

    def running_job(self) -> Job | None:
        row = self.conn.execute("SELECT * FROM jobs WHERE status = 'RUNNING'").fetchone()
        return _row(Job, row)

    def waiting_jobs(self) -> list[Job]:
        """Jobs that haven't run yet (or wait for a timer), in the order they would run."""
        rows = self.conn.execute(
            "SELECT j.* FROM jobs j JOIN chains c ON c.id = j.chain_id"
            " WHERE j.status IN ('QUEUED', 'RETRY_WAIT', 'LIMIT_WAIT')"
            " ORDER BY c.created_at, c.id, j.position"
        ).fetchall()
        return [_row(Job, r) for r in rows]

    def paused_chains(self) -> list[tuple[Chain, Job | None, int]]:
        """(chain, the job it stopped at, number of jobs still waiting) for every PAUSED chain."""
        out = []
        rows = self.conn.execute("SELECT * FROM chains WHERE status = 'PAUSED' ORDER BY id")
        for chain in [_row(Chain, r) for r in rows.fetchall()]:
            jobs = self.chain_jobs(chain.id)
            stopped = next((j for j in jobs if j.status in PAUSING), None)
            if stopped is None:  # paused by a cancel: the last cancelled job
                stopped = next((j for j in reversed(jobs) if j.cancel_reason == "cancelled"), None)
            left = sum(j.status in WAITING for j in jobs)
            out.append((chain, stopped, left))
        return out

    def recent_results(self, limit: int = 3) -> list[Job]:
        rows = self.conn.execute(
            "SELECT * FROM jobs WHERE finished_at IS NOT NULL"
            " AND COALESCE(cancel_reason, '') <> 'cleared'"
            " ORDER BY finished_at DESC, id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [_row(Job, r) for r in rows]

    def latest_status_by_task(self, project: str) -> dict[int, str]:
        """Status of the newest job of every task of a project that CTC has ever queued."""
        rows = self.conn.execute(
            "SELECT task_no, status FROM jobs WHERE id IN"
            " (SELECT MAX(id) FROM jobs WHERE project = ? GROUP BY task_no)",
            (project,),
        ).fetchall()
        return {int(r["task_no"]): r["status"] for r in rows}

    def open_job_for_task(self, project: str, task: int) -> Job | None:
        """A job of this task that is queued, running or in a chain that is still open."""
        row = self.conn.execute(
            "SELECT j.* FROM jobs j JOIN chains c ON c.id = j.chain_id"
            " WHERE j.project = ? AND j.task_no = ?"
            " AND j.status NOT IN ('DONE', 'CANCELLED') AND c.status IN ('ACTIVE', 'PAUSED')"
            " ORDER BY j.id DESC LIMIT 1",
            (project, f"{task:02d}"),
        ).fetchone()
        return _row(Job, row)

    # --- picking the next job (§3) --------------------------------------------------------------

    def next_job(self) -> Job | None:
        due = self.conn.execute(
            "SELECT * FROM jobs WHERE status IN ('RETRY_WAIT', 'LIMIT_WAIT')"
            " AND not_before <= ? ORDER BY not_before, id LIMIT 1",
            (self.now(),),
        ).fetchone()
        if due is not None:
            return _row(Job, due)
        row = self.conn.execute(
            "SELECT j.* FROM jobs j JOIN chains c ON c.id = j.chain_id"
            " WHERE j.status = 'QUEUED' AND c.status = 'ACTIVE'"
            " AND NOT EXISTS (SELECT 1 FROM jobs k WHERE k.chain_id = j.chain_id"
            "   AND k.position < j.position AND k.status NOT IN ('DONE', 'CANCELLED'))"
            " ORDER BY c.created_at, c.id, j.position LIMIT 1"
        ).fetchone()
        return _row(Job, row)

    # --- writing --------------------------------------------------------------------------------

    def add_chain(self, project: str, command: str, jobs: list[NewJob]) -> tuple[Chain, list[Job]]:
        if not jobs:
            raise ValueError("a chain needs at least one job")
        now = self.now()
        with self.tx():
            cur = self.conn.execute(
                "INSERT INTO chains (project, command, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (project, command, now, now),
            )
            chain_id = cur.lastrowid
            for position, new in enumerate(jobs):
                self.conn.execute(
                    "INSERT INTO jobs (chain_id, position, project, task_no, task_title, model,"
                    " effort, prompt, session_id, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        chain_id,
                        position,
                        project,
                        f"{new.task:02d}",
                        new.title,
                        new.model,
                        new.effort,
                        task_prompt(new.task),
                        str(uuid.uuid4()),
                        now,
                        now,
                    ),
                )
            self._event("command", chain_id=chain_id, command=command, jobs=len(jobs))
        return self.chain(chain_id), self.chain_jobs(chain_id)

    def start_job(self, job_id: int) -> None:
        """QUEUED / *_WAIT → RUNNING. Committed before the process is spawned."""
        now = self.now()
        with self.tx():
            cur = self.conn.execute(
                "UPDATE jobs SET status = 'RUNNING', pid = NULL, not_before = NULL,"
                " started_at = COALESCE(started_at, ?), updated_at = ?"
                " WHERE id = ? AND status IN ('QUEUED', 'RETRY_WAIT', 'LIMIT_WAIT')",
                (now, now, job_id),
            )
            if cur.rowcount != 1:
                raise RuntimeError(f"job {job_id} is not startable")
            self._event("state_change", job_id=job_id, to="RUNNING")

    def set_pid(self, job_id: int, pid: int) -> None:
        with self.tx():
            self.conn.execute(
                "UPDATE jobs SET pid = ? WHERE id = ? AND status = 'RUNNING'", (pid, job_id)
            )

    def mark_session_started(self, job_id: int) -> None:
        with self.tx():
            self.conn.execute("UPDATE jobs SET session_started = 1 WHERE id = ?", (job_id,))

    def finish_job(self, job_id: int, finish: Finish) -> tuple[Job, Chain]:
        """RUNNING → a final or owner-waiting state, and the chain follows (§3 chain states)."""
        now = self.now()
        with self.tx():
            self.conn.execute(
                "UPDATE jobs SET status = ?, reason = ?, cancel_reason = ?,"
                " result_json = COALESCE(?, result_json), summary = COALESCE(?, summary),"
                " commit_hash = COALESCE(?, commit_hash), tests = COALESCE(?, tests),"
                " num_turns = COALESCE(?, num_turns),"
                " duration_ms = COALESCE(duration_ms, 0) + COALESCE(?, 0),"
                " cost_usd = COALESCE(cost_usd, 0) + COALESCE(?, 0),"
                " session_started = MAX(session_started, ?), pid = NULL, next_prompt = NULL,"
                " finished_at = ?, updated_at = ?"
                " WHERE id = ?",
                (
                    finish.status,
                    finish.reason,
                    finish.cancel_reason,
                    finish.result_json,
                    finish.summary,
                    finish.commit_hash,
                    finish.tests,
                    finish.num_turns,
                    finish.duration_ms,
                    finish.cost_usd,
                    int(finish.session_started),
                    now,
                    now,
                    job_id,
                ),
            )
            if finish.result_json is not None:  # a real result: the answers did their job
                self._consume_answers(job_id)
            if finish.status == "REVIEW":
                self.conn.execute(
                    "UPDATE jobs SET review_round = review_round + 1 WHERE id = ?", (job_id,)
                )
            job = self.job(job_id)
            self._event("state_change", job_id=job_id, to=finish.status, reason=finish.reason)
            self._settle_chain(
                job.chain_id,
                pause=finish.status in PAUSING
                or (finish.status == "CANCELLED" and finish.cancel_reason == "cancelled"),
            )
        return self.job(job_id), self.chain(job.chain_id)

    def _settle_chain(self, chain_id: int, *, pause: bool) -> None:
        """Inside a transaction: an ACTIVE chain becomes DONE when nothing is left, else PAUSED
        when asked. PAUSED and CANCELLED chains are left alone."""
        open_jobs = self.conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE chain_id = ? AND status NOT IN ('DONE', 'CANCELLED')",
            (chain_id,),
        ).fetchone()[0]
        status = "DONE" if open_jobs == 0 else "PAUSED" if pause else None
        if status is None:
            return
        cur = self.conn.execute(
            "UPDATE chains SET status = ?, updated_at = ? WHERE id = ? AND status = 'ACTIVE'",
            (status, self.now(), chain_id),
        )
        if cur.rowcount:
            self._event("state_change", chain_id=chain_id, to=status)

    def clear(self) -> tuple[int, int]:
        """`clear`: every waiting job → CANCELLED (cleared), every open chain → CANCELLED.

        The RUNNING job keeps running; its chain is cancelled, so nothing follows it.
        Returns (jobs cancelled, chains cancelled).
        """
        now = self.now()
        with self.tx():
            jobs = self.conn.execute(
                "UPDATE jobs SET status = 'CANCELLED', cancel_reason = 'cleared',"
                " reason = 'cleared', finished_at = ?, updated_at = ?"
                " WHERE status IN ('QUEUED', 'RETRY_WAIT', 'LIMIT_WAIT')",
                (now, now),
            ).rowcount
            chains = self.conn.execute(
                "UPDATE chains SET status = 'CANCELLED', updated_at = ?"
                " WHERE status IN ('ACTIVE', 'PAUSED')",
                (now,),
            ).rowcount
            self._event("command", command="clear", jobs=jobs, chains=chains)
        return jobs, chains

    def continue_chain(self, chain_id: int, prompt_for: Callable[[Job], str]) -> Job | None:
        """PAUSED → ACTIVE. The job it stopped at (if any) is queued again with a resume prompt
        and fresh attempts. Returns that job, or None when the chain was paused by a cancel."""
        now = self.now()
        with self.tx():
            chain = self.chain(chain_id)
            if chain is None or chain.status != "PAUSED":
                raise ValueError("not paused")
            stopped = [j for j in self.chain_jobs(chain_id) if j.status in PAUSING]
            for job in stopped:
                self.conn.execute(
                    "UPDATE jobs SET status = 'QUEUED', attempts = 0, reason = NULL,"
                    " next_prompt = ?, finished_at = NULL, updated_at = ? WHERE id = ?",
                    (prompt_for(job), now, job.id),
                )
                self._event("state_change", job_id=job.id, to="QUEUED", by="continue")
            self.conn.execute(
                "UPDATE chains SET status = 'ACTIVE', updated_at = ? WHERE id = ?", (now, chain_id)
            )
            self._event("state_change", chain_id=chain_id, to="ACTIVE", by="continue")
            self._settle_chain(chain_id, pause=False)  # nothing left → DONE
        return self.job(stopped[0].id) if stopped else None

    # --- questions and answers (task 07) --------------------------------------------------------

    def review_jobs(self) -> list[Job]:
        """Jobs waiting for the owner's answers (their chain is still open), oldest first."""
        rows = self.conn.execute(
            "SELECT j.* FROM jobs j JOIN chains c ON c.id = j.chain_id"
            " WHERE j.status = 'REVIEW' AND c.status = 'PAUSED' ORDER BY j.finished_at, j.id"
        ).fetchall()
        return [_row(Job, r) for r in rows]

    def latest_job(self, project: str, task: int, statuses: tuple[str, ...]) -> Job | None:
        """The newest job of a task in one of `statuses`, preferring one in a paused chain."""
        marks = ", ".join("?" * len(statuses))
        row = self.conn.execute(
            "SELECT j.* FROM jobs j JOIN chains c ON c.id = j.chain_id"
            f" WHERE j.project = ? AND j.task_no = ? AND j.status IN ({marks})"
            " ORDER BY c.status = 'PAUSED' DESC, j.id DESC LIMIT 1",
            (project, f"{task:02d}", *statuses),
        ).fetchone()
        return _row(Job, row)

    def pending_answers(self, job_id: int) -> dict[int, str]:
        """Answers not yet delivered to a run that returned a result."""
        rows = self.conn.execute(
            "SELECT question_no, text FROM answers WHERE job_id = ? AND consumed_at IS NULL"
            " ORDER BY question_no",
            (job_id,),
        ).fetchall()
        return {r["question_no"]: r["text"] for r in rows}

    def _consume_answers(self, job_id: int) -> None:
        self.conn.execute(
            "UPDATE answers SET consumed_at = ? WHERE job_id = ? AND consumed_at IS NULL",
            (self.now(), job_id),
        )

    def add_answers(
        self,
        job_id: int,
        answers: dict[int, str],
        complete: Callable[[dict[int, str]], bool],
    ) -> bool:
        """Store answers for a REVIEW job. When `complete(all pending answers)` is true, the job
        is queued again and its chain becomes ACTIVE, in the same transaction. True if queued."""
        now = self.now()
        with self.tx():
            job = self.job(job_id)
            if job is None or job.status != "REVIEW" or self.chain(job.chain_id).status != "PAUSED":
                raise ValueError("not waiting for answers")
            for number, text in answers.items():
                self.conn.execute(
                    "INSERT INTO answers (job_id, question_no, text, created_at)"
                    " VALUES (?, ?, ?, ?) ON CONFLICT(job_id, question_no)"
                    " WHERE consumed_at IS NULL DO UPDATE SET text = excluded.text,"
                    " created_at = excluded.created_at",
                    (job_id, number, text, now),
                )
            self._event("command", job_id=job_id, command="answer", questions=sorted(answers))
            if not complete(self.pending_answers(job_id)):
                return False
            self.conn.execute(
                "UPDATE jobs SET status = 'QUEUED', attempts = 0, reason = NULL,"
                " next_prompt = NULL, finished_at = NULL, updated_at = ? WHERE id = ?",
                (now, job_id),
            )
            self.conn.execute(
                "UPDATE chains SET status = 'ACTIVE', updated_at = ? WHERE id = ?",
                (now, job.chain_id),
            )
            self._event("state_change", job_id=job_id, to="QUEUED", by="answer")
            self._event("state_change", chain_id=job.chain_id, to="ACTIVE", by="answer")
        return True

    def skip_job(self, job_id: int) -> tuple[Job, Chain]:
        """An owner-waiting job → CANCELLED (skipped); its chain goes on without it."""
        now = self.now()
        with self.tx():
            job = self.job(job_id)
            if (
                job is None
                or job.status not in PAUSING
                or self.chain(job.chain_id).status != "PAUSED"
            ):
                raise ValueError("not skippable")
            self.conn.execute(
                "UPDATE jobs SET status = 'CANCELLED', cancel_reason = 'skipped',"
                " reason = 'skipped', next_prompt = NULL, finished_at = ?, updated_at = ?"
                " WHERE id = ?",
                (now, now, job_id),
            )
            self._consume_answers(job_id)
            self._event("state_change", job_id=job_id, to="CANCELLED", by="skip")
            self.conn.execute(
                "UPDATE chains SET status = 'ACTIVE', updated_at = ? WHERE id = ?",
                (now, job.chain_id),
            )
            self._event("state_change", chain_id=job.chain_id, to="ACTIVE", by="skip")
            self._settle_chain(job.chain_id, pause=False)  # nothing left → DONE
        return self.job(job_id), self.chain(job.chain_id)

    def record_messages(self, message_ids: list[int], job: Job, kind: str = "review") -> None:
        """Remember which bot messages ask this job's current questions (reply → answer)."""
        with self.tx():
            self.conn.executemany(
                "INSERT OR REPLACE INTO tg_messages (message_id, job_id, kind, created_at, round)"
                " VALUES (?, ?, ?, ?, ?)",
                [(m, job.id, kind, self.now(), job.review_round) for m in message_ids],
            )

    def message_job(self, message_id: int) -> tuple[Job, int] | None:
        """(job, question round) that a bot message asked about."""
        row = self.conn.execute(
            "SELECT job_id, round FROM tg_messages WHERE message_id = ?", (message_id,)
        ).fetchone()
        return (self.job(row["job_id"]), row["round"]) if row else None

    def questions_sent(self, job: Job) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM tg_messages WHERE job_id = ? AND round = ?", (job.id, job.review_round)
        ).fetchone()
        return row is not None

    def recover_interrupted(self) -> list[Job]:
        """Startup: a job left RUNNING by a crash → INTERRUPTED, its chain → PAUSED.

        Not rerun automatically (task 08 adds that). The returned jobs still carry their pid.
        """
        now = self.now()
        with self.tx():
            rows = self.conn.execute("SELECT * FROM jobs WHERE status = 'RUNNING'").fetchall()
            jobs = [_row(Job, r) for r in rows]
            for job in jobs:
                self.conn.execute(
                    "UPDATE jobs SET status = 'INTERRUPTED', reason = 'bot restarted',"
                    " pid = NULL, finished_at = ?, updated_at = ? WHERE id = ?",
                    (now, now, job.id),
                )
                self._event("state_change", job_id=job.id, to="INTERRUPTED", reason="bot restarted")
                self._settle_chain(job.chain_id, pause=True)
        return jobs
