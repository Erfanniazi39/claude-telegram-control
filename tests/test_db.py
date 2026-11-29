"""The SQLite store: migrations, picking order (§3) and the chain state machine."""

import sqlite3

import pytest

from ctc.db import Finish, NewJob, Store
from ctc.runner import RunOutcome, TaskResult
from ctc.worker import continue_prompt, finish_from


class Clock:
    def __init__(self):
        self.t = 1_800_000_000

    def __call__(self):
        self.t += 1
        return self.t


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "ctc.db", clock=Clock())
    yield s
    s.close()


def jobs(*numbers):
    return [NewJob(n, f"T{n}", "sonnet", "low") for n in numbers]


def run_to(store, job, status, **kw):
    store.start_job(job.id)
    return store.finish_job(job.id, Finish(status=status, **kw))


# --- schema ---------------------------------------------------------------------------------------


def test_migrations_build_the_schema_on_an_empty_db(store, tmp_path):
    assert store.schema_version() == max(v for v, _ in Store.migrations()) == 1
    tables = {
        r[0] for r in store.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert tables == {"chains", "jobs", "answers", "events", "tg_messages", "kv"}
    assert store.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert store.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    store.close()
    again = Store(tmp_path / "ctc.db")  # reopening applies nothing twice
    assert again.schema_version() == 1
    again.close()


def test_schema_rejects_bad_states_and_two_running_jobs(store):
    _, (a, b) = store.add_chain("p", "run p 1-2", jobs(1, 2))
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute("UPDATE jobs SET status = 'MAYBE' WHERE id = ?", (a.id,))
    store.start_job(a.id)
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute("UPDATE jobs SET status = 'RUNNING' WHERE id = ?", (b.id,))
    with pytest.raises(RuntimeError):
        store.start_job(a.id)  # already running


def test_add_chain_stores_jobs_with_their_own_sessions(store):
    chain, created = store.add_chain("p", "run p 3,5", jobs(3, 5))
    assert (chain.status, chain.command) == ("ACTIVE", "run p 3,5")
    assert [(j.task_no, j.position, j.prompt) for j in created] == [
        ("03", 0, "run task 03"),
        ("05", 1, "run task 05"),
    ]
    assert len({j.session_id for j in created}) == 2
    with pytest.raises(ValueError):
        store.add_chain("p", "run p", [])


# --- picking ------------------------------------------------------------------------------------


def test_next_job_keeps_chain_order_and_skips_paused_chains(store):
    _, (a1, a2) = store.add_chain("p", "run p 1-2", jobs(1, 2))
    _, (b1,) = store.add_chain("q", "run q 1", jobs(1))
    assert store.next_job().id == a1.id
    run_to(store, a1, "DONE")
    assert store.next_job().id == a2.id
    _, chain = run_to(store, a2, "REVIEW", reason="Need input.")
    assert chain.status == "PAUSED"
    assert store.next_job().id == b1.id
    run_to(store, b1, "DONE")
    assert store.next_job() is None


def test_a_paused_chain_holds_back_its_later_jobs(store):
    _, (a1, a2, a3) = store.add_chain("p", "run p 1-3", jobs(1, 2, 3))
    _, chain = run_to(store, a1, "BLOCKED", reason="denied")
    assert chain.status == "PAUSED"
    assert store.next_job() is None
    assert [j.status for j in store.waiting_jobs()] == ["QUEUED", "QUEUED"]
    ((paused, stopped, left),) = store.paused_chains()
    assert (paused.id, stopped.id, left) == (chain.id, a1.id, 2)


def test_chain_is_done_when_every_job_is_done(store):
    _, (a1, a2) = store.add_chain("p", "run p 1-2", jobs(1, 2))
    _, chain = run_to(store, a1, "DONE")
    assert chain.status == "ACTIVE"
    _, chain = run_to(store, a2, "DONE", summary="ok", commit_hash="abc", duration_ms=5)
    assert chain.status == "DONE"
    done = store.job(a2.id)
    assert (done.summary, done.commit_hash, done.duration_ms, done.finished_at is not None) == (
        "ok",
        "abc",
        5,
        True,
    )


# --- owner commands -----------------------------------------------------------------------------


def test_continue_requeues_the_stopped_job_with_a_resume_prompt(store):
    _, (a1, a2) = store.add_chain("p", "run p 1-2", jobs(1, 2))
    run_to(store, a1, "FAILED", reason="tests fail")
    store.conn.execute("UPDATE jobs SET attempts = 2 WHERE id = ?", (a1.id,))
    job = store.continue_chain(a1.chain_id, continue_prompt)
    assert (job.status, job.attempts, job.reason) == ("QUEUED", 0, None)
    assert job.next_prompt.startswith("CTC: the owner says continue task 01.")
    assert store.chain(a1.chain_id).status == "ACTIVE"
    assert store.next_job().id == a1.id
    with pytest.raises(ValueError):
        store.continue_chain(a1.chain_id, continue_prompt)  # not paused any more


def test_clear_cancels_waiting_jobs_and_open_chains(store):
    _, (a1, a2) = store.add_chain("p", "run p 1-2", jobs(1, 2))
    _, (b1,) = store.add_chain("q", "run q 1", jobs(1))
    store.start_job(a1.id)
    assert store.clear() == (2, 2)
    assert [j.status for j in store.chain_jobs(a1.chain_id)] == ["RUNNING", "CANCELLED"]
    assert store.job(b1.id).cancel_reason == "cleared"
    _, chain = store.finish_job(a1.id, Finish(status="DONE"))
    assert chain.status == "CANCELLED"  # a cleared chain is not revived
    assert store.next_job() is None
    assert [j.id for j in store.recent_results()] == [a1.id]  # cleared jobs aren't "results"


def test_recover_marks_running_jobs_interrupted(store):
    _, (a1, a2) = store.add_chain("p", "run p 1-2", jobs(1, 2))
    store.start_job(a1.id)
    store.set_pid(a1.id, 4321)
    store.mark_session_started(a1.id)
    (found,) = store.recover_interrupted()
    assert (found.id, found.pid) == (a1.id, 4321)
    job = store.job(a1.id)
    assert (job.status, job.reason, job.pid, job.session_started) == (
        "INTERRUPTED",
        "bot restarted",
        None,
        1,
    )
    assert store.chain(a1.chain_id).status == "PAUSED"
    assert store.next_job() is None
    resumed = store.continue_chain(a1.chain_id, continue_prompt)
    assert "was interrupted (bot restarted)" in resumed.next_prompt
    assert store.recover_interrupted() == []


def test_latest_status_and_open_job_per_task(store):
    _, (a1,) = store.add_chain("p", "run p 1", jobs(1))
    run_to(store, a1, "FAILED")
    _, (b1, b2) = store.add_chain("p", "run p 1-2", jobs(1, 2))
    run_to(store, b1, "DONE")
    assert store.latest_status_by_task("p") == {1: "DONE", 2: "QUEUED"}
    assert store.open_job_for_task("p", 2).id == b2.id
    assert store.open_job_for_task("p", 1).id == a1.id  # FAILED in a paused chain
    store.clear()
    assert store.open_job_for_task("p", 1) is None


def test_kv_round_trip(store):
    assert store.get_kv("worker_hold") is None
    store.set_kv("worker_hold", {"reason": "stop"})
    store.set_kv("worker_hold", {"reason": "usage limit"})
    assert store.get_kv("worker_hold") == {"reason": "usage limit"}
    store.delete_kv("worker_hold")
    assert store.get_kv("worker_hold") is None


# --- outcome mapping ----------------------------------------------------------------------------


def outcome(kind, result=None, **kw):
    return RunOutcome(kind=kind, result=result, reason=kw.pop("reason", kind), session_id="s", **kw)


@pytest.mark.parametrize(
    ("out", "status", "hold"),
    [
        (outcome("result", TaskResult(status="DONE", summary="ok", commit="abc")), "DONE", None),
        (outcome("result", TaskResult(status="BLOCKED", summary="need x")), "BLOCKED", None),
        (outcome("cancelled"), "CANCELLED", None),
        (outcome("transient", reason="API Error: Overloaded"), "FAILED", None),
        (outcome("timeout", reason="timeout after 90 min"), "FAILED", None),
        (outcome("usage_limit", reset_at=1_800_003_600), "FAILED", "usage limit, resets"),
        (outcome("config_error", reason="auth", hold=True), "FAILED", "fix on the PC: auth"),
        (outcome("config_error", reason="unknown model x"), "FAILED", None),
    ],
)
def test_finish_from_maps_every_outcome(out, status, hold):
    finish, held = finish_from(out, now=1_800_000_000)
    assert finish.status == status
    assert (held or "").startswith(hold or "") and bool(held) == bool(hold)
    if status == "DONE":
        assert (finish.reason, finish.commit_hash) == (None, "abc")
    if status == "CANCELLED":
        assert finish.cancel_reason == "cancelled"
