"""Heartbeats, the startup rate limit and the down-alert script."""

import os
import socket
import subprocess
from pathlib import Path

from harness import FakeClock

from ctc.runner import child_env
from ctc.watchdog import Heartbeat, note_start, sd_notify, watchdog_interval

PING = Path(__file__).parents[1] / "deploy" / "ctc-ping.sh"


def test_three_starts_are_announced_then_one_warning_then_quiet():
    state, seen = None, []
    for t in (0, 10, 20, 30, 40, 50):
        action, state = note_start(state, 1000 + t)
        seen.append(action)
    assert seen == ["hello", "hello", "hello", "warn", "quiet", "quiet"]
    action, state = note_start(state, 5000)  # calmed down
    assert action == "hello" and state == {"times": [5000], "warned": False}


async def test_crash_loop_messages(make_harness):
    clock = FakeClock()
    sent = []
    for _ in range(5):
        harness = await make_harness(keep_hello=True, clock=clock)
        sent.append(list(harness.sent))
        await harness.bot.shutdown()
        clock.t += 10
    assert sent[:3] == [["🟢 CTC online"]] * 3
    assert sent[3][0].startswith("⚠️ CTC restarted 4 times in 10 min")
    assert sent[4] == []


def test_sd_notify_and_interval(tmp_path, monkeypatch):
    path = str(tmp_path / "n.sock")
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as server:
        server.bind(path)
        server.settimeout(2)
        monkeypatch.setenv("NOTIFY_SOCKET", path)
        sd_notify("WATCHDOG=1")
        assert server.recv(64) == b"WATCHDOG=1"
    monkeypatch.setenv("WATCHDOG_USEC", "120000000")
    assert watchdog_interval() == 30
    monkeypatch.delenv("WATCHDOG_USEC")
    assert watchdog_interval() is None
    assert child_env({"NOTIFY_SOCKET": "x", "WATCHDOG_USEC": "1", "PATH": "p"}) == {"PATH": "p"}


def test_heartbeat_stops_when_beats_stop(monkeypatch):
    now = [0.0]
    monkeypatch.setattr("ctc.watchdog.time.monotonic", lambda: now[0])
    beat = Heartbeat(30)
    now[0] = 500
    assert beat.alive()  # still starting up
    beat.beat()
    now[0] = 559
    assert beat.alive()
    now[0] = 561
    assert not beat.alive()


def test_ping_script_alerts_once_after_two_failed_checks(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "systemctl").write_text('#!/bin/sh\ntest -e "$UP"\n')
    (bin_dir / "curl").write_text('#!/bin/sh\necho "$*" >>"$LOG"\ncat >>"$LOG.stdin"\n')
    for tool in bin_dir.iterdir():
        tool.chmod(0o755)
    env_file = tmp_path / ".env"
    env_file.write_text('TELEGRAM_BOT_TOKEN="1:abc"\nALLOWED_USER_ID=42\n')
    log, up = tmp_path / "curl.log", tmp_path / "up"
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "CTC_ENV_FILE": str(env_file),
        "XDG_RUNTIME_DIR": str(tmp_path),
        "LOG": str(log),
        "UP": str(up),
    }

    def check():
        subprocess.run(["sh", str(PING)], env=env, check=True)

    def alerts():
        return log.read_text().count("chat_id=42") if log.exists() else 0

    check()
    assert alerts() == 0
    check()
    check()
    assert alerts() == 1
    assert "1:abc" not in log.read_text()  # never on the command line
    assert "bot1:abc/sendMessage" in Path(f"{log}.stdin").read_text()
    up.touch()
    check()
    up.unlink()
    check()
    check()
    assert alerts() == 2
