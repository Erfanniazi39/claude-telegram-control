from pathlib import Path

import pytest
from telegram.error import BadRequest, NetworkError, TimedOut

from ctc import notifier
from ctc.notifier import (
    Notifier,
    Redactor,
    outcome_message,
    resume_command,
    split_message,
    start_message,
)
from ctc.runner import RunOutcome, TaskResult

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

    async def send_message(self, **kwargs):
        if self.errors:
            raise self.errors.pop(0)
        self.sent.append(kwargs)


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


def test_review_format_shows_five_questions_and_resume_hint():
    text = message(outcome(status="REVIEW"))
    assert text.startswith("❓ nba · Task 08 needs you:")
    assert "5. Which port?" in text and "6. " not in text and "+2 more" in text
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
