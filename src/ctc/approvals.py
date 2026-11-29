"""Permission requests on the phone (task 10, docs/architecture.md §13).

The bot side of the permission tool. `Approvals` listens on a Unix socket (0600, in CTC_DATA_DIR;
no network listener). Each run gets a random token (`open` → `Ticket`), which goes into the run's
`--mcp-config`. A request from the run's permission tool becomes a `🔐` message with inline
buttons; the owner's tap (only theirs: the bot's guard drops every other update) or the timeout
decides. Nothing here ever allows more than the one call the owner tapped for.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import secrets
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path

from ctc.notifier import Notifier, task_label
from ctc.permission_mcp import READ_LIMIT, SOCKET_PROTOCOL, TOKEN_ENV, deny
from ctc.permissions import PERMISSION_TOOL, SERVER_NAME, hard_deny, request_view, tool_label
from ctc.runner import PermissionTool

log = logging.getLogger("ctc.approvals")

SOCKET_FILE = "permission.sock"
SOCKET_PATH_MAX = 107  # bytes; AF_UNIX sun_path is 108 including the final NUL
DEFAULT_TIMEOUT_S = 15 * 60
REQUEST_READ_S = 10.0
CALLBACK_PREFIX = "perm"

# What a tap means: a = Allow once, d = Deny, s = Deny + stop.
ACTIONS = {"a": "✅ Allowed once", "d": "❌ Denied", "s": "⛔ Denied, task stopped"}


@dataclass
class Ticket:
    """One run's right to ask. `stop` is set when the owner chose Deny + stop."""

    token: str
    job_id: int
    project: str
    task: int
    project_dir: Path
    stop: str | None = None


@dataclass
class Pending:
    id: str
    ticket: Ticket
    label: str
    future: asyncio.Future = field(repr=False)
    message_id: int | None = None


def minutes(seconds: float) -> str:
    value = seconds / 60
    return f"{value:g} min" if value >= 1 else f"{seconds:g} s"


class Approvals:
    def __init__(
        self,
        socket_path: Path,
        notifier: Notifier,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        protected: list[Path] | None = None,
        python: str = sys.executable,
    ):
        self.socket_path = socket_path
        self.notifier = notifier
        self.timeout_s = timeout_s
        self.protected = list(protected or [])
        self.python = python
        self._server: asyncio.Server | None = None
        self._tickets: dict[str, Ticket] = {}
        self._pending: dict[str, Pending] = {}

    # --- lifecycle ------------------------------------------------------------------------------

    @property
    def enabled(self) -> bool:
        return self._server is not None

    async def start(self) -> str | None:
        """Bind the socket. Returns None when listening, else why the buttons are off (runs then
        deny such calls automatically, as before task 10)."""
        path = self.socket_path
        if len(os.fsencode(path)) > SOCKET_PATH_MAX:
            return f"socket path too long ({len(os.fsencode(path))} bytes): {path}"
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if path.is_symlink() or path.exists():
                # We hold the one-bot lock, so a socket here is a leftover of ours.
                if not stat.S_ISSOCK(path.lstat().st_mode):
                    return f"{path} exists and is not a socket"
                path.unlink()
            old = os.umask(0o177)  # the socket is born 0600: no window where others can connect
            try:
                self._server = await asyncio.start_unix_server(
                    self._handle, path=str(path), limit=READ_LIMIT
                )
            finally:
                os.umask(old)
            os.chmod(path, 0o600)
        except OSError as exc:
            self._server = None
            return f"cannot listen on {path}: {exc.strerror or exc}"
        log.info("permission requests: listening on %s", path)
        return None

    async def stop(self) -> None:
        for token in list(self._tickets):
            self.close(self._tickets[token])
        server, self._server = self._server, None
        if server is None:
            return
        server.close()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(server.wait_closed(), 5)
        with contextlib.suppress(OSError):
            if stat.S_ISSOCK(self.socket_path.lstat().st_mode):
                self.socket_path.unlink()

    # --- tickets (one per launch) ---------------------------------------------------------------

    def open(self, job_id: int, project: str, task: int, project_dir: Path) -> Ticket | None:
        if not self.enabled:
            return None
        ticket = Ticket(secrets.token_urlsafe(24), job_id, project, task, Path(project_dir))
        self._tickets[ticket.token] = ticket
        return ticket

    def close(self, ticket: Ticket) -> str | None:
        """The run is over: its token stops working and open requests are withdrawn.
        Returns the tool label if the owner chose Deny + stop."""
        self._tickets.pop(ticket.token, None)
        for pending in list(self._pending.values()):
            if pending.ticket is ticket and not pending.future.done():
                pending.future.set_result("ended")
        return ticket.stop

    def tool_for(self, ticket: Ticket) -> PermissionTool:
        args = [
            "-I",
            "-m",
            "ctc.permission_mcp",
            "--socket",
            str(self.socket_path),
            "--project",
            str(ticket.project_dir),
            "--timeout",
            f"{self.timeout_s:g}",
        ]
        for path in self.protected:
            args += ["--protect", str(path)]
        server = {
            "type": "stdio",
            "command": self.python,
            "args": args,
            "env": {TOKEN_ENV: ticket.token},
        }
        config = json.dumps({"mcpServers": {SERVER_NAME: server}}, separators=(",", ":"))
        return PermissionTool(mcp_config=config, tool=PERMISSION_TOOL)

    def waiting(self, job_id: int) -> list[str]:
        """Labels of the requests a job is waiting on (for `status`)."""
        return [
            p.label
            for p in self._pending.values()
            if p.ticket.job_id == job_id and not p.future.done()
        ]

    # --- the owner's tap ------------------------------------------------------------------------

    def decide(self, request_id: str, action: str, message_id: int | None) -> str:
        """A button press (already known to come from the owner). Returns the toast text."""
        pending = self._pending.get(request_id)
        if (
            action not in ACTIONS
            or pending is None
            or pending.future.done()
            or (pending.message_id is not None and pending.message_id != message_id)
        ):
            return "This request is no longer open."
        pending.future.set_result(action)
        return ACTIONS[action]

    # --- one request from a permission tool -----------------------------------------------------

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            reply = await self._process(reader)
        except Exception:
            log.exception("permission request failed")
            reply = deny("CTC: the approval service failed, so this was denied.")
        with contextlib.suppress(Exception):
            writer.write(json.dumps(reply).encode() + b"\n")
            await writer.drain()
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()

    async def _process(self, reader: asyncio.StreamReader) -> dict:
        try:
            line = await asyncio.wait_for(reader.readline(), REQUEST_READ_S)
            request = json.loads(line)
        except (TimeoutError, ValueError):
            return deny("CTC: unreadable permission request, denied.")
        if not isinstance(request, dict) or request.get("v") != SOCKET_PROTOCOL:
            return deny("CTC: unknown permission request format, denied.")
        token = request.get("token")
        ticket = self._tickets.get(token) if isinstance(token, str) else None
        if ticket is None:
            log.warning("permission request with an unknown or expired run token")
            return deny("CTC: this run is not active any more, so this was denied.")
        tool_name, tool_input = request.get("tool_name"), request.get("input")
        if not isinstance(tool_name, str) or not isinstance(tool_input, dict):
            return deny("CTC: malformed permission request, denied.")
        label = tool_label(tool_name, tool_input)
        # Checked in the tool already; checked again so a bypass of the tool still can't ask.
        reason = hard_deny(tool_name, tool_input, ticket.project_dir, self.protected)
        if reason is not None:
            log.warning("hard deny for job %d: %s (%s)", ticket.job_id, label, reason)
            return deny(f"Blocked by CTC's hard deny list ({reason}). The owner was not asked.")
        return await self._ask(ticket, tool_name, tool_input, label, reader)

    async def _ask(
        self,
        ticket: Ticket,
        tool_name: str,
        tool_input: dict,
        label: str,
        reader: asyncio.StreamReader,
    ) -> dict:
        loop = asyncio.get_running_loop()
        pending = Pending(secrets.token_urlsafe(12), ticket, label, loop.create_future())
        text = (
            f"🔐 {task_label(ticket.project, ticket.task)} wants to run:\n"
            f"{request_view(tool_name, tool_input)}\n"
            f"No answer in {minutes(self.timeout_s)} = deny."
        )
        data = f"{CALLBACK_PREFIX}:{pending.id}"
        rows = [
            [("✅ Allow once", f"{data}:a"), ("❌ Deny", f"{data}:d")],
            [("⛔ Deny + stop", f"{data}:s")],
        ]
        self._pending[pending.id] = pending
        gone = asyncio.ensure_future(reader.read(1))  # EOF: the tool call was aborted
        try:
            message_id = await self.notifier.send_buttons(text, rows)
            if message_id is None:
                return deny("CTC couldn't reach the owner on Telegram, so this was denied.")
            pending.message_id = message_id
            done, _ = await asyncio.wait(
                {pending.future, gone}, timeout=self.timeout_s, return_when="FIRST_COMPLETED"
            )
            if pending.future in done:
                action = pending.future.result()
            elif gone in done:
                action = "gone"
            else:
                action = "timeout"
            if not pending.future.done():
                pending.future.set_result(action)
        finally:
            gone.cancel()
            self._pending.pop(pending.id, None)
        log.info("permission request job %d %s: %s", ticket.job_id, label, action)
        await self.notifier.edit(message_id, f"{text}\n→ {self._outcome_line(action)}")
        return self._decision(action, ticket, label)

    def _outcome_line(self, action: str) -> str:
        if action in ACTIONS:
            return ACTIONS[action]
        if action == "timeout":
            return f"⌛ No answer in {minutes(self.timeout_s)}, denied"
        return "The run ended before an answer"

    def _decision(self, action: str, ticket: Ticket, label: str) -> dict:
        if action == "a":
            return {"behavior": "allow"}
        if action == "s":
            ticket.stop = label
            return deny("The owner denied this on Telegram and stopped the task.", interrupt=True)
        if action == "d":
            return deny(
                "The owner denied this on Telegram. Don't try to get the same effect another way."
                " Continue without it if you can; otherwise finish with status BLOCKED and name"
                " the exact call you need."
            )
        if action == "timeout":
            return deny(
                f"No answer from the owner within {minutes(self.timeout_s)}, so this was denied."
                " Don't retry it. Continue without it if you can; otherwise finish with status"
                " BLOCKED and name the exact call you need."
            )
        return deny("CTC: the run ended before the owner answered.")
