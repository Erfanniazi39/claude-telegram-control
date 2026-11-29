"""Updates go through a real `Application`; only the HTTP layer is faked."""

import asyncio
import json
import logging
import os
import sys
from pathlib import Path

import pytest
from telegram import Update
from telegram.request import BaseRequest

from ctc.__main__ import setup_logging
from ctc.bot import Command, build_application, parse_command, proxy_from_env
from ctc.config import Settings
from ctc.notifier import Redactor
from ctc.runner import RunOutcome, TaskResult

FAKE = Path(__file__).with_name("fake_claude.py")
TOKEN = "123456:" + "x" * 35
OWNER = 4242424


class FakeRequest(BaseRequest):
    def __init__(self):
        self.sent: list[str] = []
        self.fail_sends = False

    @property
    def read_timeout(self):
        return 1

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **kwargs):
        if url.endswith("/getMe"):
            result = {"id": 1, "is_bot": True, "first_name": "ctc", "username": "ctc_bot"}
        elif url.endswith("/sendMessage"):
            if self.fail_sends:
                return 403, b'{"ok": false, "error_code": 403, "description": "Forbidden: no"}'
            params = request_data.parameters
            assert params["chat_id"] == OWNER
            self.sent.append(params["text"])
            chat = {"id": OWNER, "type": "private"}
            result = {"message_id": len(self.sent), "date": 0, "chat": chat, "text": "x"}
        else:
            raise AssertionError(f"unexpected request {url.rsplit('/', 1)[-1]}")
        return 200, json.dumps({"ok": True, "result": result}).encode()


class Harness:
    def __init__(self, app, bot, request):
        self.app, self.bot, self.request = app, bot, request
        self.update_id = 0

    async def say(self, text, *, user=OWNER, chat=None, chat_type="private", key="message"):
        self.update_id += 1
        message = {
            "message_id": self.update_id,
            "date": 0,
            "chat": {"id": chat or user, "type": chat_type},
            "from": {"id": user, "is_bot": False, "first_name": "u"},
            "text": text,
        }
        update = Update.de_json({"update_id": self.update_id, key: message}, self.app.bot)
        await self.app.process_update(update)

    async def finish_run(self):
        await asyncio.wait_for(self.bot.run_handle, 30)

    @property
    def sent(self):
        return self.request.sent


@pytest.fixture
def make_harness(tmp_path):
    apps = []
    project = tmp_path / "proj"
    (project / ".git").mkdir(parents=True)
    (project / "CLAUDE.md").write_text(
        "## Task table\n"
        "| # | Task | Model | Effort |\n"
        "|---|---|---|---|\n"
        "| 01 | First | | |\n"
        "| 02 | Second | Opus 5.5 | high |\n"
        "| 03 | Third | Sonnet | medium |\n"
    )
    projects = tmp_path / "projects.yaml"
    projects.write_text(f"projects:\n  - name: demo\n    path: {project}\n    aliases: [d]\n")
    wrapper = tmp_path / "claude"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" "$@"\n')
    wrapper.chmod(0o755)

    async def make(**kwargs) -> Harness:
        settings = Settings(
            _env_file=None,
            telegram_bot_token=TOKEN,
            allowed_user_id=OWNER,
            ctc_projects_file=projects,
            claude_bin=str(wrapper),
        )
        request = FakeRequest()
        app, bot = build_application(settings, Redactor(TOKEN, OWNER), request=request, **kwargs)
        await app.initialize()
        apps.append(app)
        return Harness(app, bot, request)

    return make


@pytest.fixture
def blocking_run():
    """A runner that waits until the test releases it."""
    release = asyncio.Event()
    specs = []

    async def run(spec, **kwargs):
        specs.append(spec)
        kwargs["on_event"](
            {
                "type": "assistant",
                "message": {
                    "content": [{"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}]
                },
            }
        )
        await release.wait()
        result = TaskResult(status="DONE", summary="ok")
        return RunOutcome(kind="result", result=result, reason="ok", session_id=spec.session_id)

    run.release, run.specs = release, specs
    return run


# --- parsing ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("ping", Command("ping")),
        ("  Ping ", Command("ping")),
        ("/help@ctc_bot", Command("help")),
        ("/start abc", Command("help")),
        ("STATUS", Command("status")),
        ("run demo 8", Command("run", "demo", 8)),
        ("/projects", Command("projects")),
        ("tasks demo", Command("tasks", "demo")),
        ("/run Demo 08", Command("run", "Demo", 8)),
    ],
)
def test_parse(text, expected):
    assert parse_command(text) == expected


@pytest.mark.parametrize(
    ("text", "fragment"),
    [
        ("hello", "Unknown"),
        ("ping me", "Unknown"),
        ("/", "Unknown"),
        ("", "Unknown"),
        ("run", "Usage"),
        ("tasks", "Usage"),
        ("tasks a b", "Usage"),
        ("projects x", "Unknown"),
        ("run demo", "Usage"),
        ("run demo 0", "Usage"),
        ("run demo 1000", "Usage"),
        ("run demo x", "Usage"),
        ("run demo ١", "Usage"),
        ("run demo 1-3", "Chains"),
        ("run demo 1, 2", "Chains"),
    ],
)
def test_parse_errors(text, fragment):
    command = parse_command(text)
    assert command.name == "error" and fragment in command.error


@pytest.mark.parametrize(
    ("env", "proxy"),
    [
        ({}, None),
        ({"ALL_PROXY": "socks://127.0.0.1:1080/"}, "socks5://127.0.0.1:1080/"),
        ({"HTTPS_PROXY": "http://h:1", "ALL_PROXY": "socks://s:2"}, "http://h:1"),
        ({"https_proxy": "", "all_proxy": "socks5h://s:2"}, "socks5h://s:2"),
    ],
)
def test_proxy_from_env(env, proxy):
    assert proxy_from_env(env) == proxy


@pytest.mark.parametrize("url", ["socks://127.0.0.1:9/", "http://127.0.0.1:9/"])
def test_application_builds_with_a_proxy_in_the_environment(monkeypatch, url):
    monkeypatch.setenv("ALL_PROXY", url)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("https_proxy", raising=False)
    settings = Settings(_env_file=None, telegram_bot_token=TOKEN, allowed_user_id=OWNER)
    build_application(settings, Redactor(TOKEN, OWNER))


async def test_http_timeouts_allow_a_slow_proxy_but_keep_the_short_pool_timeout():
    from ctc.bot import HTTP_TIMEOUT_S, _http_request

    request = _http_request(1)
    timeout = request._client.timeout
    assert timeout.connect == timeout.read == timeout.write == HTTP_TIMEOUT_S >= 20
    assert timeout.pool == 1.0
    await request.shutdown()


async def test_polling_recovers_after_the_proxy_drops_a_tunnel(monkeypatch):
    """Regression: a dropped proxy tunnel leaked the only getUpdates connection forever."""
    from telegram import Bot
    from telegram.error import NetworkError, TimedOut

    from ctc.bot import _http_request

    connects = 0

    async def proxy(reader, writer):  # accepts CONNECT, then hangs up without a response
        nonlocal connects
        connects += 1
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await writer.drain()
        await asyncio.sleep(0.1)
        writer.close()

    server = await asyncio.start_server(proxy, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{port}")
    request = _http_request(1)
    bot = Bot(TOKEN, request=_http_request(1), get_updates_request=request)
    async with server:
        await request.initialize()
        errors = []
        for _ in range(6):
            with pytest.raises(NetworkError) as info:
                await asyncio.wait_for(bot.get_updates(timeout=0), 10)
            errors.append(isinstance(info.value, TimedOut))
        await request.shutdown()
    # Without the rebuild: one real attempt, then pool timeouts forever (connects == 1).
    # With it: a pool timeout is always followed by a real attempt through the proxy.
    assert not any(a and b for a, b in zip(errors, errors[1:], strict=False))
    assert connects == 3


# --- access control -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"user": 999},
        {"chat": -100, "chat_type": "group"},
        {"chat": -100, "chat_type": "supergroup"},
        {"user": 999, "key": "edited_message"},
        {"key": "channel_post", "chat_type": "channel"},
    ],
)
async def test_strangers_and_groups_get_no_reply(make_harness, blocking_run, kwargs, caplog):
    harness = await make_harness(run=blocking_run)
    with caplog.at_level(logging.WARNING):
        await harness.say("ping", **kwargs)
        await harness.say("run demo 1", **kwargs)
    assert harness.sent == []
    assert harness.bot.run_handle is None
    assert caplog.text.count("ignored update") == 1  # rate limited
    assert "run demo" not in caplog.text


async def test_owner_gets_replies_and_edits_are_ignored(make_harness, blocking_run):
    harness = await make_harness(run=blocking_run)
    await harness.say("ping")
    await harness.say("/help")
    await harness.say("run demo 1", key="edited_message")
    assert harness.sent[0] == "pong 🟢"
    assert "run <project> <N>" in harness.sent[1]
    assert len(harness.sent) == 2 and harness.bot.run_handle is None


# --- running ------------------------------------------------------------------------------------


async def test_run_end_to_end_with_fake_cli(make_harness, monkeypatch):
    monkeypatch.delenv("FAKE_CLAUDE_SCENARIO_FILE", raising=False)
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "done")
    harness = await make_harness()
    await harness.say("run d 3")
    await harness.finish_run()
    assert harness.sent[0] == "▶️ demo · Task 03 · Sonnet · medium"
    assert harness.sent[1].startswith("✅ demo · Task 03 done — All good.")
    assert harness.bot.current is None
    await harness.say("status")
    assert harness.sent[-1] == "Idle.\nRecent:\ndemo · Task 03 — done"


async def test_second_run_is_busy_and_status_shows_the_run(make_harness, blocking_run):
    harness = await make_harness(run=blocking_run)
    await harness.say("run demo 1")
    await harness.say("run demo 2")  # the handler returned while the run is still going
    await asyncio.sleep(0)
    await harness.say("status")
    assert any(text.startswith("⏳ busy: demo · Task 01") for text in harness.sent)
    assert harness.sent[-1].startswith("Running demo · Task 01 · Sonnet · medium")
    assert "Last tool: Bash(ls)" in harness.sent[-1]
    blocking_run.release.set()
    await harness.finish_run()
    assert [spec.prompt for spec in blocking_run.specs] == ["run task 01"]
    assert harness.bot.current is None


async def test_unknown_project_and_missing_file(make_harness, blocking_run):
    harness = await make_harness(run=blocking_run)
    await harness.say("run nope 1")
    harness.bot.settings.ctc_projects_file.unlink()
    await harness.say("run demo 1")
    assert harness.sent[0] == "Unknown project: nope. Known: demo"
    assert harness.sent[1].startswith("⛔ projects file not found")
    assert harness.bot.current is None


async def test_projects_and_tasks_reload_on_every_command(make_harness, blocking_run):
    harness = await make_harness(run=blocking_run)
    await harness.say("projects")
    await harness.say("tasks d")
    assert harness.sent[0] == "Projects:\ndemo (d) · 3 tasks"
    assert harness.sent[1] == (
        "demo:\n01 · First · Sonnet·medium\n02 · Second · Opus·high\n03 · Third · Sonnet·medium"
    )

    claude_md = harness.bot.settings.ctc_projects_file.parent / "proj" / "CLAUDE.md"
    claude_md.write_text("# no table\n")
    await harness.say("projects")
    await harness.say("tasks demo")
    await harness.say("run demo 1")
    assert "demo (d) · ⚠️ CLAUDE.md has no heading" in harness.sent[2]
    assert harness.sent[3].startswith("⛔ demo: CLAUDE.md has no heading")
    assert harness.sent[4] == harness.sent[3]
    assert harness.bot.run_handle is None


async def test_run_uses_the_rows_model_and_effort(make_harness, blocking_run):
    harness = await make_harness(run=blocking_run)
    await harness.say("run demo 9")
    assert harness.sent[-1] == "⛔ demo has no task 09. Send: tasks demo"
    assert harness.bot.run_handle is None
    await harness.say("run demo 2")
    await asyncio.sleep(0)
    await harness.say("status")
    assert harness.sent[-1].startswith("Running demo · Task 02 · Opus · high")
    blocking_run.release.set()
    await harness.finish_run()
    assert [(s.model, s.effort) for s in blocking_run.specs] == [("opus", "high")]


async def test_crash_and_failed_send_release_the_slot(make_harness):
    async def crash(spec, **kwargs):
        raise RuntimeError("secret detail")

    harness = await make_harness(run=crash)
    await harness.say("run demo 1")
    await harness.finish_run()
    assert harness.sent[-1] == "⛔ demo · Task 01 failed — internal error: RuntimeError"
    assert harness.bot.current is None

    harness.request.fail_sends = True
    await harness.say("run demo 2")
    await harness.finish_run()
    assert harness.bot.current is None


async def test_shutdown_kills_the_claude_process(make_harness, monkeypatch, tmp_path):
    pid_file = tmp_path / "pid"
    wrapper = tmp_path / "hang"
    wrapper.write_text(f"#!/bin/sh\necho $$ > {pid_file}\nexec sleep 60\n")
    wrapper.chmod(0o755)
    harness = await make_harness()
    harness.bot.settings.claude_bin = str(wrapper)
    await harness.say("run demo 1")
    while not (pid_file.exists() and pid_file.read_text().strip()):
        await asyncio.sleep(0.01)
    await asyncio.wait_for(harness.bot.shutdown(), 20)
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)
    assert harness.bot.current is None
    assert "shutting down" in harness.sent[-1]


def test_logging_never_contains_the_token(capsys):
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    try:
        setup_logging(Redactor(TOKEN, OWNER))
        try:
            raise RuntimeError(f"https://api.telegram.org/bot{TOKEN}/getMe")
        except RuntimeError:
            logging.getLogger("ctc.test").exception("failed with %s", TOKEN)
        assert logging.getLogger("httpx").level == logging.WARNING
        err = capsys.readouterr().err
        assert "failed with" in err and TOKEN not in err
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)
