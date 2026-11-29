"""The permission tool: a small stdio MCP server, one per run (task 10, docs/architecture.md §13).

Claude Code starts it from `--mcp-config` and calls its one tool (`--permission-prompt-tool
mcp__ctc__approve`) for every tool call that its rules neither allow nor deny. The tool:

1. refuses calls on the hard deny list at once (`ctc.permissions.hard_deny`), without asking;
2. otherwise forwards the request to the bot over CTC's Unix socket and waits for the owner's
   answer, sending MCP progress notifications meanwhile (without them the CLI aborts a silent
   tool call after its idle timeout, as an error rather than a denial; verified 2026-11-29);
3. answers with the contract verified on Claude Code 2.1.332: one text content block holding
   `{"behavior": "allow", "updatedInput": {...}}` or `{"behavior": "deny", "message": "..."}`
   (`"interrupt": true` ends the run).

Anything that goes wrong (no socket, a bad reply, no answer in time) is a denial, never an allow.

Run as `python -I -m ctc.permission_mcp --socket S --project P --timeout SECONDS --protect PATH…`
with the run's token in CTC_PERMISSION_TOKEN. `-I` keeps the project folder (its cwd, untrusted
repo content) off `sys.path`. Standard library only, so it starts fast.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ctc.permissions import TOOL_NAME, hard_deny

TOKEN_ENV = "CTC_PERMISSION_TOKEN"
SOCKET_PROTOCOL = 1
PROGRESS_S = 15.0  # well below the shortest idle timeout the CLI applied in probes (30 s)
REPLY_MARGIN_S = 60.0  # the bot answers at its own timeout; this is only a safety net
CONNECT_TIMEOUT_S = 5.0
READ_LIMIT = 64 * 1024 * 1024  # tool inputs can be large (a Write of a big file)
FALLBACK_PROTOCOL = "2025-06-18"

TOOL = {
    "name": TOOL_NAME,
    "description": (
        "CTC permission prompt: asks the owner on Telegram. Called by Claude Code itself; "
        "don't call it directly."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "tool_name": {"type": "string"},
            "input": {"type": "object"},
            "tool_use_id": {"type": "string"},
        },
        "required": ["tool_name", "input"],
    },
}


def allow(tool_input: dict) -> dict:
    return {"behavior": "allow", "updatedInput": tool_input}


def deny(message: str, *, interrupt: bool = False) -> dict:
    decision: dict[str, Any] = {"behavior": "deny", "message": message}
    if interrupt:
        decision["interrupt"] = True
    return decision


class PermissionServer:
    def __init__(
        self,
        *,
        socket_path: Path,
        project: Path,
        timeout_s: float,
        protected: list[Path],
        token: str,
        write: Callable[[bytes], None],
        progress_s: float = PROGRESS_S,
    ):
        self.socket_path = socket_path
        self.project = project
        self.timeout_s = timeout_s
        self.protected = protected
        self.token = token
        self._write = write
        self.progress_s = progress_s
        self._calls: dict[Any, asyncio.Task] = {}

    # --- JSON-RPC plumbing ----------------------------------------------------------------------

    def send(self, obj: dict) -> None:
        self._write(json.dumps(obj, separators=(",", ":")).encode() + b"\n")

    def reply(self, msg_id: Any, result: dict) -> None:
        self.send({"jsonrpc": "2.0", "id": msg_id, "result": result})

    def error(self, msg_id: Any, code: int, message: str) -> None:
        self.send({"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}})

    async def serve(self, reader: asyncio.StreamReader) -> None:
        try:
            while line := await reader.readline():
                self.dispatch(line)
        finally:
            for task in list(self._calls.values()):
                task.cancel()
            if self._calls:
                await asyncio.gather(*self._calls.values(), return_exceptions=True)

    def dispatch(self, line: bytes) -> None:
        try:
            msg = json.loads(line)
        except ValueError:
            self.error(None, -32700, "parse error")
            return
        if not isinstance(msg, dict):
            self.error(None, -32600, "invalid request")
            return
        method, msg_id = msg.get("method"), msg.get("id")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method == "initialize":
            version = params.get("protocolVersion")
            self.reply(
                msg_id,
                {
                    "protocolVersion": version if isinstance(version, str) else FALLBACK_PROTOCOL,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "ctc-permission", "version": "1"},
                },
            )
        elif method == "tools/list":
            self.reply(msg_id, {"tools": [TOOL]})
        elif method == "tools/call":
            task = asyncio.ensure_future(self._call(msg_id, params))
            self._calls[msg_id] = task
            task.add_done_callback(lambda _t, key=msg_id: self._calls.pop(key, None))
        elif method == "ping":
            self.reply(msg_id, {})
        elif method == "notifications/cancelled":
            task = self._calls.get(params.get("requestId"))
            if task is not None:
                task.cancel()  # closes the socket, so the bot marks the request as gone
        elif msg_id is not None:  # requests we don't know (e.g. server/discover)
            self.error(msg_id, -32601, f"method not found: {method}")
        # other notifications are ignored

    async def _call(self, msg_id: Any, params: dict) -> None:
        if params.get("name") != TOOL_NAME:
            self.error(msg_id, -32602, f"unknown tool: {params.get('name')}")
            return
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        progress_token = meta.get("progressToken")
        decision = await self.decide(args, progress_token)
        self.reply(msg_id, {"content": [{"type": "text", "text": json.dumps(decision)}]})

    # --- the decision ---------------------------------------------------------------------------

    async def decide(self, args: dict, progress_token: Any = None) -> dict:
        tool_name, tool_input = args.get("tool_name"), args.get("input")
        if not isinstance(tool_name, str) or not isinstance(tool_input, dict):
            return deny("CTC: malformed permission request, denied.")
        reason = hard_deny(tool_name, tool_input, self.project, self.protected)
        if reason is not None:
            return deny(
                f"Blocked by CTC's hard deny list ({reason}). This is never allowed in an"
                " unattended run, and the owner was not asked. Don't try to get the same effect"
                " another way."
            )
        request = {
            "v": SOCKET_PROTOCOL,
            "token": self.token,
            "tool_name": tool_name,
            "input": tool_input,
            "tool_use_id": args.get("tool_use_id"),
        }
        answer = await self.ask_bot(request, progress_token)
        if answer.get("behavior") == "allow":
            return allow(tool_input)  # always the input the owner saw
        message = answer.get("message")
        return deny(
            message if isinstance(message, str) and message else "CTC: denied.",
            interrupt=answer.get("interrupt") is True,
        )

    async def ask_bot(self, request: dict, progress_token: Any = None) -> dict:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(str(self.socket_path), limit=READ_LIMIT),
                CONNECT_TIMEOUT_S,
            )
        except (OSError, TimeoutError):
            return deny(
                "CTC's approval service is not reachable, so this was denied automatically."
            )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout_s + REPLY_MARGIN_S
        answer = asyncio.ensure_future(reader.readline())
        try:
            writer.write(json.dumps(request).encode() + b"\n")
            await writer.drain()
            step = 0
            while True:
                left = deadline - loop.time()
                if left <= 0:
                    return deny("CTC: no decision arrived in time, so this was denied.")
                done, _ = await asyncio.wait({answer}, timeout=min(self.progress_s, left))
                if done:
                    break
                step += 1
                if progress_token is not None:
                    self.send(
                        {
                            "jsonrpc": "2.0",
                            "method": "notifications/progress",
                            "params": {
                                "progressToken": progress_token,
                                "progress": step,
                                "message": "waiting for the owner on Telegram",
                            },
                        }
                    )
            line = answer.result()
        except (OSError, ValueError):
            return deny("CTC: the approval service failed, so this was denied.")
        finally:
            answer.cancel()
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
        try:
            reply = json.loads(line) if line else None
        except ValueError:
            reply = None
        if not isinstance(reply, dict) or reply.get("behavior") not in ("allow", "deny"):
            return deny("CTC: the approval service gave no valid answer, so this was denied.")
        return reply


# --- entry point --------------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="ctc.permission_mcp")
    parser.add_argument("--socket", required=True, type=Path)
    parser.add_argument("--project", required=True, type=Path)
    parser.add_argument("--timeout", required=True, type=float, help="seconds")
    parser.add_argument("--protect", action="append", default=[], type=Path)
    return parser.parse_args(argv)


async def amain(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=READ_LIMIT)
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    out = sys.stdout.buffer

    def write(data: bytes) -> None:
        out.write(data)
        out.flush()

    server = PermissionServer(
        socket_path=args.socket,
        project=args.project,
        timeout_s=args.timeout,
        protected=args.protect,
        token=os.environ.get(TOKEN_ENV, ""),
        write=write,
    )
    await server.serve(reader)
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        return asyncio.run(amain(argv))
    except (KeyboardInterrupt, BrokenPipeError):
        return 0


if __name__ == "__main__":
    sys.exit(main())
