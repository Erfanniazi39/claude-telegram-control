"""Contract tests for the permission tool (task 10).

The stdio server runs as a real subprocess (`python -I -m ctc.permission_mcp`, as Claude Code
starts it) and is fed the messages Claude Code 2.1.332 actually sent in the probes
(tests/fixtures/permission_mcp_recorded.jsonl). A fake bot listens on the Unix socket.
"""

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

from ctc.permission_mcp import TOKEN_ENV, PermissionServer

RECORDED = [
    json.loads(line)
    for line in (Path(__file__).parent / "fixtures" / "permission_mcp_recorded.jsonl")
    .read_text()
    .splitlines()
]
CALLS = [m for m in RECORDED if m.get("method") == "tools/call"]
HANDSHAKE = [m for m in RECORDED if m.get("method") != "tools/call"]


class FakeBot:
    """The bot's end of the socket: records requests, answers with `answer` after `delay`."""

    def __init__(self, path: Path, answer: dict | None = None, delay: float = 0.0):
        self.path = path
        self.answer = answer or {"behavior": "allow"}
        self.delay = delay
        self.requests: list[dict] = []
        self.disconnected = asyncio.Event()
        self.server: asyncio.Server | None = None

    async def __aenter__(self):
        self.server = await asyncio.start_unix_server(self._handle, path=str(self.path))
        return self

    async def __aexit__(self, *exc):
        self.server.close()

    async def _handle(self, reader, writer):
        self.requests.append(json.loads(await reader.readline()))
        if self.delay:
            try:
                await asyncio.wait_for(reader.read(1), self.delay)
                self.disconnected.set()  # the tool closed the connection before the answer
                return
            except TimeoutError:
                pass
        writer.write(json.dumps(self.answer).encode() + b"\n")
        await writer.drain()
        writer.close()


class Tool:
    """The permission server as a subprocess, spoken to like Claude Code does."""

    def __init__(self, proc):
        self.proc = proc
        self.lines: asyncio.Queue = asyncio.Queue()
        self._reader = asyncio.ensure_future(self._read())

    async def _read(self):
        while line := await self.proc.stdout.readline():
            await self.lines.put(json.loads(line))

    async def send(self, msg: dict) -> None:
        self.proc.stdin.write(json.dumps(msg).encode() + b"\n")
        await self.proc.stdin.drain()

    async def recv(self, timeout: float = 10) -> dict:
        return await asyncio.wait_for(self.lines.get(), timeout)

    async def response(self, msg_id, timeout: float = 10) -> tuple[dict, list[dict]]:
        """The response to `msg_id`, and the notifications that came before it."""
        notes = []
        while True:
            msg = await self.recv(timeout)
            if msg.get("id") == msg_id and "method" not in msg:
                return msg, notes
            notes.append(msg)

    async def call(self, msg: dict, timeout: float = 10) -> dict:
        await self.send(msg)
        response, _ = await self.response(msg["id"], timeout)
        return json.loads(response["result"]["content"][0]["text"])

    async def close(self):
        self.proc.stdin.close()
        await asyncio.wait_for(self.proc.wait(), 10)
        self._reader.cancel()


@pytest.fixture
async def start_tool(short_dir, tmp_path):
    tools = []
    project = tmp_path / "proj"
    project.mkdir()

    async def start(timeout: float = 30, token: str = "tok-1", protect=()):
        args = ["--socket", str(short_dir / "s.sock"), "--project", str(project)]
        args += ["--timeout", str(timeout)]
        for path in protect:
            args += ["--protect", str(path)]
        env = {**os.environ, TOKEN_ENV: token}
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-m",
            "ctc.permission_mcp",
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            env=env,
            cwd=project,
        )
        tool = Tool(proc)
        tools.append(tool)
        return tool

    yield start
    for tool in tools:
        if tool.proc.returncode is None:
            tool.proc.kill()
            await tool.proc.wait()


async def test_handshake_with_recorded_messages(start_tool):
    tool = await start_tool()
    discover, initialize, initialized, tools_list = HANDSHAKE
    await tool.send(discover)
    reply = await tool.recv()
    assert reply["id"] == discover["id"] and reply["error"]["code"] == -32601
    await tool.send(initialize)
    reply = await tool.recv()
    assert reply["result"]["protocolVersion"] == initialize["params"]["protocolVersion"]
    assert reply["result"]["capabilities"] == {"tools": {}}
    await tool.send(initialized)  # a notification: no answer
    await tool.send(tools_list)
    reply = await tool.recv()
    (spec,) = reply["result"]["tools"]
    assert spec["name"] == "approve"
    assert set(spec["inputSchema"]["required"]) == {"tool_name", "input"}
    await tool.close()


@pytest.mark.parametrize("call", CALLS, ids=lambda c: c["params"]["arguments"]["tool_name"])
async def test_allow_returns_the_original_input(start_tool, short_dir, call):
    async with FakeBot(short_dir / "s.sock") as bot:
        tool = await start_tool()
        decision = await tool.call(call)
    args = call["params"]["arguments"]
    assert decision == {"behavior": "allow", "updatedInput": args["input"]}
    (request,) = bot.requests
    assert request == {
        "v": 1,
        "token": "tok-1",
        "tool_name": args["tool_name"],
        "input": args["input"],
        "tool_use_id": args["tool_use_id"],
    }


async def test_bot_cannot_change_the_input(start_tool, short_dir):
    answer = {"behavior": "allow", "updatedInput": {"command": "rm -rf /"}}
    async with FakeBot(short_dir / "s.sock", answer):
        tool = await start_tool()
        decision = await tool.call(CALLS[0])
    assert decision["updatedInput"] == CALLS[0]["params"]["arguments"]["input"]


async def test_deny_and_interrupt_are_passed_on(start_tool, short_dir):
    answer = {"behavior": "deny", "message": "no thanks", "interrupt": True}
    async with FakeBot(short_dir / "s.sock", answer):
        tool = await start_tool()
        decision = await tool.call(CALLS[0])
    assert decision == {"behavior": "deny", "message": "no thanks", "interrupt": True}


async def test_hard_deny_never_contacts_the_bot(start_tool, short_dir, tmp_path):
    secret = tmp_path / "secret"
    async with FakeBot(short_dir / "s.sock") as bot:
        tool = await start_tool(protect=[secret])
        msg = json.loads(json.dumps(CALLS[0]))
        msg["params"]["arguments"]["input"] = {"command": "git push --force origin main"}
        decision = await tool.call(msg)
        assert decision["behavior"] == "deny" and "hard deny" in decision["message"]
        msg["id"] = 99
        msg["params"]["arguments"] = {"tool_name": "Read", "input": {"file_path": f"{secret}/k"}}
        decision = await tool.call(msg)
        assert decision["behavior"] == "deny" and "hard deny" in decision["message"]
    assert bot.requests == []


async def test_no_socket_means_deny(start_tool):
    tool = await start_tool()
    decision = await tool.call(CALLS[0])
    assert decision["behavior"] == "deny" and "not reachable" in decision["message"]


@pytest.mark.parametrize(
    "answer", [{"behavior": "maybe"}, {"nothing": 1}, "not json"], ids=["bad", "empty", "junk"]
)
async def test_invalid_bot_answer_means_deny(start_tool, short_dir, answer):
    async with FakeBot(short_dir / "s.sock", answer):  # type: ignore[arg-type]
        tool = await start_tool()
        decision = await tool.call(CALLS[0])
    assert decision["behavior"] == "deny"


async def test_malformed_arguments_are_denied(start_tool, short_dir):
    async with FakeBot(short_dir / "s.sock") as bot:
        tool = await start_tool()
        msg = {"jsonrpc": "2.0", "id": 5, "method": "tools/call"}
        msg["params"] = {"name": "approve", "arguments": {"tool_name": "Bash"}}
        decision = await tool.call(msg)
    assert decision["behavior"] == "deny" and bot.requests == []


async def test_progress_notifications_while_waiting(short_dir, tmp_path):
    """Without progress the CLI aborts a silent tool call after its idle timeout."""
    out: list[dict] = []
    server = PermissionServer(
        socket_path=short_dir / "s.sock",
        project=tmp_path,
        timeout_s=30,
        protected=[],
        token="t",
        write=lambda data: out.append(json.loads(data)),
        progress_s=0.05,
    )
    async with FakeBot(short_dir / "s.sock", delay=0.3):
        decision = await server.decide(CALLS[0]["params"]["arguments"], progress_token=7)
    assert decision["behavior"] == "allow"
    assert len(out) >= 3
    assert all(m["method"] == "notifications/progress" for m in out)
    assert [m["params"]["progress"] for m in out] == list(range(1, len(out) + 1))
    assert {m["params"]["progressToken"] for m in out} == {7}


async def test_own_deadline_denies_when_the_bot_never_answers(short_dir, tmp_path, monkeypatch):
    monkeypatch.setattr("ctc.permission_mcp.REPLY_MARGIN_S", 0.0)
    server = PermissionServer(
        socket_path=short_dir / "s.sock",
        project=tmp_path,
        timeout_s=0.2,
        protected=[],
        token="t",
        write=lambda data: None,
        progress_s=0.05,
    )
    async with FakeBot(short_dir / "s.sock", delay=30):
        decision = await server.decide(CALLS[0]["params"]["arguments"])
    assert decision["behavior"] == "deny" and "in time" in decision["message"]


async def test_cancelled_call_closes_the_socket(start_tool, short_dir):
    async with FakeBot(short_dir / "s.sock", delay=30) as bot:
        tool = await start_tool()
        await tool.send(CALLS[0])
        for _ in range(200):
            if bot.requests:
                break
            await asyncio.sleep(0.01)
        await tool.send(
            {
                "jsonrpc": "2.0",
                "method": "notifications/cancelled",
                "params": {"requestId": CALLS[0]["id"]},
            }
        )
        await asyncio.wait_for(bot.disconnected.wait(), 5)


async def test_concurrent_calls_are_answered_independently(start_tool, short_dir):
    async with FakeBot(short_dir / "s.sock") as bot:
        tool = await start_tool()
        for call in CALLS:
            await tool.send(call)
        ids = set()
        for _ in CALLS:
            msg = await tool.recv()
            ids.add(msg["id"])
            assert json.loads(msg["result"]["content"][0]["text"])["behavior"] == "allow"
    assert ids == {c["id"] for c in CALLS} and len(bot.requests) == len(CALLS)


async def test_exits_when_stdin_closes(start_tool):
    tool = await start_tool()
    await tool.close()
    assert tool.proc.returncode == 0
