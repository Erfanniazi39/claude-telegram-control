"""The SQLite store: migrations, picking order (§3) and the chain state machine."""

import sqlite3

import pytest

from ctc.db import OUTBOX_MAX, Finish, NewJob, Store
from ctc.retry import RetryPolicy, finish_from, parse_minutes, plan_outcome
from ctc.runner import RunOutcome, TaskResult
from ctc.worker import continue_prompt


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
    assert store.schema_version() == max(v for v, _ in Store.migrations()) == 4
    tables = {
        r[0] for r in store.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert tables == {"chains", "jobs", "answers", "events", "tg_messages", "kv", "outbox"}
    assert store.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert store.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    store.close()
    again = Store(tmp_path / "ctc.db")  # reopening applies nothing twice
    assert again.schema_version() == 4
    again.close()


def test_migrating_an_existing_database_keeps_its_jobs(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    for version, sql in Store.migrations():
        if version <= 3:
            conn.executescript(f"{sql}\nPRAGMA user_version = {version};")
    conn.execute(
        "INSERT INTO chains (project, command, created_at, updated_at) VALUES ('p', 'run', 1, 1)"
    )
    conn.execute(
        "INSERT INTO jobs (chain_id, position, project, task_no, model, effort, prompt,"
        " session_id, cost_usd, created_at, updated_at)"
        " VALUES (1, 0, 'p', '01', 'sonnet', 'low', 'run task 01', 's', 0.5, 1, 1)"
    )
    conn.commit()
    conn.close()
    store = Store(path)
    job = store.job(1)
    assert store.schema_version() == 4
    assert (job.cost_usd, job.input_tokens, job.five_hour_start) == (0.5, None, None)
    store.close()


def test_tokens_and_utilization_add_up_over_launches(store):
    _, (job,) = store.add_chain("p", "run p 1", jobs(1))
    store.start_job(job.id)
    store.note_utilization(job.id, five_hour=0.2, seven_day=0.05)
    first = Finish(status="RETRY_WAIT", input_tokens=10, output_tokens=20)
    waiting = store.wait_job(
        job.id, "RETRY_WAIT", 0, reason="x", next_prompt="y", finish=first, attempt=True
    )
    assert (waiting.input_tokens, waiting.cache_read_input_tokens) == (10, None)
    store.start_job(job.id)
    store.note_utilization(job.id, five_hour=0.26)  # no 7-day figure: the last one stays
    done, _ = store.finish_job(
        job.id, Finish(status="DONE", input_tokens=5, cache_read_input_tokens=7)
    )
    assert (done.input_tokens, done.output_tokens) == (15, 20)
    assert (done.cache_creation_input_tokens, done.cache_read_input_tokens) == (None, 7)
    assert (done.five_hour_start, done.five_hour_end) == (0.2, 0.26)
    assert (done.seven_day_start, done.seven_day_end) == (0.05, 0.05)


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


def test_recover_puts_a_running_job_back_in_line_and_fails_after_three_restarts(store):
    _, (a1, a2) = store.add_chain("p", "run p 1-2", jobs(1, 2))
    for restart in (1, 2):
        store.start_job(a1.id)
        store.set_pid(a1.id, 4321)
        (found,) = store.running_jobs()
        assert (found.id, found.pid) == (a1.id, 4321)
        job = store.recover_job(a1.id, f"resume {restart}", max_restarts=3)
        assert (job.status, job.reason, job.pid, job.restarts) == (
            "RETRY_WAIT",
            "bot restarted",
            None,
            restart,
        )
        assert job.not_before <= store.now() and job.next_prompt == f"resume {restart}"
        assert job.attempts == 0  # a restart is not a retry
        assert store.next_job().id == a1.id  # due at once, before the rest of the chain
    store.start_job(a1.id)
    job = store.recover_job(a1.id, "resume 3", max_restarts=3)
    assert (job.status, job.reason) == ("FAILED", "interrupted by 3 restarts in a row")
    assert store.chain(a1.chain_id).status == "PAUSED"
    assert store.running_jobs() == []
    resumed = store.continue_chain(a1.chain_id, continue_prompt)
    assert resumed.status == "QUEUED"


def test_a_normal_end_resets_the_restart_count(store):
    _, (a1,) = store.add_chain("p", "run p 1", jobs(1))
    store.start_job(a1.id)
    store.recover_job(a1.id, "x", max_restarts=3)
    store.start_job(a1.id)
    job = store.wait_job(a1.id, "RETRY_WAIT", store.now() + 120, reason="r", next_prompt="p")
    assert job.restarts == 0


def test_wait_job_keeps_the_chain_active_and_blocks_other_chains(store):
    _, (a1, a2) = store.add_chain("p", "run p 1-2", jobs(1, 2))
    _, (b1,) = store.add_chain("q", "run q 1", jobs(1))
    store.start_job(a1.id)
    due = store.now() + 600
    finish = Finish(status="RUNNING", num_turns=3, duration_ms=1000, session_started=True)
    job = store.wait_job(
        a1.id,
        "RETRY_WAIT",
        due,
        reason="transient error: boom",
        next_prompt="go on",
        finish=finish,
        attempt=True,
    )
    assert (job.status, job.attempts, job.timeouts, job.not_before) == ("RETRY_WAIT", 1, 0, due)
    assert (job.session_started, job.duration_ms, job.next_prompt) == (1, 1000, "go on")
    assert store.chain(a1.chain_id).status == "ACTIVE"
    assert store.next_job() is None  # nothing else starts while a job waits to be retried
    assert [j.id for j in store.timer_jobs()] == [a1.id]
    with pytest.raises(RuntimeError):
        store.wait_job(a1.id, "RETRY_WAIT", due, reason="r", next_prompt="p")  # not running
    store._clock.t = due
    assert store.next_job().id == a1.id
    store.start_job(a1.id)
    job = store.wait_job(
        a1.id, "LIMIT_WAIT", due + 10, reason="usage limit", next_prompt="p", timeout=True
    )
    assert (job.attempts, job.timeouts) == (1, 1)
    assert store.limit_waits_due_now() == 1
    assert store.next_job().id == a1.id


def test_cancel_waiting_pauses_the_chain_and_clear_cancels_timers(store):
    _, (a1, a2) = store.add_chain("p", "run p 1-2", jobs(1, 2))
    store.start_job(a1.id)
    store.wait_job(a1.id, "RETRY_WAIT", store.now() + 60, reason="r", next_prompt="p")
    job, chain = store.cancel_waiting(a1.id)
    assert (job.status, job.cancel_reason, chain.status) == ("CANCELLED", "cancelled", "PAUSED")
    with pytest.raises(ValueError):
        store.cancel_waiting(a1.id)
    _, (b1,) = store.add_chain("q", "run q 1", jobs(1))
    store.start_job(b1.id)
    store.wait_job(b1.id, "LIMIT_WAIT", store.now() + 60, reason="usage limit", next_prompt="p")
    assert store.clear() == (2, 2)  # a2 and b1
    assert store.job(b1.id).status == "CANCELLED"


def test_outbox_keeps_order_maps_questions_and_caps_its_size(store):
    _, (a1,) = store.add_chain("p", "run p 1", jobs(1))
    store.outbox_add(["first", "second"])
    store.outbox_add(["❓ part"], a1.id, 0)
    assert store.outbox_size() == 3
    first, second, question = store.outbox_entries()
    assert [first.text, second.text, question.text] == ["first", "second", "❓ part"]
    assert store.questions_sent(store.job(a1.id))  # queued counts as sent: no duplicate ❓
    store.outbox_delivered(first.id, 10)
    store.outbox_drop(second.id)
    store.outbox_delivered(question.id, 12)
    assert store.outbox_size() == 0
    assert store.message_job(12)[0].id == a1.id and store.message_job(10) is None
    store.outbox_add([str(n) for n in range(OUTBOX_MAX + 5)])
    assert store.outbox_size() == OUTBOX_MAX
    assert store.outbox_entries(1)[0].text == "5"  # the oldest were dropped


def test_latest_status_and_live_job_per_task(store):
    _, (a1,) = store.add_chain("p", "run p 1", jobs(1))
    run_to(store, a1, "FAILED")
    _, (b1, b2) = store.add_chain("p", "run p 1-2", jobs(1, 2))
    run_to(store, b1, "DONE")
    assert store.latest_status_by_task("p") == {1: "DONE", 2: "QUEUED"}
    assert store.live_jobs("p")[2].id == b2.id
    assert store.live_jobs("p")[1].id == a1.id  # FAILED in a paused chain
    store.clear()
    assert store.live_jobs("p") == {}


def test_kv_round_trip(store):
    assert store.get_kv("worker_hold") is None
    store.set_kv("worker_hold", {"reason": "stop"})
    store.set_kv("worker_hold", {"reason": "usage limit"})
    assert store.get_kv("worker_hold") == {"reason": "usage limit"}
    store.delete_kv("worker_hold")
    assert store.get_kv("worker_hold") is None


# --- outcome mapping and retry policy (task 08) -------------------------------------------------


def outcome(kind, result=None, **kw):
    return RunOutcome(kind=kind, result=result, reason=kw.pop("reason", kind), session_id="s", **kw)


@pytest.mark.parametrize(
    ("out", "status", "hold"),
    [
        (outcome("result", TaskResult(status="DONE", summary="ok", commit="abc")), "DONE", None),
        (outcome("result", TaskResult(status="BLOCKED", summary="need x")), "BLOCKED", None),
        (outcome("cancelled"), "CANCELLED", None),
        (outcome("task_failure", reason="hit max turns 300"), "FAILED", None),
        (outcome("config_error", reason="auth", hold=True), "FAILED", "fix on the PC: auth"),
        (outcome("config_error", reason="unknown model x"), "FAILED", None),
    ],
)
def test_finish_from_maps_every_final_outcome(out, status, hold):
    finish, held = finish_from(out)
    assert finish.status == status
    assert held == hold
    if status == "DONE":
        assert (finish.reason, finish.commit_hash) == (None, "abc")
    if status == "CANCELLED":
        assert finish.cancel_reason == "cancelled"


NOW = 1_800_000_000
POLICY = RetryPolicy()


def a_job(store, attempts=0, timeouts=0):
    _, (job,) = store.add_chain("p", "run p 1", jobs(1))
    job.attempts, job.timeouts = attempts, timeouts
    return job


@pytest.mark.parametrize(("attempts", "delay"), [(0, 120), (1, 600), (2, 1800)])
def test_transient_errors_back_off_2_10_30_minutes(store, attempts, delay):
    plan = plan_outcome(outcome("transient", reason="boom"), a_job(store, attempts), POLICY, NOW)
    assert (plan.action, plan.not_before, plan.reason) == ("retry", NOW + delay, "boom")


def test_transient_error_after_the_last_retry_fails_with_its_class(store):
    plan = plan_outcome(outcome("transient", reason="boom"), a_job(store, 3), POLICY, NOW)
    assert plan.action == "finish" and plan.finish.status == "FAILED"
    assert plan.finish.reason == "transient error, gave up after 3 retries: boom"


def test_a_timeout_is_retried_once_then_fails(store):
    timeout = outcome("timeout", reason="timeout after 90 min")
    first = plan_outcome(timeout, a_job(store), POLICY, NOW)
    assert (first.action, first.timeout, first.not_before) == ("retry", True, NOW + 120)
    second = plan_outcome(timeout, a_job(store, attempts=1, timeouts=1), POLICY, NOW)
    assert second.action == "finish"
    assert second.finish.reason == "timeout after 90 min, again after a retry"


@pytest.mark.parametrize("kind", ["task_failure", "config_error"])
def test_task_and_config_errors_are_never_retried(store, kind):
    assert plan_outcome(outcome(kind), a_job(store), POLICY, NOW).action == "finish"


def test_usage_limit_waits_for_the_reset_plus_margin_or_probes(store):
    known = plan_outcome(outcome("usage_limit", reset_at=NOW + 3600), a_job(store), POLICY, NOW)
    assert (known.action, known.not_before, known.reset_known) == ("limit", NOW + 3720, True)
    unknown = plan_outcome(outcome("usage_limit"), a_job(store), POLICY, NOW)
    assert (unknown.not_before, unknown.reset_known) == (NOW + 1800, False)
    stale = plan_outcome(outcome("usage_limit", reset_at=NOW - 600), a_job(store), POLICY, NOW)
    assert (stale.not_before, stale.reset_known) == (NOW + 1800, False)
    many = plan_outcome(outcome("usage_limit", reset_at=NOW), a_job(store, 3), POLICY, NOW)
    assert many.action == "limit"  # a limit never uses up retries


@pytest.mark.parametrize(
    ("text", "seconds"), [("2,10,30", (120, 600, 1800)), ("0.5", (30,)), (" 1 , 2 ", (60, 120))]
)
def test_parse_minutes(text, seconds):
    assert parse_minutes(text) == seconds


@pytest.mark.parametrize("text", ["", "a", "0", "-1", "2,,3", "5000"])
def test_parse_minutes_rejects_junk(text):
    with pytest.raises(ValueError):
        parse_minutes(text)
