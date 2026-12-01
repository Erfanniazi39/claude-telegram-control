"""Permission requests on the phone: the socket, the buttons, the timeout (task 10)."""

import asyncio
import json
import stat
from pathlib import Path

import pytest
from harness import OWNER

from ctc.approvals import Approvals

# --- unit: Approvals with a fake notifier -------------------------------------------------------


class FakeNotifier:
    def __init__(self, reachable: bool = True):
        self.reachable = reachable
        self.buttons: list[tuple[int, str, list]] = []
        self.edits: list[tuple[int, str]] = []
        self.sent = asyncio.Event()

    async def send_buttons(self, text, rows):
        if not self.reachable:
            return None
        message_id = 100 + len(self.buttons)
        self.buttons.append((message_id, text, rows))
        self.sent.set()
        return message_id

    async def edit(self, message_id, text):
        self.edits.append((message_id, text))
        return True


@pytest.fixture
async def approvals(short_dir, tmp_path):
    made = []

    async def make(timeout_s: float = 30, reachable: bool = True, protected=()):
        notifier = FakeNotifier(reachable)
        appr = Approvals(
            short_dir / "permission.sock",
            notifier,  # type: ignore[arg-type]
            timeout_s=timeout_s,
            protected=list(protected),
            python="/usr/bin/python3",
        )
        assert await appr.start() is None
        made.append(appr)
        return appr, notifier

    yield make
    for appr in made:
        await appr.stop()


async def ask(appr: Approvals, token: str, tool_name="Bash", inp=None, *, keep=False):
    """Send one request like the permission tool does. With `keep`: return the open connection
    instead of waiting for the answer."""
    reader, writer = await asyncio.open_unix_connection(str(appr.socket_path))
    request = {
        "v": 1,
        "token": token,
        "tool_name": tool_name,
        "input": inp if inp is not None else {"command": "docker compose up"},
        "tool_use_id": "toolu_1",
    }
    writer.write(json.dumps(request).encode() + b"\n")
    await writer.drain()
    if keep:
        return reader, writer
    line = await asyncio.wait_for(reader.readline(), 10)
    writer.close()
    return json.loads(line)


def callback(notifier: FakeNotifier, label: str, index: int = -1) -> tuple[str, str, int]:
    """(request id, action, message id) behind a button of a sent request."""
    message_id, _, rows = notifier.buttons[index]
    data = next(d for row in rows for text, d in row if text == label)
    _, request_id, action = data.split(":")
    return request_id, action, message_id


async def test_socket_is_private_and_removed_on_stop(approvals):
    appr, _ = await approvals()
    mode = appr.socket_path.lstat().st_mode
    assert stat.S_ISSOCK(mode) and stat.S_IMODE(mode) == 0o600
    assert stat.S_IMODE(appr.socket_path.parent.stat().st_mode) & 0o077 == 0
    await appr.stop()
    assert not appr.socket_path.exists() and not appr.enabled


async def test_leftover_socket_is_replaced_but_a_regular_file_is_not(short_dir):
    path = short_dir / "permission.sock"
    first = Approvals(path, FakeNotifier())  # type: ignore[arg-type]
    assert await first.start() is None
    first._server.close()  # a crash: the socket file stays behind
    second = Approvals(path, FakeNotifier())  # type: ignore[arg-type]
    assert await second.start() is None
    await second.stop()
    path.write_text("not a socket")
    third = Approvals(path, FakeNotifier())  # type: ignore[arg-type]
    assert "not a socket" in (await third.start() or "")
    assert path.read_text() == "not a socket"


async def test_too_long_socket_path_turns_buttons_off(tmp_path):
    appr = Approvals(tmp_path / ("x" * 120) / "s.sock", FakeNotifier())  # type: ignore[arg-type]
    assert "too long" in (await appr.start() or "")
    assert appr.open(1, "demo", 1, tmp_path) is None


async def test_allow_once(approvals, tmp_path):
    appr, notifier = await approvals()
    ticket = appr.open(7, "demo", 3, tmp_path)
    answer = asyncio.ensure_future(ask(appr, ticket.token))
    await asyncio.wait_for(notifier.sent.wait(), 5)
    message_id, text, rows = notifier.buttons[0]
    assert text.startswith("🔐 demo · Task 03 wants to run:\nBash\ndocker compose up\n")
    assert text.endswith("\nNo answer in 30 s = deny.")
    assert [[label for label, _ in row] for row in rows] == [
        ["✅ Allow once", "❌ Deny"],
        ["⛔ Deny + stop"],
    ]
    assert all(len(d.encode()) <= 64 for row in rows for _, d in row)  # Telegram's limit
    assert appr.waiting(7) == ["Bash(docker compose up)"]
    assert appr.decide(*callback(notifier, "✅ Allow once")) == "✅ Allowed once"
    assert await answer == {"behavior": "allow"}
    assert notifier.edits == [(message_id, f"{text}\n→ ✅ Allowed once")]
    assert appr.waiting(7) == [] and appr.close(ticket) is None


async def test_deny(approvals, tmp_path):
    appr, notifier = await approvals()
    ticket = appr.open(7, "demo", 3, tmp_path)
    answer = asyncio.ensure_future(ask(appr, ticket.token))
    await asyncio.wait_for(notifier.sent.wait(), 5)
    appr.decide(*callback(notifier, "❌ Deny"))
    reply = await answer
    assert reply["behavior"] == "deny" and "interrupt" not in reply
    assert "BLOCKED" in reply["message"]
    assert notifier.edits[0][1].endswith("→ ❌ Denied")
    assert appr.close(ticket) is None


async def test_deny_and_stop(approvals, tmp_path):
    appr, notifier = await approvals()
    ticket = appr.open(7, "demo", 3, tmp_path)
    answer = asyncio.ensure_future(ask(appr, ticket.token))
    await asyncio.wait_for(notifier.sent.wait(), 5)
    appr.decide(*callback(notifier, "⛔ Deny + stop"))
    reply = await answer
    assert reply["behavior"] == "deny" and reply["interrupt"] is True
    assert appr.close(ticket) == "Bash(docker compose up)"


async def test_timeout_means_deny(approvals, tmp_path):
    appr, notifier = await approvals(timeout_s=0.2)
    ticket = appr.open(7, "demo", 3, tmp_path)
    reply = await ask(appr, ticket.token)
    assert reply["behavior"] == "deny" and "No answer from the owner" in reply["message"]
    assert notifier.edits[0][1].endswith("→ ⌛ No answer in 0.2 s, denied")
    # A late tap changes nothing.
    assert appr.decide(*callback(notifier, "✅ Allow once")) == "This request is no longer open."


async def test_unknown_or_closed_token_is_denied_without_asking(approvals, tmp_path):
    appr, notifier = await approvals()
    reply = await ask(appr, "made-up")
    assert reply["behavior"] == "deny" and "not active" in reply["message"]
    ticket = appr.open(7, "demo", 3, tmp_path)
    appr.close(ticket)
    reply = await ask(appr, ticket.token)
    assert reply["behavior"] == "deny"
    assert notifier.buttons == []


async def test_run_end_withdraws_open_requests(approvals, tmp_path):
    appr, notifier = await approvals()
    ticket = appr.open(7, "demo", 3, tmp_path)
    answer = asyncio.ensure_future(ask(appr, ticket.token))
    await asyncio.wait_for(notifier.sent.wait(), 5)
    appr.close(ticket)
    reply = await answer
    assert reply["behavior"] == "deny"
    assert notifier.edits[0][1].endswith("→ The run ended before an answer")


async def test_aborted_tool_call_marks_the_message(approvals, tmp_path):
    appr, notifier = await approvals()
    ticket = appr.open(7, "demo", 3, tmp_path)
    _, writer = await ask(appr, ticket.token, keep=True)
    await asyncio.wait_for(notifier.sent.wait(), 5)
    writer.close()  # the CLI aborted the call (idle timeout, cancel)
    for _ in range(500):
        if notifier.edits:
            break
        await asyncio.sleep(0.01)
    assert notifier.edits[0][1].endswith("→ The run ended before an answer")
    assert appr.waiting(7) == []


async def test_tap_on_another_message_or_unknown_id_is_refused(approvals, tmp_path):
    appr, notifier = await approvals()
    ticket = appr.open(7, "demo", 3, tmp_path)
    answer = asyncio.ensure_future(ask(appr, ticket.token))
    await asyncio.wait_for(notifier.sent.wait(), 5)
    request_id, action, message_id = callback(notifier, "✅ Allow once")
    assert appr.decide(request_id, action, message_id + 1) == "This request is no longer open."
    assert appr.decide("forged-id", "a", message_id) == "This request is no longer open."
    assert appr.decide(request_id, "x", message_id) == "This request is no longer open."
    assert not answer.done()
    appr.decide(request_id, "d", message_id)
    assert (await answer)["behavior"] == "deny"


async def test_hard_deny_is_checked_again_in_the_bot(approvals, tmp_path):
    appr, notifier = await approvals(protected=[tmp_path / "secret"])
    ticket = appr.open(7, "demo", 3, tmp_path)
    reply = await ask(appr, ticket.token, inp={"command": "git push -f"})
    assert reply["behavior"] == "deny" and "hard deny" in reply["message"]
    reply = await ask(appr, ticket.token, "Read", {"file_path": str(tmp_path / "secret/k")})
    assert reply["behavior"] == "deny" and "hard deny" in reply["message"]
    assert notifier.buttons == []


async def test_telegram_unreachable_means_deny(approvals, tmp_path):
    appr, _ = await approvals(reachable=False)
    ticket = appr.open(7, "demo", 3, tmp_path)
    reply = await ask(appr, ticket.token)
    assert reply["behavior"] == "deny" and "couldn't reach" in reply["message"]


async def test_garbage_on_the_socket_is_denied(approvals):
    appr, _ = await approvals()
    reader, writer = await asyncio.open_unix_connection(str(appr.socket_path))
    writer.write(b"hello\n")
    await writer.drain()
    reply = json.loads(await asyncio.wait_for(reader.readline(), 5))
    assert reply["behavior"] == "deny"


async def test_mcp_config_for_a_run(approvals, tmp_path):
    appr, _ = await approvals(protected=[Path("/p/one"), Path("/p/two")])
    ticket = appr.open(7, "demo", 3, tmp_path)
    tool = appr.tool_for(ticket)
    assert tool.tool == "mcp__ctc__approve"
    server = json.loads(tool.mcp_config)["mcpServers"]["ctc"]
    assert server["command"] == "/usr/bin/python3"
    assert server["args"][:3] == ["-I", "-m", "ctc.permission_mcp"]
    args = server["args"]
    assert args[args.index("--socket") + 1] == str(appr.socket_path)
    assert args[args.index("--project") + 1] == str(tmp_path)
    assert args[args.index("--timeout") + 1] == "30"
    assert [args[i + 1] for i, a in enumerate(args) if a == "--protect"] == ["/p/one", "/p/two"]
    assert server["env"] == {"CTC_PERMISSION_TOKEN": ticket.token}
    assert len(ticket.token) >= 32 and appr.open(8, "demo", 4, tmp_path).token != ticket.token


# --- through the bot: buttons, owner check, the worker ------------------------------------------


@pytest.fixture
def permission_env(monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "permission")

    def request(tool_name="Bash", inp=None):
        payload = {"tool_name": tool_name, "input": inp or {"command": "docker compose up"}}
        monkeypatch.setenv("FAKE_CLAUDE_PERMISSION", json.dumps(payload))

    return request


async def test_allow_from_the_phone_lets_the_task_finish(make_harness, short_dir, permission_env):
    h = await make_harness(settings={"ctc_data_dir": short_dir})
    await h.say("run demo 1")
    message_id, text, buttons = await h.permission_request()
    assert text.startswith("🔐 demo · Task 01 wants to run:\nBash\ndocker compose up")
    assert "Waiting for your tap: Bash(docker compose up)" in h.bot.status_text()
    await h.press(buttons["✅ Allow once"], message_id)
    await h.settle()
    assert h.request.toasts == ["✅ Allowed once"]
    assert h.request.edits[-1] == (message_id, f"{text}\n→ ✅ Allowed once")
    assert h.statuses() == ["DONE"]
    argv = h.launches()[0]
    assert "--permission-prompt-tool" in argv and "--permission-prompts" not in argv
    assert "--disallowedTools" in argv


async def test_deny_from_the_phone_reaches_the_task(make_harness, short_dir, permission_env):
    h = await make_harness(settings={"ctc_data_dir": short_dir})
    await h.say("run demo 1")
    message_id, _, buttons = await h.permission_request()
    await h.press(buttons["❌ Deny"], message_id)
    await h.settle()
    assert h.statuses() == ["BLOCKED"]
    assert "Denied: The owner denied this on Telegram" in h.sent[-1]
    assert "🔐 denied: Bash(docker compose up)" in h.sent[-1]


async def test_deny_and_stop_pauses_the_chain(make_harness, short_dir, permission_env):
    h = await make_harness(settings={"ctc_data_dir": short_dir})
    await h.say("run demo 1-2")
    message_id, _, buttons = await h.permission_request()
    await h.press(buttons["⛔ Deny + stop"], message_id)
    await h.settle()
    assert h.statuses() == ["BLOCKED", "QUEUED"] and h.chain_status() == "PAUSED"
    last = h.sent[-1]
    assert "blocked — stopped by you on Telegram after denying Bash(docker compose up)" in last
    assert "Chain 1 paused, 1 more waiting" in last


async def test_no_answer_denies_after_the_timeout(make_harness, short_dir, permission_env):
    h = await make_harness(
        settings={"ctc_data_dir": short_dir, "ctc_permission_timeout_minutes": 0.01}
    )
    await h.say("run demo 1")
    message_id, _, _ = await h.permission_request()
    await h.settle()
    assert h.statuses() == ["BLOCKED"]
    assert "No answer from the owner" in h.sent[-1]
    assert h.request.edits[-1][1].endswith("→ ⌛ No answer in 0.6 s, denied")


async def test_hard_deny_never_shows_buttons(make_harness, short_dir, permission_env):
    permission_env(inp={"command": "git push --force origin main"})
    h = await make_harness(settings={"ctc_data_dir": short_dir})
    await h.say("run demo 1")
    await h.settle()
    assert not h.permission_buttons()
    assert h.statuses() == ["BLOCKED"] and "hard deny list" in h.sent[-1]


@pytest.mark.parametrize(
    ("user", "chat_type"), [(999, "private"), (OWNER, "group")], ids=["stranger", "group"]
)
async def test_unauthorised_tap_is_ignored(
    make_harness, short_dir, permission_env, user, chat_type
):
    h = await make_harness(settings={"ctc_data_dir": short_dir})
    await h.say("run demo 1")
    message_id, _, buttons = await h.permission_request()
    chat = -100 if chat_type == "group" else None
    await h.press(buttons["✅ Allow once"], message_id, user=user, chat=chat, chat_type=chat_type)
    assert h.request.toasts == [] and h.request.edits == []
    assert h.bot.approvals.waiting(h.bot.store.running_job().id)  # still waiting
    await h.press(buttons["❌ Deny"], message_id)  # the owner decides
    await h.settle()
    assert h.statuses() == ["BLOCKED"]


async def test_stale_button_gets_a_toast(make_harness, short_dir):
    h = await make_harness(settings={"ctc_data_dir": short_dir})
    await h.press("perm:nope:a", 1)
    assert h.request.toasts == ["This request is no longer open."]


async def test_buttons_off_when_disabled(make_harness, short_dir, permission_env):
    h = await make_harness(
        settings={"ctc_data_dir": short_dir, "ctc_permission_timeout_minutes": 0}
    )
    assert h.bot.approvals is None
    await h.say("run demo 1")
    await h.settle()
    assert not h.permission_buttons()
    argv = h.launches()[0]
    assert "--permission-prompts" in argv and "--mcp-config" not in argv
    assert h.statuses() == ["BLOCKED"]  # denied automatically, as before task 10


async def test_too_long_data_dir_is_reported_at_start(make_harness, tmp_path):
    long_dir = tmp_path / ("d" * 110)
    h = await make_harness(settings={"ctc_data_dir": long_dir}, keep_hello=True)
    assert "⚠️ Permission buttons are off (socket path too long" in h.sent[0]
    assert h.bot.approvals is not None and not h.bot.approvals.enabled
