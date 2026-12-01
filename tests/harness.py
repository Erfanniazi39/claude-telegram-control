"""Shared test harness: a real `Application` and worker, a fake HTTP layer and a fake CLI."""

import asyncio
import json
import sys
from pathlib import Path

import pytest
from telegram import Update
from telegram.error import NetworkError
from telegram.request import BaseRequest

from ctc.bot import build_application
from ctc.config import Settings
from ctc.db import DB_FILE, Store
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
        self.markups: dict[int, dict] = {}  # message id → inline keyboard
        self.edits: list[tuple[int, str]] = []  # (message id, new text)
        self.toasts: list[str] = []  # answerCallbackQuery texts
        self.commands: list[dict] = []  # setMyCommands

    @property
    def read_timeout(self):
        return 1

    def _keep_markup(self, message_id: int, markup) -> None:
        """The message's current buttons; none removes them."""
        if markup is None:
            self.markups.pop(message_id, None)
        else:
            self.markups[message_id] = json.loads(markup) if isinstance(markup, str) else markup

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
            self._keep_markup(self.count, params.get("reply_markup"))
            result = {"message_id": self.count, "date": 0, "chat": chat, "text": "x"}
        elif url.endswith("/editMessageText"):
            params = request_data.parameters
            assert params["chat_id"] == OWNER
            self.edits.append((params["message_id"], params["text"]))
            self._keep_markup(params["message_id"], params.get("reply_markup"))
            chat = {"id": OWNER, "type": "private"}
            result = {"message_id": params["message_id"], "date": 0, "chat": chat, "text": "x"}
        elif url.endswith("/editMessageReplyMarkup"):
            params = request_data.parameters
            assert params["chat_id"] == OWNER
            self._keep_markup(params["message_id"], params.get("reply_markup"))
            result = True
        elif url.endswith("/setMyCommands"):
            commands = request_data.parameters["commands"]
            self.commands = json.loads(commands) if isinstance(commands, str) else commands
            result = True
        elif url.endswith("/answerCallbackQuery"):
            self.toasts.append(request_data.parameters.get("text", ""))
            result = True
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

    async def press(
        self, data: str, message_id: int, *, user=OWNER, chat=None, chat_type="private"
    ) -> None:
        """Tap an inline button (a callback query) on message `message_id`."""
        self.update_id += 1
        query = {
            "id": f"cb{self.update_id}",
            "from": {"id": user, "is_bot": False, "first_name": "u"},
            "chat_instance": "ci",
            "data": data,
            "message": {
                "message_id": message_id,
                "date": 0,
                "chat": {"id": chat or user, "type": chat_type},
                "text": "x",
            },
        }
        update = Update.de_json(
            {"update_id": self.update_id, "callback_query": query}, self.app.bot
        )
        await self.app.process_update(update)

    def buttons(self, message_id: int) -> dict[str, str]:
        """{label: callback data} of a message's inline buttons now."""
        rows = self.request.markups.get(message_id, {}).get("inline_keyboard", [])
        return {b["text"]: b["callback_data"] for row in rows for b in row}

    def permission_buttons(self) -> list[int]:
        """Ids of the messages that carry 🔐 buttons."""
        return [
            m
            for m in self.request.markups
            if any(d.startswith("perm:") for d in self.buttons(m).values())
        ]

    async def permission_request(self, timeout: float = 20) -> tuple[int, str, dict[str, str]]:
        """Wait for a 🔐 message with buttons: (message id, text, {button label: data})."""

        async def wait():
            while not self.permission_buttons():
                await asyncio.sleep(0.01)
            message_id = max(self.permission_buttons())
            rows = self.request.markups[message_id]["inline_keyboard"]
            buttons = {b["text"]: b["callback_data"] for row in rows for b in row}
            offset = self.request.count - message_id
            return message_id, self.sent[len(self.sent) - 1 - offset], buttons

        return await asyncio.wait_for(wait(), timeout)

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
        *, start: bool = True, keep_hello: bool = False, clock=None, settings=None, **kwargs
    ) -> Harness:
        fields = {"ctc_data_dir": tmp_path / "data", **(settings or {})}
        settings = Settings(
            _env_file=None,
            telegram_bot_token=TOKEN,
            allowed_user_id=OWNER,
            ctc_projects_file=projects,
            claude_bin=str(wrapper),
            **fields,
        )
        request = FakeRequest()
        if clock is not None:
            kwargs["store"] = Store(settings.ctc_data_dir / DB_FILE, clock=clock)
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
        await bot.stop_timers()
        await bot.worker.stop(15)
        if bot.approvals is not None:
            await bot.approvals.stop()
        await bot.notifier.stop()
        try:
            bot.store.close()
        except Exception:
            pass
