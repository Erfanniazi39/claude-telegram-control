"""Updates go through a real `Application`; only the HTTP layer is faked."""

import asyncio
import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest
from telegram import Update
from telegram.error import NetworkError
from telegram.request import BaseRequest

from ctc.__main__ import setup_logging
from ctc.bot import Command, build_application, parse_command, proxy_from_env
from ctc.config import Settings
from ctc.db import DB_FILE, NewJob, Store
from ctc.notifier import Redactor
from ctc.runner import RunOutcome, TaskResult

FAKE = Path(__file__).with_name("fake_claude.py")
TOKEN = "123456:" + "x" * 35
OWNER = 4242424


class FakeRequest(BaseRequest):
    def __init__(self):
        self.sent: list[str] = []
        self.fail_sends = False
        self.down = False  # Telegram unreachable: every request fails with a network error
        self.count = 0  # message ids stay unique when a test clears `sent`

    @property
    def read_timeout(self):
        return 1

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **kwargs):
        if self.down:
            raise NetworkError("network is unreachable")
        if url.endswith("/getMe"):
            result = {"id": 1, "is_bot": True, "first_name": "ctc", "username": "ctc_bot"}
        elif url.endswith("/sendMessage"):
            if self.fail_sends:
                return 403, b'{"ok": false, "error_code": 403, "description": "Forbidden: no"}'
            params = request_data.parameters
            assert params["chat_id"] == OWNER
            self.sent.append(params["text"])
            chat = {"id": OWNER, "type": "private"}
            self.count += 1
            result = {"message_id": self.count, "date": 0, "chat": chat, "text": "x"}
        else:
            raise AssertionError(f"unexpected request {url.rsplit('/', 1)[-1]}")
        return 200, json.dumps({"ok": True, "result": result}).encode()


class FakeClock:
    """The store's clock: time only moves when a test says so (no real sleeping)."""

    def __init__(self, t: int = 1_796_100_000):  # before the fake CLI's resetsAt 1796112000
        self.t = t

    def __call__(self) -> int:
        return self.t


class Harness:
    def __init__(self, app, bot, request, tmp_path, clock=None):
        self.app, self.bot, self.request = app, bot, request
        self.tmp_path = tmp_path
        self.clock = clock
        self.update_id = 0

    async def advance(self, seconds: float) -> None:
        """Move the fake clock, wake the worker and wait until it has nothing it could start."""
        self.clock.t += seconds
        self.bot.worker.wake()
        await self.settle()

    async def say(
        self, text, *, user=OWNER, chat=None, chat_type="private", key="message", reply_to=None
    ):
        self.update_id += 1
        message = {
            "message_id": self.update_id,
            "date": 0,
            "chat": {"id": chat or user, "type": chat_type},
            "from": {"id": user, "is_bot": False, "first_name": "u"},
            "text": text,
        }
        if reply_to is not None:  # the id FakeRequest gave that bot message
            message["reply_to_message"] = {
                "message_id": reply_to,
                "date": 0,
                "chat": message["chat"],
                "text": "x",
            }
        update = Update.de_json({"update_id": self.update_id, key: message}, self.app.bot)
        await self.app.process_update(update)

    def _idle(self) -> bool:
        worker = self.bot.worker
        return worker.current is None and worker.next_runnable() is None

    async def settle(self, timeout: float = 30):
        """Wait until the worker has nothing it could start (and has sent its messages)."""

        async def wait():
            while True:
                if self._idle():
                    await asyncio.sleep(0.02)  # let a just-woken worker pick its job
                    if self._idle():
                        return
                await asyncio.sleep(0.01)

        await asyncio.wait_for(wait(), timeout)

    async def running(self, *, pid: bool = False, timeout: float = 20):
        """Wait until a job runs. With `pid`: until the fake CLI is really going (process group
        stored and its first tool call seen), so killing it now leaves a started session."""

        async def wait():
            while True:
                job = self.bot.store.running_job()
                current = self.bot.worker.current
                if current is not None and job and (not pid or (job.pid and current.last_tool)):
                    return self.bot.store.job(job.id)
                await asyncio.sleep(0.01)

        return await asyncio.wait_for(wait(), timeout)

    def statuses(self, chain_id: int = 1) -> list[str]:
        return [j.status for j in self.bot.store.chain_jobs(chain_id)]

    def chain_status(self, chain_id: int = 1) -> str:
        return self.bot.store.chain(chain_id).status

    def launches(self) -> list[list[str]]:
        log = self.tmp_path / "fake.log"
        if not log.exists():
            return []
        return [json.loads(line)["argv"] for line in log.read_text().splitlines()]

    def message_id(self, index: int = -1) -> int:
        """The Telegram id of a message in `sent`."""
        return self.request.count - len(self.sent) + 1 + index % len(self.sent)

    @property
    def sent(self):
        return self.request.sent


def arg(argv: list[str], flag: str) -> str | None:
    return argv[argv.index(flag) + 1] if flag in argv else None


async def no_sleep(_seconds):
    pass


@pytest.fixture
async def make_harness(tmp_path, monkeypatch):
    for name in ("FAKE_CLAUDE_SCENARIO_FILE", "FAKE_CLAUDE_SCENARIO_MAP"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "done")
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(tmp_path / "fake.log"))
    monkeypatch.setenv("FAKE_CLAUDE_GATE", str(tmp_path / "gate"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    bots = []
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

    async def make(
        *, start: bool = True, keep_hello: bool = False, clock=None, **kwargs
    ) -> Harness:
        settings = Settings(
            _env_file=None,
            telegram_bot_token=TOKEN,
            allowed_user_id=OWNER,
            ctc_projects_file=projects,
            ctc_data_dir=tmp_path / "data",
            claude_bin=str(wrapper),
        )
        request = FakeRequest()
        if clock is not None:
            kwargs["store"] = Store(tmp_path / "data" / DB_FILE, clock=clock)
        app, bot = build_application(settings, Redactor(TOKEN, OWNER), request=request, **kwargs)
        bot.notifier._sleep = no_sleep  # send retries while Telegram is down
        await app.initialize()
        bots.append(bot)
        harness = Harness(app, bot, request, tmp_path, clock)
        if start:
            await bot.start()
            if not keep_hello:
                request.sent.clear()
        return harness

    yield make
    for bot in bots:
        await bot.worker.stop(15)
        await bot.notifier.stop()
        try:
            bot.store.close()
        except Exception:
            pass


@pytest.fixture
def blocking_run():
    """A runner that waits until the test releases it (or the job is cancelled)."""
    release = asyncio.Event()
    specs = []

    async def run(spec, *, cancel=None, on_event=None, **kwargs):
        specs.append(spec)
        on_event(
            {
                "type": "assistant",
                "message": {
                    "content": [{"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}]
                },
            }
        )
        waiters = [asyncio.ensure_future(release.wait()), asyncio.ensure_future(cancel.wait())]
        await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        for waiter in waiters:
            waiter.cancel()
        if cancel.is_set():
            return RunOutcome(
                kind="cancelled", result=None, reason="cancelled", session_id=spec.session_id
            )
        result = TaskResult(status="DONE", summary="ok")
        return RunOutcome(kind="result", result=result, reason="ok", session_id=spec.session_id)

    run.release, run.specs = release, specs
    return run


# --- parsing ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("answer d 8: yes\nand no", Command("answer", project="d", tasks=(8,), body="yes\nand no")),
        ("/answer d #8 : yes", Command("answer", project="d", tasks=(8,), body="yes")),
        ("Answer d 8 yes", Command("answer", project="d", tasks=(8,), body="yes")),
        ("skip d 8", Command("skip", project="d", tasks=(8,))),
        ("questions", Command("questions")),
        ("ping", Command("ping")),
        ("  Ping ", Command("ping")),
        ("/help@ctc_bot", Command("help")),
        ("/start abc", Command("help")),
        ("STATUS", Command("status")),
        ("run demo 8", Command("run", "demo", (8,))),
        ("/projects", Command("projects")),
        ("tasks demo", Command("tasks", "demo")),
        ("/run Demo 08", Command("run", "Demo", (8,))),
        ("run demo 3-5", Command("run", "demo", (3, 4, 5))),
        ("run demo 3,5,8", Command("run", "demo", (3, 5, 8))),
        ("run demo 1, 2", Command("run", "demo", (1, 2))),
        ("run demo 1-2,7", Command("run", "demo", (1, 2, 7))),
        ("next demo", Command("next", "demo")),
        ("queue", Command("queue")),
        ("/clear", Command("clear")),
        ("stop", Command("stop")),
        ("resume", Command("resume")),
        ("cancel", Command("cancel")),
        ("continue 3", Command("continue", chain=3)),
        ("continue #12", Command("continue", chain=12)),
        ("continue", Command("continue")),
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
        ("queue now", "Unknown"),
        ("run demo", "Usage"),
        ("run demo 0", "Usage"),
        ("run demo 1000", "Usage"),
        ("run demo x", "Usage"),
        ("run demo ١", "Usage"),
        ("run demo 3-1", "Usage"),
        ("run demo 1-", "Usage"),
        ("run demo 1,,2", "Usage"),
        ("run demo 1,1", "twice"),
        ("run demo 1-31", "at most 30"),
        ("next", "Usage"),
        ("next a b", "Usage"),
        ("continue x", "Usage"),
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
    assert harness.bot.store.waiting_jobs() == [] and harness.bot.worker.current is None
    assert caplog.text.count("ignored update") == 1  # rate limited
    assert "run demo" not in caplog.text


async def test_owner_gets_replies_and_edits_are_ignored(make_harness, blocking_run):
    harness = await make_harness(run=blocking_run)
    await harness.say("ping")
    await harness.say("/help")
    await harness.say("run demo 1", key="edited_message")
    assert harness.sent[0] == "pong 🟢"
    assert "run <project> N-M" in harness.sent[1]
    assert len(harness.sent) == 2 and harness.bot.store.waiting_jobs() == []


async def test_startup_says_hello_and_creates_the_database(make_harness, tmp_path):
    harness = await make_harness(keep_hello=True)
    assert harness.sent == ["🟢 CTC online"]
    store = harness.bot.store
    assert store.path == tmp_path / "data" / DB_FILE
    assert store.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


# --- single runs --------------------------------------------------------------------------------


async def test_run_end_to_end_with_fake_cli(make_harness):
    harness = await make_harness()
    await harness.say("run d 3")
    await harness.settle()
    assert harness.sent[0] == "▶️ demo · Task 03 · Sonnet · medium"
    assert harness.sent[1].startswith("✅ demo · Task 03 done — All good.")
    assert "next:" not in harness.sent[1] and "Chain" not in harness.sent[1]
    assert harness.statuses() == ["DONE"] and harness.chain_status() == "DONE"
    await harness.say("status")
    assert harness.sent[-1] == "Idle.\nUsage: 5-hour 20%\nRecent:\ndemo · Task 03 — done"
    job = harness.bot.store.chain_jobs(1)[0]
    assert (job.commit_hash, job.tests, job.session_started) == ("abc1234", "3 passed, 0 failed", 1)


async def test_second_run_waits_in_the_queue(make_harness, blocking_run):
    harness = await make_harness(run=blocking_run)
    await harness.say("run demo 1")
    await harness.running()
    await harness.say("run demo 2")
    assert harness.sent[-1] == "📥 Queued demo · Task 02 (chain 2) — after demo · Task 01"
    await harness.say("status")
    status = harness.sent[-1]
    assert status.startswith("Running demo · Task 01 · Sonnet · medium · ")
    assert "Last tool: Bash(ls)" in status and "Queue: 1 job waiting" in status
    await harness.say("queue")
    assert harness.sent[-1] == (
        "Running: demo · Task 01\nQueue (1):\nchain 2 · demo · Task 02 · Opus · high"
    )
    blocking_run.release.set()
    await harness.settle()
    assert [spec.prompt for spec in blocking_run.specs] == ["run task 01", "run task 02"]
    assert [(s.model, s.effort) for s in blocking_run.specs] == [
        ("sonnet", "medium"),
        ("opus", "high"),
    ]
    await harness.say("queue")
    assert harness.sent[-1] == "Queue is empty."


async def test_unknown_project_missing_task_and_missing_file(make_harness, blocking_run):
    harness = await make_harness(run=blocking_run)
    await harness.say("run nope 1")
    await harness.say("run demo 9")
    await harness.say("run demo 2-4")
    harness.bot.settings.ctc_projects_file.unlink()
    await harness.say("run demo 1")
    assert harness.sent[0] == "Unknown project: nope. Known: demo"
    assert harness.sent[1] == "⛔ demo has no task 09. Send: tasks demo"
    assert harness.sent[2] == "⛔ demo has no task 04. Send: tasks demo"
    assert harness.sent[3].startswith("⛔ projects file not found")
    assert harness.bot.store.waiting_jobs() == [] and harness.bot.store.chain(1) is None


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
    assert harness.bot.store.chain(1) is None


async def test_crash_and_failed_send_dont_stop_the_worker(make_harness):
    async def crash(spec, **kwargs):
        raise RuntimeError("secret detail")

    harness = await make_harness(run=crash)
    await harness.say("run demo 1")
    await harness.settle()
    assert harness.sent[-1] == (
        "⛔ demo · Task 01 failed — internal error: RuntimeError\nSend: continue 1 to re-run it."
    )
    assert harness.statuses() == ["FAILED"]

    harness.request.fail_sends = True
    await harness.say("run demo 2")
    await harness.settle()
    assert harness.statuses(2) == ["FAILED"] and harness.bot.worker.current is None


async def test_project_removed_while_queued_fails_the_job(make_harness, blocking_run):
    harness = await make_harness(run=blocking_run)
    await harness.say("run demo 1")
    await harness.running()
    await harness.say("run demo 2")
    projects = harness.bot.settings.ctc_projects_file
    projects.write_text(projects.read_text().replace("name: demo", "name: other"))
    blocking_run.release.set()
    await harness.settle()
    assert harness.statuses(2) == ["FAILED"]
    assert harness.sent[-1].startswith("⛔ demo · Task 02 could not run — Unknown project: demo")


# --- chains -------------------------------------------------------------------------------------


async def test_chain_of_three_all_done(make_harness):
    harness = await make_harness()
    await harness.say("run demo 1-3")
    await harness.settle()
    assert harness.sent[0] == "📥 Chain 1: demo 01 → 02 → 03 (3 tasks)"
    starts = [t for t in harness.sent if t.startswith("▶️")]
    assert starts == [
        "▶️ demo · Task 01 · Sonnet · medium · chain 1 (1/3)",
        "▶️ demo · Task 02 · Opus · high · chain 1 (2/3)",
        "▶️ demo · Task 03 · Sonnet · medium · chain 1 (3/3)",
    ]
    dones = [t for t in harness.sent if t.startswith("✅")]
    assert len(dones) == 3
    assert dones[0].endswith("next: 02 (Opus · high)")
    assert dones[1].endswith("next: 03 (Sonnet · medium)")
    assert dones[2].endswith("🏁 Chain 1 done: 3/3 tasks.")
    assert harness.statuses() == ["DONE"] * 3 and harness.chain_status() == "DONE"
    launches = harness.launches()
    assert [arg(a, "-p") for a in launches] == ["run task 01", "run task 02", "run task 03"]
    assert [arg(a, "--model") for a in launches] == ["sonnet", "opus", "sonnet"]
    assert all("--session-id" in a for a in launches)
    await harness.say("status")
    assert harness.sent[-1] == (
        "Idle.\nUsage: 5-hour 20%\nRecent:\n"
        "demo · Task 03 — done\ndemo · Task 02 — done\ndemo · Task 01 — done"
    )


async def test_chain_pauses_at_review_and_continue_resumes_it(make_harness, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO_MAP", json.dumps({"task 02": "review"}))
    harness = await make_harness()
    await harness.say("run demo 1-3")
    await harness.settle()
    assert harness.statuses() == ["DONE", "REVIEW", "QUEUED"]
    assert harness.chain_status() == "PAUSED"
    review = harness.sent[-1]
    assert review.startswith("❓ demo · Task 02 needs you:")
    assert "1. Which port?" in review
    assert "Chain 1 paused, 1 more waiting. Send: continue 1 · or clear" in review
    assert len(harness.launches()) == 2  # task 03 did not start

    await harness.say("status")
    assert "Paused: chain 1 at demo · Task 02 (review), 1 waiting — continue 1" in harness.sent[-1]
    await harness.say("queue")
    assert "chain 1 · demo · Task 03 · Sonnet · medium (paused)" in harness.sent[-1]

    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO_MAP", "{}")
    await harness.say("continue 1")
    await harness.settle()
    assert harness.statuses() == ["DONE", "DONE", "DONE"] and harness.chain_status() == "DONE"
    resumed, fresh = harness.launches()[2:]
    review_job = harness.bot.store.chain_jobs(1)[1]
    assert arg(resumed, "--resume") == review_job.session_id
    assert "without answering your questions" in arg(resumed, "-p")
    assert arg(fresh, "-p") == "run task 03" and "--session-id" in fresh


@pytest.mark.parametrize(("scenario", "state"), [("blocked", "BLOCKED"), ("invalid", "FAILED")])
async def test_chain_pauses_on_blocked_and_failed(make_harness, monkeypatch, scenario, state):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO_MAP", json.dumps({"task 01": scenario}))
    harness = await make_harness()
    await harness.say("run demo 1,3")
    await harness.settle()
    assert harness.statuses() == [state, "QUEUED"] and harness.chain_status() == "PAUSED"
    assert harness.sent[-1].startswith("⛔ demo · Task 01")
    assert "Chain 1 paused, 1 more waiting. Send: continue 1 · or clear" in harness.sent[-1]

    await harness.say("clear")
    assert harness.sent[-1] == "🧹 Cleared 1 waiting job (1 chain closed)."
    assert harness.statuses() == [state, "CANCELLED"] and harness.chain_status() == "CANCELLED"
    await harness.say("continue 1")
    assert harness.sent[-1] == "Chain 1 is cancelled, not paused."


# --- retries and usage limits (task 08) ---------------------------------------------------------

RESET = 1796112000  # resetsAt of the fake CLI's rejected rate-limit event


def count(harness: Harness, prefix: str) -> int:
    return sum(t.startswith(prefix) for t in harness.sent)


def stub_run(*outcomes):
    """A runner returning these outcome kinds in turn (then DONE), recording each spec."""
    specs = []

    async def run(spec, **kwargs):
        specs.append(spec)
        kind = outcomes[len(specs) - 1] if len(specs) <= len(outcomes) else "result"
        if kind == "result":
            result = TaskResult(status="DONE", summary="ok")
            return RunOutcome(kind="result", result=result, reason="ok", session_id="s")
        reason = "timeout after 90 min" if kind == "timeout" else "API Error: boom"
        return RunOutcome(kind=kind, result=None, reason=reason, session_id=spec.session_id)

    run.specs = specs
    return run


async def test_transient_error_retries_with_backoff_and_resumes_the_session(
    make_harness, monkeypatch
):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "transient")
    harness = await make_harness(clock=FakeClock())
    start = harness.clock.t
    await harness.say("run demo 1-2")
    await harness.settle()
    assert harness.statuses() == ["RETRY_WAIT", "QUEUED"] and harness.chain_status() == "ACTIVE"
    job = harness.bot.store.chain_jobs(1)[0]
    assert (job.attempts, job.not_before) == (1, start + 120)
    assert harness.sent[-1].startswith(
        "⏳ demo · Task 01 — transient error: API Error: Connection refused (ECONNREFUSED)."
        " Retrying at "
    )
    assert "(1/3)" in harness.sent[-1]
    await harness.say("status")
    assert "⏳ demo · Task 01 retries at" in harness.sent[-1]
    await harness.say("queue")
    assert "demo · Task 01 · Sonnet · medium (retry at" in harness.sent[-1]

    await harness.advance(119)
    assert len(harness.launches()) == 1  # not due yet
    await harness.advance(1)  # second try fails too: silent, next wait is 10 min
    assert len(harness.launches()) == 2
    assert harness.bot.store.chain_jobs(1)[0].not_before == start + 120 + 600
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "done")
    await harness.advance(600)
    assert harness.statuses() == ["DONE", "DONE"] and harness.chain_status() == "DONE"
    launches = harness.launches()
    assert "--session-id" in launches[0] and arg(launches[0], "-p") == "run task 01"
    for retry in launches[1:3]:
        assert arg(retry, "--resume") == job.session_id
        assert "interrupted (transient error: API Error: Connection refused" in arg(retry, "-p")
        assert "check git status" in arg(retry, "-p")
    assert count(harness, "⏳") == 1  # one message per series of retries
    assert count(harness, "▶️ demo · Task 01") == 1  # retries launch silently


async def test_transient_errors_give_up_after_three_retries(make_harness, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "overloaded")
    harness = await make_harness(clock=FakeClock())
    await harness.say("run demo 1")
    await harness.settle()
    for delay in (120, 600, 1800):
        assert harness.statuses() == ["RETRY_WAIT"]
        await harness.advance(delay)
    assert harness.statuses() == ["FAILED"] and len(harness.launches()) == 4
    assert harness.sent[-1].startswith(
        "⛔ demo · Task 01 failed — transient error, gave up after 3 retries: API Error: Overloaded"
    )
    assert "Send: continue 1 to re-run it." in harness.sent[-1]
    assert count(harness, "⏳") == 1


async def test_retry_without_a_started_session_reruns_the_task(make_harness):
    run = stub_run("transient")
    harness = await make_harness(clock=FakeClock(), run=run)
    await harness.say("run demo 1")
    await harness.settle()
    await harness.advance(120)
    assert harness.statuses() == ["DONE"]
    first, retry = run.specs
    assert not retry.resume and retry.prompt == "run task 01"


async def test_a_killed_claude_is_retried(make_harness, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "killed")
    harness = await make_harness(clock=FakeClock())
    await harness.say("run demo 1")
    await harness.settle()
    assert harness.statuses() == ["RETRY_WAIT"]
    assert "claude was killed (exit -9)" in harness.sent[-1]


@pytest.mark.parametrize("scenario", ["max_turns", "unknown_model", "bad_flag", "invalid", "auth"])
async def test_task_and_config_errors_are_not_retried(make_harness, monkeypatch, scenario):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", scenario)
    harness = await make_harness(clock=FakeClock())
    await harness.say("run demo 1")
    await harness.settle()
    await harness.advance(3600)
    assert harness.statuses() == ["FAILED"] and len(harness.launches()) == 1
    assert count(harness, "⏳") == 0 and harness.sent[-1].startswith("⛔")


async def test_a_timeout_is_retried_once_then_fails(make_harness):
    harness = await make_harness(clock=FakeClock(), run=stub_run("timeout", "timeout"))
    await harness.say("run demo 1")
    await harness.settle()
    assert harness.statuses() == ["RETRY_WAIT"]
    assert harness.sent[-1].startswith("⏳ demo · Task 01 — timeout: timeout after 90 min.")
    await harness.advance(120)
    assert harness.statuses() == ["FAILED"]
    assert harness.sent[-1].startswith(
        "⛔ demo · Task 01 failed — timeout after 90 min, again after a retry"
    )


async def test_a_retry_wait_holds_back_other_chains(make_harness, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "transient")
    harness = await make_harness(clock=FakeClock())
    await harness.say("run demo 1")
    await harness.settle()
    await harness.say("run demo 2")
    assert harness.sent[-1].startswith(
        "📥 Queued demo · Task 02 (chain 2) — after demo · Task 01, which retries at"
    )
    await harness.settle()
    assert len(harness.launches()) == 1 and harness.statuses(2) == ["QUEUED"]
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "done")
    await harness.advance(120)
    assert harness.statuses(1) == ["DONE"] and harness.statuses(2) == ["DONE"]


async def test_cancel_while_waiting_to_retry(make_harness, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "transient")
    harness = await make_harness(clock=FakeClock())
    await harness.say("run demo 1-2")
    await harness.settle()
    await harness.say("cancel")
    assert harness.sent[-1] == (
        "⛔ demo · Task 01 cancelled (it was waiting to retry).\n"
        "Chain 1 paused, 1 more waiting. Send: continue 1 · or clear"
    )
    assert harness.statuses() == ["CANCELLED", "QUEUED"] and harness.chain_status() == "PAUSED"
    await harness.advance(3600)
    assert len(harness.launches()) == 1


async def test_usage_limit_pauses_the_whole_queue_until_the_reset(make_harness, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "usage_limit")
    harness = await make_harness(clock=FakeClock())
    await harness.say("run demo 1")
    await harness.settle()
    job = harness.bot.store.chain_jobs(1)[0]
    assert (job.status, job.not_before, job.attempts) == ("LIMIT_WAIT", RESET + 120, 0)
    assert harness.sent[-1].startswith("⏸️ Usage limit — resuming at ")
    assert "demo · Task 01 waits; nothing else starts until then." in harness.sent[-1]
    assert harness.bot.worker.limit_pause["until"] == RESET + 120
    await harness.say("run demo 3")  # a new chain waits too
    assert harness.sent[-1].startswith(
        "📥 Queued demo · Task 03 (chain 2) — usage limit, the queue resumes at"
    )
    await harness.say("status")
    assert "⏸️ Usage limit — resuming at" in harness.sent[-1]
    assert "⏸️ demo · Task 01 waits for the usage limit" in harness.sent[-1]
    await harness.advance(RESET - harness.clock.t)  # the reset itself: still inside the margin
    assert len(harness.launches()) == 1

    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "done")
    await harness.advance(120)
    assert harness.statuses(1) == ["DONE"] and harness.statuses(2) == ["DONE"]
    resumed = harness.launches()[1]
    assert arg(resumed, "--resume") == job.session_id
    assert "interrupted (usage limit)" in arg(resumed, "-p")
    assert arg(harness.launches()[2], "-p") == "run task 03"  # after the waiting job
    assert count(harness, "⏸️ Usage limit") == 1


async def test_usage_limit_with_unknown_reset_probes_every_30_minutes_quietly(
    make_harness, monkeypatch
):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "usage_limit_unknown")
    harness = await make_harness(clock=FakeClock())
    start = harness.clock.t
    await harness.say("run demo 1")
    await harness.settle()
    assert harness.bot.store.chain_jobs(1)[0].not_before == start + 1800
    assert (
        harness.sent[-1].startswith("⏸️ Usage limit — reset time unknown, checking at ")
        and "every 30 min" in harness.sent[-1]
    )
    await harness.advance(1800)  # the probe = the job itself; still limited
    assert len(harness.launches()) == 2
    assert harness.bot.store.chain_jobs(1)[0].not_before == start + 3600
    assert count(harness, "⏸️") == 1  # no message per probe
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "done")
    await harness.advance(1800)
    assert harness.statuses() == ["DONE"]


async def test_resume_lifts_the_usage_limit_pause(make_harness, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "usage_limit")
    harness = await make_harness(clock=FakeClock())
    await harness.say("run demo 1")
    await harness.settle()
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "done")
    await harness.say("resume")
    assert harness.sent[-1] == "🟢 Usage-limit pause lifted — trying again now."
    await harness.settle()
    assert harness.statuses() == ["DONE"]
    await harness.say("resume")
    assert harness.sent[-1] == "Not held."


async def test_a_stored_rejected_window_stops_a_new_job_before_it_starts(make_harness):
    harness = await make_harness(clock=FakeClock())
    window = {"status": "rejected", "resetsAt": harness.clock.t + 600, "utilization": 1.0}
    harness.bot.store.set_kv("rate_limit", {"five_hour": window})
    await harness.say("run demo 1")
    await harness.settle()
    assert harness.launches() == []
    assert harness.sent[-1].startswith("⏸️ Usage limit — resuming at ")
    assert "nothing was started" in harness.sent[-1]
    await harness.advance(720)
    assert harness.statuses() == ["DONE"]


async def test_usage_warning_is_sent_once_per_reset_period(make_harness, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "usage_warning")
    harness = await make_harness()
    await harness.say("run demo 1")
    await harness.settle()
    await harness.say("run demo 2")
    await harness.settle()
    await asyncio.sleep(0.05)  # the warning is sent from a background task
    warnings = [t for t in harness.sent if t.startswith("⚠️ Usage")]
    assert len(warnings) == 1
    assert warnings[0].startswith("⚠️ Usage: 7-day window at 80%, resets ")
    await harness.say("status")
    assert "Usage: 5-hour 20% · 7-day 80%" in harness.sent[-1]


@pytest.mark.parametrize(
    ("scenario", "line", "wait"),
    [
        ("transient", "⏳ demo · Task 01 retries at", 120),
        ("usage_limit", "⏸️ Usage limit — resuming at", RESET + 120 - FakeClock().t),
    ],
)
async def test_waiting_jobs_survive_a_restart(make_harness, monkeypatch, scenario, line, wait):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", scenario)
    clock = FakeClock()
    first = await make_harness(clock=clock)
    await first.say("run demo 1")
    await first.settle()
    await first.bot.shutdown()
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "done")
    second = await make_harness(clock=clock, keep_hello=True)
    assert line in second.sent[0]
    await second.settle()
    assert len(second.launches()) == 1
    await second.advance(wait)
    assert second.statuses() == ["DONE"]


# --- Telegram unreachable (task 08) -------------------------------------------------------------


async def test_messages_wait_in_the_outbox_while_telegram_is_down(make_harness):
    harness = await make_harness(clock=FakeClock())
    harness.request.down = True
    await harness.say("run demo 1-2")
    await harness.settle()
    assert harness.statuses() == ["DONE", "DONE"]  # the work goes on
    assert harness.sent == [] and harness.bot.notifier.pending == 5
    harness.request.down = False
    harness.clock.t += 300
    await harness.say("ping")  # an update arrived: Telegram is back, the outbox goes first
    bodies = [t.split(": ", 1)[1] for t in harness.sent[:5]]
    heads = ["📥 Chain 1", "▶️ demo · Task 01", "✅ demo · Task 01", "▶️ demo · Task 02", "✅ demo"]
    assert [b.startswith(h) for b, h in zip(bodies, heads, strict=True)] == [True] * 5
    assert all(t.startswith("🕓 from ") for t in harness.sent[:5])
    assert harness.sent[5] == "pong 🟢" and harness.bot.notifier.pending == 0


async def test_the_outbox_survives_a_restart_and_a_late_question_can_be_answered(
    make_harness, monkeypatch
):
    scenarios(monkeypatch, {"task 01": "review"})
    first = await make_harness()
    first.request.down = True
    await first.say("run demo 1")
    await first.settle()
    assert first.statuses() == ["REVIEW"] and first.bot.notifier.pending == 2
    await first.bot.shutdown()

    scenarios(monkeypatch, {})
    second = await make_harness(keep_hello=True)
    assert second.sent == []  # the hello waits behind the old messages; no second ❓
    assert await second.bot.notifier.flush()
    assert [t.splitlines()[0][:22] for t in second.sent] == [
        "▶️ demo · Task 01 · So",
        "❓ demo · Task 01 needs",
        "🟢 CTC online",
    ]
    await second.say("all: ok", reply_to=second.message_id(1))
    await second.settle()
    assert second.statuses() == ["DONE"]
    assert "→ ok" in arg(second.launches()[-1], "-p")


async def test_the_flusher_retries_in_the_background(make_harness):
    harness = await make_harness()
    harness.bot.notifier._retry_s = 0.05
    harness.request.down = True
    await harness.say("ping")
    assert harness.bot.notifier.pending == 1
    harness.request.down = False
    for _ in range(200):
        if harness.sent:
            break
        await asyncio.sleep(0.01)
    assert harness.sent == ["pong 🟢"]


# --- stop, resume, cancel, clear ----------------------------------------------------------------


async def test_stop_lets_the_current_job_finish_then_holds(make_harness, monkeypatch, tmp_path):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "gate")
    harness = await make_harness()
    await harness.say("run demo 1-2")
    await harness.running()
    await harness.say("stop")
    assert harness.sent[-1] == (
        "⏸️ Holding: demo · Task 01 finishes, then nothing new starts. Send resume to go on."
    )
    await harness.say("stop")
    assert harness.sent[-1] == "Already held (stop). Send resume to release."
    (tmp_path / "gate").touch()
    await harness.settle()
    assert harness.statuses() == ["DONE", "QUEUED"] and harness.bot.worker.current is None
    await harness.say("status")
    assert "⏸️ Held: stop — send resume" in harness.sent[-1]
    assert "Queue: 1 job waiting" in harness.sent[-1]
    await harness.say("resume")
    assert harness.sent[-1] == "🟢 Released — 1 job waiting."
    await harness.settle()
    assert harness.statuses() == ["DONE", "DONE"]
    await harness.say("resume")
    assert harness.sent[-1] == "Not held."


async def test_hold_survives_a_restart(make_harness):
    first = await make_harness()
    await first.say("stop")
    await first.bot.shutdown()
    second = await make_harness(keep_hello=True)
    assert second.sent[0] == "🟢 CTC online\n⏸️ Queue held: stop. Send resume when ready."


async def test_cancel_kills_the_current_job_and_pauses_the_chain(make_harness, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "hang")
    harness = await make_harness()
    await harness.say("cancel")
    assert harness.sent[-1] == "Nothing is running."
    await harness.say("run demo 1-2")
    job = await harness.running(pid=True)
    await harness.say("cancel")
    assert harness.sent[-1] == "Cancelling demo · Task 01…"
    await harness.settle()
    with pytest.raises(ProcessLookupError):
        os.killpg(job.pid, 0)
    assert harness.statuses() == ["CANCELLED", "QUEUED"] and harness.chain_status() == "PAUSED"
    assert harness.sent[-1].startswith("⛔ demo · Task 01 cancelled")
    assert "Chain 1 paused, 1 more waiting. Send: continue 1 · or clear" in harness.sent[-1]
    await harness.say("status")
    assert "Paused: chain 1 at demo · Task 01 (cancelled), 1 waiting" in harness.sent[-1]

    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "done")
    await harness.say("continue")  # the only paused chain
    await harness.settle()
    assert harness.statuses() == ["CANCELLED", "DONE"] and harness.chain_status() == "DONE"


async def test_clear_keeps_the_running_job_but_drops_the_rest(make_harness, blocking_run):
    harness = await make_harness(run=blocking_run)
    await harness.say("run demo 1-3")
    await harness.running()
    await harness.say("run demo 3")
    await harness.say("clear")
    assert harness.sent[-1] == (
        "🧹 Cleared 3 waiting jobs (2 chains closed).\n"
        "demo · Task 01 keeps running; send cancel to stop it."
    )
    blocking_run.release.set()
    await harness.settle()
    assert harness.statuses(1) == ["DONE", "CANCELLED", "CANCELLED"]
    assert harness.statuses(2) == ["CANCELLED"]
    assert len(blocking_run.specs) == 1
    assert "next:" not in harness.sent[-1]


# --- next ---------------------------------------------------------------------------------------


async def test_next_runs_the_task_after_the_last_done_one(make_harness, monkeypatch):
    harness = await make_harness()
    await harness.say("next demo")
    assert harness.sent[-1].startswith("⛔ CTC hasn't run any task of demo yet")
    await harness.say("run demo 2")
    await harness.settle()
    await harness.say("next d")
    await harness.settle()
    assert [arg(a, "-p") for a in harness.launches()] == ["run task 02", "run task 03"]
    await harness.say("next demo")
    assert harness.sent[-1] == "✅ demo: every task after the last finished one is done."

    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "review")
    harness.bot.store.conn.execute("UPDATE jobs SET status = 'FAILED' WHERE task_no = '03'")
    await harness.say("next demo")  # 03 failed last time → run it again
    await harness.settle()
    assert arg(harness.launches()[-1], "-p") == "run task 03"
    await harness.say("next demo")
    assert harness.sent[-1] == "⏳ demo · Task 03 is already review (chain 3). Send: continue 3"


# --- trust warning ------------------------------------------------------------------------------


@pytest.mark.parametrize("trusted", [False, True])
async def test_untrusted_folder_with_an_allowlist_gets_a_warning(
    make_harness, blocking_run, tmp_path, trusted
):
    project = tmp_path / "proj"
    (project / ".claude").mkdir()
    (project / ".claude" / "settings.json").write_text(
        json.dumps({"permissions": {"allow": ["Bash(git add:*)"]}})
    )
    config = tmp_path / "claude-config"
    config.mkdir()
    folders = {str(project): {"hasTrustDialogAccepted": trusted}}
    (config / ".claude.json").write_text(json.dumps({"projects": folders}))
    harness = await make_harness(run=blocking_run)
    await harness.say("run demo 1")
    await harness.running()
    warned = [t for t in harness.sent if "hasn't trusted" in t]
    assert len(warned) == (0 if trusted else 1)
    blocking_run.release.set()
    await harness.settle()


# --- questions and answers ----------------------------------------------------------------------


def scenarios(monkeypatch, mapping: dict[str, str]) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO_MAP", json.dumps(mapping))


async def to_review(make_harness, monkeypatch, **kwargs) -> Harness:
    """A chain of three whose task 02 ends REVIEW with two questions."""
    scenarios(monkeypatch, {"task 02": "review"})
    harness = await make_harness(**kwargs)
    await harness.say("run demo 1-3")
    await harness.settle()
    scenarios(monkeypatch, {})
    return harness


def review_job(harness: Harness):
    return harness.bot.store.chain_jobs(1)[1]


async def test_review_answer_done_and_the_chain_continues(make_harness, monkeypatch):
    harness = await to_review(make_harness, monkeypatch)
    question = harness.sent[-1]
    assert question.startswith("❓ demo · Task 02 needs you:\nNeed input.\n1. Which port?")
    assert "Reply to this message, or send: answer demo 2: <text>" in question

    await harness.say("answer d 2: 1. 8080\n2. yes, keep it\nfor one release")
    await harness.settle()
    assert harness.statuses() == ["DONE"] * 3 and harness.chain_status() == "DONE"
    resumed = harness.launches()[2]
    assert arg(resumed, "--resume") == review_job(harness).session_id
    prompt = arg(resumed, "-p")
    assert "1. Which port?\n   → 8080" in prompt
    assert "2. Keep the old API?\n   → yes, keep it\n     for one release" in prompt
    assert "Continue the task per CLAUDE.md" in prompt
    assert harness.bot.store.pending_answers(review_job(harness).id) == {}


async def test_plain_text_while_a_question_waits_gets_a_hint(make_harness, monkeypatch):
    harness = await to_review(make_harness, monkeypatch)
    await harness.say("purple")
    assert harness.sent[-1].endswith("or send: answer demo 2: <text>")
    assert harness.statuses()[1] == "REVIEW"
    await harness.say("skip demo 2")
    await harness.settle()
    await harness.say("purple")
    assert harness.sent[-1] == "Unknown command. Send help."


async def test_partial_answers_wait_for_the_rest(make_harness, monkeypatch):
    harness = await to_review(make_harness, monkeypatch)
    await harness.say("answer demo 2: no idea")
    assert "Number your answers" in harness.sent[-1]
    await harness.say("answer demo 2: 2. no")
    assert harness.sent[-1] == "📝 Saved for demo · Task 02. Still needed: 1"
    assert harness.statuses()[1] == "REVIEW"
    await harness.say("answer demo 2: 8080")  # the only one left
    await harness.settle()
    assert harness.statuses() == ["DONE"] * 3
    assert "→ 8080" in arg(harness.launches()[2], "-p")


async def test_reply_to_the_question_message_is_an_answer(make_harness, monkeypatch):
    harness = await to_review(make_harness, monkeypatch)
    asked = harness.message_id()
    await harness.say("all: status", reply_to=asked)  # a reply is never a command
    await harness.settle()
    assert harness.statuses() == ["DONE"] * 3
    assert "→ status" in arg(harness.launches()[2], "-p")
    await harness.say("all: again", reply_to=asked)
    assert "question round of demo · Task 02 is closed" in harness.sent[-1]
    await harness.say("ping", reply_to=9999)  # replies to other messages stay commands
    assert harness.sent[-1] == "pong 🟢"


async def test_an_old_question_message_cannot_answer_a_new_round(make_harness, monkeypatch):
    harness = await to_review(make_harness, monkeypatch)
    old = harness.message_id()
    scenarios(monkeypatch, {"task 02": "review"})  # it asks again
    await harness.say("all: first", reply_to=old)
    await harness.settle()
    assert review_job(harness).status == "REVIEW" and review_job(harness).review_round == 2
    await harness.say("all: stale", reply_to=old)
    assert "closed, so nothing was saved" in harness.sent[-1]
    assert harness.bot.store.pending_answers(review_job(harness).id) == {}


async def test_lost_session_starts_fresh_with_the_answers_and_says_so(make_harness, monkeypatch):
    harness = await to_review(make_harness, monkeypatch)
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "no_conversation")
    await harness.say("answer demo 2: all: yes")
    await harness.settle()
    assert harness.statuses() == ["DONE"] * 3
    failed, fresh = harness.launches()[2:4]
    assert "--resume" in failed and "--session-id" in fresh
    prompt = arg(fresh, "-p")
    assert prompt.startswith("run task 02\n") and "1. Which port?" in prompt and "→ yes" in prompt
    assert any(t.startswith("⚠️ demo · Task 02: the old session was gone") for t in harness.sent)


async def test_answers_survive_a_usage_limit_and_continue(make_harness, monkeypatch):
    harness = await to_review(make_harness, monkeypatch, clock=FakeClock())
    scenarios(monkeypatch, {"task 02": "usage_limit"})
    await harness.say("answer demo 2: all: use 8080")
    await harness.settle()
    assert harness.statuses()[1] == "LIMIT_WAIT"
    scenarios(monkeypatch, {})
    await harness.advance(1796112120 - harness.clock.t)
    assert harness.statuses() == ["DONE"] * 3
    assert "→ use 8080" in arg(harness.launches()[3], "-p")


async def test_answer_while_held_waits_for_resume(make_harness, monkeypatch):
    harness = await to_review(make_harness, monkeypatch)
    await harness.say("stop")
    await harness.say("answer demo 2: all: ok")
    assert "resumes after you send resume" in harness.sent[-1]
    await harness.settle()
    assert harness.statuses() == ["DONE", "QUEUED", "QUEUED"] and len(harness.launches()) == 2
    await harness.say("resume")
    await harness.settle()
    assert harness.statuses() == ["DONE"] * 3


async def test_questions_lists_oldest_first_and_each_can_be_replied_to(make_harness, monkeypatch):
    scenarios(monkeypatch, {"task 01": "review", "task 03": "review"})
    harness = await make_harness()
    await harness.say("questions")
    assert harness.sent[-1] == "No questions are waiting."
    await harness.say("run demo 3")
    await harness.say("run demo 1")
    await harness.settle()
    harness.sent.clear()
    await harness.say("questions")
    assert [t.splitlines()[0] for t in harness.sent] == [
        "❓ demo · Task 03 needs you:",
        "❓ demo · Task 01 needs you:",
    ]
    scenarios(monkeypatch, {})
    await harness.say("all: ok", reply_to=harness.message_id(0))
    await harness.settle()
    assert harness.statuses(1) == ["DONE"] and harness.statuses(2) == ["REVIEW"]


async def test_a_question_that_never_arrived_is_sent_after_a_restart(make_harness, monkeypatch):
    scenarios(monkeypatch, {"task 01": "review"})
    first = await make_harness()
    first.request.fail_sends = True
    await first.say("run demo 1")
    await first.settle()
    await first.bot.shutdown()
    second = await make_harness(keep_hello=True)
    assert second.sent[1].startswith("❓ demo · Task 01 needs you:")
    assert second.bot.store.questions_sent(second.bot.store.chain_jobs(1)[0])


async def test_a_cleared_chain_cannot_be_answered(make_harness, monkeypatch):
    harness = await to_review(make_harness, monkeypatch)
    asked = harness.message_id()
    await harness.say("clear")
    await harness.say("answer demo 2: all: ok")
    assert "was cleared" in harness.sent[-1] and "run demo 2" in harness.sent[-1]
    await harness.say("all: ok", reply_to=asked)
    assert "was cleared" in harness.sent[-1]
    await harness.say("questions")
    assert harness.sent[-1] == "No questions are waiting."
    await harness.say("skip demo 2")
    assert "nothing to skip" in harness.sent[-1]


async def test_skip_leaves_the_task_and_continues_the_chain(make_harness, monkeypatch):
    harness = await to_review(make_harness, monkeypatch)
    await harness.say("skip d 2")
    assert harness.sent[-1] == "⏭️ Skipped demo · Task 02. Chain 1 goes on with demo · Task 03."
    await harness.settle()
    assert harness.statuses() == ["DONE", "CANCELLED", "DONE"] and harness.chain_status() == "DONE"
    assert arg(harness.launches()[-1], "-p") == "run task 03"
    await harness.say("status")
    assert "demo · Task 02 — skipped" in harness.sent[-1]
    await harness.say("answer demo 2: late")
    assert "isn't waiting for an answer" in harness.sent[-1]


async def test_skip_of_the_last_blocked_task_finishes_the_chain(make_harness, monkeypatch):
    scenarios(monkeypatch, {"task 01": "blocked"})
    harness = await make_harness()
    await harness.say("run demo 1")
    await harness.settle()
    await harness.say("skip demo 1")
    assert harness.sent[-1] == "⏭️ Skipped demo · Task 01. Chain 1 is finished."
    assert harness.chain_status() == "DONE"


# --- restart recovery ---------------------------------------------------------------------------


async def test_restart_resumes_an_interrupted_job_automatically(make_harness, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "hang")
    first = await make_harness()
    await first.say("run demo 1-2")
    job = await first.running(pid=True)
    await asyncio.wait_for(first.bot.shutdown(), 30)
    assert "It resumes automatically after the restart." in first.sent[-1]
    with pytest.raises(ProcessLookupError):
        os.killpg(job.pid, 0)
    # A crash leaves the same state as this shutdown: the job is still RUNNING in the database.
    check = Store(first.tmp_path / "data" / DB_FILE)
    assert check.running_job().id == job.id
    check.close()

    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "done")
    second = await make_harness(keep_hello=True)
    assert second.sent[0] == (
        "🟢 CTC online — 1 interrupted job recovered, 1 queued\n"
        "🔁 demo · Task 01 was interrupted by the restart and resumes now."
    )
    await second.settle()
    assert second.statuses() == ["DONE", "DONE"] and second.chain_status() == "DONE"
    resumed = second.launches()[1]
    assert arg(resumed, "--resume") == job.session_id
    assert "was interrupted (bot restarted)" in arg(resumed, "-p")
    starts = [t for t in second.sent if t.startswith("▶️")]
    assert starts == ["▶️ demo · Task 02 · Opus · high · chain 1 (2/2)"]  # no ▶️ for the resume


def running_in_db(tmp_path, *, started=True, restarts=0):
    """A job left RUNNING by a crash, written straight into the database."""
    store = Store(tmp_path / "data" / DB_FILE)
    _, (job,) = store.add_chain("demo", "run demo 1", [NewJob(1, "First", "sonnet", "medium")])
    store.start_job(job.id)
    if started:
        store.mark_session_started(job.id)
    store.conn.execute("UPDATE jobs SET restarts = ? WHERE id = ?", (restarts, job.id))
    store.close()
    return job


async def test_restart_with_a_dirty_tree_asks_to_finish_or_clean_up(make_harness, tmp_path):
    project = tmp_path / "proj"
    (project / ".git").rmdir()
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    (project / "half_done.py").write_text("x = 1\n")
    job = running_in_db(tmp_path)
    harness = await make_harness(keep_hello=True)
    assert harness.sent[0] == (
        "🟢 CTC online — 1 interrupted job recovered\n"
        "🔁 demo · Task 01 was interrupted by the restart and resumes now. Its project has"
        " uncommitted changes, so it will check git status and finish or clean up."
    )
    await harness.settle()
    (launch,) = harness.launches()
    assert arg(launch, "--resume") == job.session_id
    assert "uncommitted changes" in arg(launch, "-p") and "clean up" in arg(launch, "-p")
    assert harness.statuses() == ["DONE"]


async def test_three_restarts_in_a_row_stop_the_job(make_harness, tmp_path):
    running_in_db(tmp_path, restarts=2)
    harness = await make_harness(keep_hello=True)
    assert harness.sent[0] == (
        "🟢 CTC online — 1 interrupted job recovered\n"
        "⛔ demo · Task 01 was interrupted by 3 restarts in a row, so it stopped."
        " Send: continue 1 · or skip demo 1"
    )
    await harness.settle()
    assert harness.statuses() == ["FAILED"] and harness.launches() == []


async def test_restart_while_held_resumes_after_resume(make_harness, tmp_path):
    first = await make_harness()
    await first.say("stop")
    await first.bot.shutdown()
    running_in_db(tmp_path)
    second = await make_harness(keep_hello=True)
    assert "resumes when the queue runs again" in second.sent[0]
    await second.settle()
    assert second.launches() == []
    await second.say("resume")
    await second.settle()
    assert second.statuses() == ["DONE"]


async def test_restart_kills_a_leftover_claude_process(make_harness, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "hang")
    leftover = subprocess.Popen(
        [str(tmp_path / "claude"), "-p", "run task 01"],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    store = Store(tmp_path / "data" / DB_FILE)
    _, (job,) = store.add_chain("demo", "run demo 1", [NewJob(1, "First", "sonnet", "medium")])
    store.start_job(job.id)
    store.set_pid(job.id, leftover.pid)
    store.close()
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "done")
    try:
        harness = await make_harness(keep_hello=True)
        assert leftover.wait(timeout=10) is not None
        assert harness.sent[0].startswith("🟢 CTC online — 1 interrupted job recovered\n🔁")
        await harness.settle()
        assert harness.statuses() == ["DONE"]
    finally:
        if leftover.poll() is None:
            leftover.kill()


async def test_shutdown_kills_the_claude_process(make_harness, tmp_path):
    pid_file = tmp_path / "pid"
    wrapper = tmp_path / "hang"
    wrapper.write_text(f"#!/bin/sh\necho $$ > {pid_file}\nexec sleep 60\n")
    wrapper.chmod(0o755)
    harness = await make_harness()
    harness.bot.worker._claude_bin = str(wrapper)
    await harness.say("run demo 1")
    while not (pid_file.exists() and pid_file.read_text().strip()):
        await asyncio.sleep(0.01)
    await asyncio.wait_for(harness.bot.shutdown(), 20)
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)
    assert harness.bot.worker.current is None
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
