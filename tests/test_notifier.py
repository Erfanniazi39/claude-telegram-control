from pathlib import Path
from types import SimpleNamespace

import pytest
from telegram.error import BadRequest, Forbidden, NetworkError, TimedOut

from ctc import notifier
from ctc.db import NewJob, Store
from ctc.notifier import (
    Notifier,
    Redactor,
    format_tokens,
    outcome_message,
    resume_command,
    split_message,
    start_message,
    usage_line,
)
from ctc.runner import TOKEN_FIELDS, RunOutcome, TaskResult

TOKEN = "123456789:" + "AbC-_" * 7
SESSION = "11111111-2222-3333-4444-555555555555"
redactor = Redactor(TOKEN, 987654321, Path("/home/bob"))


@pytest.mark.parametrize(
    "secret",
    [
        TOKEN,
        "sk-ant-api03-abcdefghijklmnop",
        "sk-proj-abcdefghijklmnopqrstuvwx",
        "ghp_" + "a1" * 18,
        "github_pat_" + "a1" * 18,
        "xoxb-1234567890-abcdefgh",
        "AKIAIOSFODNN7EXAMPLE",
        "eyJhbGciOiJI.eyJzdWIiOiIx.SflKxwRJSMeKKF2",
        "deadbeef" * 6,
        "aB3dE6gH9jK2mN5pQ8sT1vW4yZ7bC0eF3hI6kL9n",
    ],
)
def test_redacts_secrets(secret):
    out = redactor(f"before {secret} after")
    assert secret not in out
    assert out.startswith("before ") and out.endswith(" after")


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("DEBUG=hunter2", "hunter2"),
        ('export PASS="a b c"', "a b c"),
        ("DATABASE_URL=postgres://u:pw@host/db", "pw@host"),
        ("set it with SOME_KEY=abc123 then", "abc123"),
        ("x\n  KEY=value1\ny", "value1"),
        ("connect to redis://:s3cretpw@localhost", "s3cretpw"),
        ("api_key: supersecretvalue", "supersecretvalue"),
        ("Authorization: Bearer abcdefghijklmnopqrst", "abcdefghijklmnopqrst"),
        ("-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----", "MIIabc"),
    ],
)
def test_redacts_env_lines_and_credentials(text, secret):
    assert secret not in redactor(text)


def test_redaction_keeps_ordinary_text():
    text = (
        f"commit abc1234 · 42 passed · claude --resume {SESSION}\n"
        "src/ctc/very_long_module_name_for_testing_purposes/another_file.py\n"
        "x = 1, mode=fast, /home/bobby/x"
    )
    assert redactor(text) == text


def test_redacts_home_and_user_id_on_boundaries():
    assert redactor("/home/bob/p and /home/bob.") == "~/p and ~."
    assert redactor("id 987654321, not 19876543210") == "id <user-id>, not 19876543210"


def test_split_short_and_empty():
    assert split_message("hi") == ["hi"]
    assert split_message("  \n ") == []


def test_split_prefers_newlines_then_spaces_then_hard_cut():
    assert split_message("aaaa\nbbbb cc", 8) == ["aaaa", "bbbb cc"]
    assert split_message("aaaa bbbb", 6) == ["aaaa", "bbbb"]
    assert split_message("a" * 25, 10) == ["a" * 10, "a" * 10, "a" * 5]


def test_split_counts_utf16_and_keeps_all_text():
    chunks = split_message("😀" * 5000)
    assert all(len(c.encode("utf-16-le")) // 2 <= 4000 for c in chunks)
    assert "".join(chunks) == "😀" * 5000


class FakeBot:
    def __init__(self, errors=()):
        self.errors = list(errors)
        self.sent: list[dict] = []
        self.down = False

    async def send_message(self, **kwargs):
        if self.down:
            raise NetworkError("down")
        if self.errors:
            raise self.errors.pop(0)
        self.sent.append(kwargs)
        return type("Message", (), {"message_id": len(self.sent)})()


@pytest.fixture
def no_sleep(monkeypatch):
    async def sleep(_):
        pass

    monkeypatch.setattr(notifier.asyncio, "sleep", sleep)


async def test_send_redacts_before_splitting_and_uses_plain_text():
    bot = FakeBot()
    await Notifier(bot, 1, redactor).send("a " * 2010 + TOKEN + " <b>&")
    assert len(bot.sent) == 2
    joined = " ".join(m["text"] for m in bot.sent)
    assert TOKEN not in joined and TOKEN[:15] not in joined
    assert joined.endswith("<b>&")
    assert all("parse_mode" not in m for m in bot.sent)


@pytest.mark.parametrize(
    ("errors", "delivered"),
    [
        ([NetworkError("x"), NetworkError("x")], 1),
        ([NetworkError("x")] * 3, 0),
        ([TimedOut()], 1),
        ([TimedOut(), TimedOut()], 0),
        ([BadRequest("x")], 0),
    ],
)
async def test_send_retries(errors, delivered, no_sleep):
    bot = FakeBot(errors)
    assert await Notifier(bot, 1, redactor).send("hi") is bool(delivered)
    assert len(bot.sent) == delivered


def outcome(kind="result", status="DONE", **kw) -> RunOutcome:
    result = None
    if kind == "result":
        result = TaskResult(
            status=status,
            summary="All good.",
            questions=["Which port?"] * 7 if status == "REVIEW" else [],
            commit="abc1234",
            tests="3 passed",
        )
    base = dict(kind=kind, result=result, reason="boom", session_id=SESSION, session_started=True)
    base.update(kw)
    return RunOutcome(**base)


def message(o: RunOutcome) -> str:
    return outcome_message("nba", 8, o, Path("/srv/nba"))


def test_start_and_done_formats():
    assert start_message("nba", 8, "sonnet", "medium") == "▶️ nba · Task 08 · Sonnet · medium"
    assert message(outcome(wall_ms=14 * 60_000)) == (
        "✅ nba · Task 08 done — All good. · tests 3 passed · commit abc1234 · 14 min"
    )


def test_review_format_shows_every_question_and_the_hints():
    text = message(outcome(status="REVIEW"))
    assert text.startswith("❓ nba · Task 08 needs you:")
    assert "7. Which port?" in text and "answer nba 8: <text>" in text
    assert f"cd /srv/nba && claude --resume {SESSION}" in text


@pytest.mark.parametrize(
    ("o", "start"),
    [
        (outcome(status="BLOCKED"), "⛔ nba · Task 08 blocked — All good."),
        (outcome(status="FAILED"), "⛔ nba · Task 08 failed — All good."),
        (outcome("timeout"), "⛔ nba · Task 08 failed — boom"),
        (outcome("task_failure"), "⛔ nba · Task 08 failed — boom"),
        (outcome("transient"), "⛔ nba · Task 08 failed — boom. Send `run nba 8`"),
        (outcome("config_error", hold=True), "⛔ nba · Task 08 could not run — boom"),
        (outcome("cancelled"), "⛔ nba · Task 08 cancelled"),
        (outcome("usage_limit", reset_at=0), "⏸️ nba · Task 08 — usage limit"),
    ],
)
def test_problem_formats(o, start):
    assert message(o).startswith(start)


def test_no_resume_hint_without_a_session_and_denials_are_listed():
    denial = {"tool_name": "Bash", "tool_input": {"command": "mkdir x"}}
    text = message(outcome("config_error", session_started=False, permission_denials=[denial]))
    assert "--resume" not in text
    assert text.endswith("🔐 denied: Bash(mkdir x)")


def test_resume_command_quotes_but_keeps_tilde():
    folder = Path.home() / "My Projects" / "x"
    assert resume_command(folder, "s") == "cd ~/'My Projects/x' && claude --resume s"


# --- outbox (task 08) ---------------------------------------------------------------------------


class Clock:
    def __init__(self):
        self.t = 1_800_000_000

    def __call__(self):
        return self.t


async def nap(_):
    pass


@pytest.fixture
def outbox(tmp_path):
    store = Store(tmp_path / "ctc.db", clock=Clock())
    yield store
    store.close()


def texts(bot):
    return [m["text"] for m in bot.sent]


async def test_a_long_message_queues_from_the_part_that_failed(outbox):
    bot = FakeBot()
    notifier = Notifier(bot, 1, redactor, outbox, sleep=nap)
    calls = 0
    original = bot.send_message

    async def second_part_fails(**kwargs):
        nonlocal calls
        calls += 1
        if calls >= 2:
            raise NetworkError("down")
        return await original(**kwargs)

    bot.send_message = second_part_fails
    assert await notifier.send("a " * 2010 + "end") is False
    assert len(bot.sent) == 1 and notifier.pending == 1
    assert await notifier.send(TOKEN) is False  # queued behind, without trying
    assert outbox.outbox_entries()[1].text == "<redacted>"  # stored redacted
    bot.send_message = original
    outbox._clock.t += 60  # not late enough for the 🕓 note
    assert await notifier.flush() and notifier.pending == 0
    assert texts(bot)[1].endswith("end") and texts(bot)[2] == "<redacted>"


async def test_flush_stops_at_the_first_network_failure_and_drops_refused_parts(outbox):
    bot = FakeBot()
    notifier = Notifier(bot, 1, redactor, outbox, sleep=nap)
    outbox.outbox_add(["one", "two"])
    bot.down = True
    assert await notifier.flush() is False and notifier.pending == 2
    bot.down = False
    bot.errors = [Forbidden("blocked")]
    outbox._clock.t += 600
    assert await notifier.flush() is True
    (only,) = texts(bot)  # "one" was refused for good and dropped
    assert only.startswith("🕓 from ") and only.endswith(": two")


async def test_timed_out_twice_is_queued_and_a_queued_question_is_mapped(outbox):
    _, (job,) = outbox.add_chain("p", "run p 1", [NewJob(1, "T", "sonnet", "low")])
    bot = FakeBot([TimedOut(), TimedOut()])
    notifier = Notifier(bot, 1, redactor, outbox, sleep=nap)
    assert await notifier.send_tracked("❓ question", (job.id, 0)) == []
    assert outbox.questions_sent(job)
    assert await notifier.flush()
    assert outbox.message_job(1)[0].id == job.id


async def test_without_an_outbox_a_failed_send_is_only_logged():
    bot = FakeBot()
    bot.down = True
    notifier = Notifier(bot, 1, redactor, sleep=nap)
    assert await notifier.send("hi") is False
    assert notifier.pending == 0 and await notifier.flush()


def spent(**kw):
    fields = dict.fromkeys(
        (*TOKEN_FIELDS, "five_hour_start", "five_hour_end", "seven_day_start", "seven_day_end")
    )
    return SimpleNamespace(**{**fields, **kw})


def test_format_tokens_is_compact():
    values = (0, 950, 1_000, 21_400, 999_499, 999_500, 1_840_000)
    assert [format_tokens(v) for v in values] == [
        "0", "950", "1k", "21k", "999k", "1.00M", "1.84M"
    ]  # fmt: skip


def test_usage_line_in_full():
    job = spent(
        input_tokens=21_000,
        output_tokens=38_000,
        cache_creation_input_tokens=80_000,
        cache_read_input_tokens=1_701_000,
        five_hour_start=0.20,
        five_hour_end=0.26,
        seven_day_start=0.05,
        seven_day_end=0.06,
    )
    assert usage_line(job) == (
        "📊 1.84M tokens (in 21k · out 38k · cache 1.78M) · 5-hour +6% · 7-day +1%"
    )


def test_usage_line_leaves_out_what_is_unknown():
    assert usage_line(spent(five_hour_start=0.1, five_hour_end=0.2)) is None
    assert usage_line(spent(input_tokens=0, output_tokens=0)) is None
    job = spent(output_tokens=500, five_hour_start=0.1, seven_day_end=0.2)
    assert usage_line(job) == "📊 500 tokens (out 500)"


def test_usage_line_says_when_a_window_reset():
    job = spent(
        input_tokens=5,
        five_hour_start=0.9,
        five_hour_end=0.03,
        seven_day_start=0.4,
        seven_day_end=0.4,
    )
    assert usage_line(job) == "📊 5 tokens (in 5) · 5-hour reset · 7-day +0%"


def test_the_usage_line_is_on_done_review_and_blocked_messages():
    for status, questions in (("DONE", []), ("REVIEW", ["Which?"]), ("BLOCKED", [])):
        result = TaskResult(status=status, summary="S.", questions=questions)
        outcome = RunOutcome(kind="result", result=result, reason="", session_id="s")
        text = outcome_message("p", 1, outcome, Path("/x"), usage="📊 line", follow_up="hint")
        lines = text.splitlines()
        assert lines.index("📊 line") < lines.index("hint")
