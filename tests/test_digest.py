"""The evening digest: formatting, the schedule and the command."""

from datetime import datetime

from harness import FakeClock

from ctc.bot import parse_command
from ctc.db import Finish, NewJob, Store
from ctc.digest import day_start, digest_text, due, parse_time, settings_of


def at(hour: int, minute: int = 0, day: int = 29) -> int:
    return int(datetime(2026, 11, day, hour, minute).timestamp())


def finish(store, job, status, **kw):
    store.start_job(job.id)
    store.finish_job(job.id, Finish(status=status, **kw))


def test_digest_lists_done_waiting_failures_and_totals(tmp_path):
    clock = FakeClock(at(10, day=28))
    store = Store(tmp_path / "db", clock=clock)
    jobs = lambda *n: [NewJob(i, "T", "sonnet", "low") for i in n]  # noqa: E731
    _, (old,) = store.add_chain("old", "run old 9", jobs(9))
    finish(store, old, "DONE", duration_ms=1000, cost_usd=5.0)
    clock.t = at(12)
    _, (a, b) = store.add_chain("demo", "run demo 1-2", jobs(1, 2))
    finish(store, a, "DONE", duration_ms=60_000, num_turns=4, cost_usd=0.5, input_tokens=1_500_000)
    finish(store, b, "REVIEW", duration_ms=60_000, num_turns=2, cost_usd=0.25, output_tokens=40_000)
    _, (c, _) = store.add_chain("nba", "run nba 3-4", jobs(3, 4))
    finish(store, c, "FAILED", reason="boom")

    text = digest_text(
        at(21), store.jobs_since(day_start(at(21))), store.paused_chains(), 1, "Usage: 5-hour 20%"
    )
    assert "✅ Finished today: 1\ndemo: 01" in text and "old" not in text
    assert "❓ Waiting for you:\nchain 2: demo · Task 02 — review" in text
    assert "chain 3: nba · Task 03 — failed, 1 waiting" in text
    assert "⛔ Failures today: 1\nnba · Task 03 — boom" in text
    assert "📥 Queued: 1" in text
    assert "📊 2 jobs ran" in text and "6 turns · ≈$0.75 (notional) · 1.54M tokens" in text
    assert text.endswith("Usage: 5-hour 20%")
    store.close()


def test_an_empty_day():
    text = digest_text(at(21), [], [], 0)
    assert text.splitlines()[1:] == ["✅ Finished today: none", "❓ Nothing is waiting for you."]


def test_times_and_when_it_is_due():
    assert parse_time("9:05") == "09:05"
    assert parse_time("24:00") is None and parse_time("9") is None
    settings = settings_of(None)
    assert not due(settings, at(20, 59)) and due(settings, at(21))
    assert not due({**settings, "last": "2026-11-29"}, at(22))
    assert not due({**settings, "enabled": False}, at(22))


def test_command_parsing():
    assert parse_command("digest").name == "digest"
    assert parse_command("/digest OFF").body == "off"
    assert parse_command("digest 7:30").body == "07:30"
    assert parse_command("digest soon").name == "error"


async def test_digest_command_and_daily_send(make_harness):
    clock = FakeClock(at(12))
    harness = await make_harness(clock=clock)
    await harness.say("digest")
    assert harness.sent[-1].startswith("🌙 CTC digest")
    await harness.say("digest 13:00")
    assert harness.sent[-1] == "🌙 Daily digest at 13:00, next today."
    assert not await harness.bot.send_due_digest()
    clock.t = at(13, 1)
    assert await harness.bot.send_due_digest()
    assert not await harness.bot.send_due_digest()  # once a day
    clock.t = at(13, 1, day=30)
    await harness.say("digest off")
    assert not await harness.bot.send_due_digest()
    await harness.say("digest on")  # 13:00 has passed today
    assert harness.sent[-1] == "🌙 Daily digest at 13:00, next tomorrow."
    assert not await harness.bot.send_due_digest()
