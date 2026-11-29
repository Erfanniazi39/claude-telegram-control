"""End to end: Telegram updates → bot handlers → queue → worker → runner → the fake CLI.

Only the Telegram HTTP layer, the `claude` binary and the clock are fake. Each test is one story
told through the messages the owner would send and receive.
"""

import json
import logging

from harness import OWNER, FakeClock, arg

from ctc.db import DB_FILE


def scenarios(monkeypatch, mapping: dict[str, str]) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO_MAP", json.dumps(mapping))


def add_second_project(harness) -> None:
    root = harness.tmp_path / "other"
    (root / ".git").mkdir(parents=True)
    (root / "CLAUDE.md").write_text(
        "## Task table\n| # | Task | Model | Effort |\n|---|---|---|---|\n"
        "| 01 | Alpha | Haiku | low |\n| 02 | Beta | Haiku | low |\n"
    )
    with (harness.tmp_path / "projects.yaml").open("a") as f:
        f.write(f"  - name: other\n    path: {root}\n    aliases: [o]\n")


def prompts(harness) -> list[str]:
    return [arg(argv, "-p") for argv in harness.launches()]


async def test_five_tasks_across_two_projects(make_harness):
    harness = await make_harness()
    add_second_project(harness)
    await harness.say("run demo 1-3")
    await harness.say("run other 1-2")
    await harness.settle()
    assert harness.statuses(1) == ["DONE"] * 3 and harness.statuses(2) == ["DONE"] * 2
    assert harness.chain_status(1) == harness.chain_status(2) == "DONE"
    models = [(arg(a, "--model"), arg(a, "--effort")) for a in harness.launches()]
    assert models == [
        ("sonnet", "medium"),
        ("opus", "high"),
        ("sonnet", "medium"),
        ("haiku", "low"),
        ("haiku", "low"),
    ]
    assert len({arg(a, "--session-id") for a in harness.launches()}) == 5  # fresh each task
    done = [m for m in harness.sent if m.startswith("✅")]
    assert [m.split(" · ")[0] for m in done] == ["✅ demo"] * 3 + ["✅ other"] * 2


async def test_review_answer_continue(make_harness, monkeypatch):
    scenarios(monkeypatch, {"task 02": "review"})
    harness = await make_harness()
    await harness.say("run demo 1-3")
    await harness.settle()
    assert harness.statuses() == ["DONE", "REVIEW", "QUEUED"]
    assert harness.chain_status() == "PAUSED"
    question = harness.message_id()
    scenarios(monkeypatch, {})
    await harness.say("1. 8080\n2. yes", reply_to=question)
    await harness.settle()
    assert harness.statuses() == ["DONE"] * 3 and harness.chain_status() == "DONE"
    asked, resumed = harness.launches()[1], harness.launches()[2]
    assert arg(resumed, "--resume") == arg(asked, "--session-id")


async def test_transient_error_retry_done(make_harness, monkeypatch):
    scenarios(monkeypatch, {"task 01": "transient"})
    harness = await make_harness(clock=FakeClock())
    await harness.say("run demo 1-2")
    await harness.settle()
    assert harness.statuses() == ["RETRY_WAIT", "QUEUED"]
    assert harness.sent[-1].startswith("⏳ demo · Task 01")
    scenarios(monkeypatch, {})
    await harness.advance(2 * 60)
    assert harness.statuses() == ["DONE"] * 2 and harness.chain_status() == "DONE"
    first, retry = harness.launches()[:2]
    assert arg(retry, "--resume") == arg(first, "--session-id")


async def test_usage_limit_wait_resume(make_harness, monkeypatch):
    scenarios(monkeypatch, {"task 01": "usage_limit"})
    clock = FakeClock()
    harness = await make_harness(clock=clock)
    await harness.say("run demo 1-2")
    await harness.settle()
    assert harness.statuses() == ["LIMIT_WAIT", "QUEUED"]
    assert harness.sent[-1].startswith("⏸️ Usage limit — resuming at")
    scenarios(monkeypatch, {})
    await harness.advance(60)
    assert len(harness.launches()) == 1  # nothing starts before the reset
    await harness.advance(1_796_112_000 - clock.t + 121)  # the fake CLI's resetsAt + margin
    assert harness.statuses() == ["DONE"] * 2 and harness.chain_status() == "DONE"
    assert "(usage limit)" in prompts(harness)[1]


async def test_crash_mid_job_restart_recover(make_harness, monkeypatch):
    scenarios(monkeypatch, {"task 01": "gate"})
    first = await make_harness()
    await first.say("run demo 1-2")
    job = await first.running(pid=True)
    # The bot goes away mid-run: the worker stops, the job stays RUNNING in the database.
    assert await first.bot.worker.stop(15)
    await first.bot.notifier.stop()
    assert first.bot.store.job(job.id).status == "RUNNING"
    first.bot.store.close()

    scenarios(monkeypatch, {})
    second = await make_harness(keep_hello=True)
    await second.settle()
    assert second.sent[0].startswith("🟢 CTC online — 1 interrupted job recovered")
    assert second.statuses() == ["DONE"] * 2 and second.chain_status() == "DONE"
    resumed = second.launches()[1]
    assert arg(resumed, "--resume") == job.session_id
    assert "interrupted (bot restarted)" in arg(resumed, "-p")


async def test_unauthorised_user_is_ignored(make_harness, caplog):
    harness = await make_harness()
    with caplog.at_level(logging.WARNING):
        for text in ("run demo 1-3", "status", "stop", "answer demo 1: hi"):
            await harness.say(text, user=OWNER + 1)
        await harness.say("run demo 1", chat=-100, chat_type="group")
    await harness.settle()
    assert harness.sent == [] and harness.launches() == []
    assert harness.bot.store.waiting_jobs() == [] and harness.bot.worker.held is None
    assert (harness.tmp_path / "data" / DB_FILE).exists()
    assert "answer demo" not in caplog.text
