# Operating CTC

## Start and stop

**By hand** (logs go to the terminal):

```bash
uv run python -m ctc          # Ctrl+C stops it
```

**As a systemd user service** (starts at login, restarts after a crash). Copy
[`deploy/ctc.service`](../deploy/ctc.service) to `~/.config/systemd/user/ctc.service`, edit the
paths (and the proxy lines if you need them), then:

```bash
systemctl --user daemon-reload
systemctl --user enable --now ctc
systemctl --user status ctc
systemctl --user restart ctc    # after `git pull`; run `uv sync` first
systemctl --user stop ctc
loginctl enable-linger "$USER"  # optional: keep it running while you are logged out
```

The PC must stay awake. Only one bot can run per data directory: a second one exits with
`Another ctc is already running` (exit code 2, so systemd does not retry it).

Stopping is safe at any time. A running task is killed, stays `RUNNING` in the database and
resumes its session at the next start. Messages sent to the bot while it is offline are dropped.

## Watchdog, startup message and digest

- **Restarts:** `Restart=on-failure`, 10 s apart. After 10 starts in 10 minutes systemd gives up
  (`systemctl --user reset-failed ctc && systemctl --user start ctc` once fixed).
- **Hangs:** `WatchdogSec=120`. The bot sends `sd_notify` heartbeats only while its event loop
  turns and the worker is alive. During startup (waiting for the network) it pings unconditionally.
- **🟢 CTC online:** sent for the first 3 starts in 10 minutes. The 4th sends one ⚠️, later ones
  nothing, until fewer than 4 starts fall in the window. A job given up on (⛔) is always reported.
- **Digest:** daily at 21:00 local time. `digest` shows it now; `digest off|on|HH:MM`. If the bot
  was off at that time it is sent when it starts, the same day only. Cost and time are the totals
  of each job touched today (a job spanning days counts in full).

### Down alert (optional)

`ctc-ping.timer` checks the service every 5 minutes and, after two failed checks in a row, sends one
⚠️ through the Bot API with curl. It reads the token from `~/.config/ctc/.env` (passed to curl on
stdin, not on its command line). Behind a proxy, uncomment the `Environment=HTTPS_PROXY=` line in
`ctc-ping.service` (or add an `HTTPS_PROXY=` line to the env file, which wins).

The unit runs a copy of the script outside the repo, so the alert still works when the project's
drive isn't mounted. Copy it again whenever `deploy/ctc-ping.sh` changes.

```bash
mkdir -p ~/.local/bin && cp deploy/ctc-ping.sh ~/.local/bin/ctc-ping.sh
cp deploy/ctc-ping.service deploy/ctc-ping.timer ~/.config/systemd/user/
# behind a proxy: edit the Environment= line in ~/.config/systemd/user/ctc-ping.service
systemctl --user daemon-reload && systemctl --user enable --now ctc-ping.timer
```

It also alerts when you stop the bot on purpose: `systemctl --user stop ctc-ping.timer` first.

## Project on a removable or NTFS drive

If the repo lives on a drive that is not mounted at boot, `ctc.service` fails with
`status=200/CHDIR`. Mount it from `/etc/fstab`, with `nofail` so a missing drive doesn't stop the
boot (placeholders; find the UUID with `lsblk -f`):

```
UUID=<drive-uuid>  /path/to/mountpoint  <fstype>  defaults,nofail,uid=<uid>,gid=<gid>  0  0
```

## Logs

```bash
journalctl --user -u ctc -f              # follow
journalctl --user -u ctc --since today
journalctl --user -u ctc | grep -E "WARNING|ERROR|Traceback"
```

CTC writes **no log files of its own**: everything goes to stderr, and under systemd journald
stores and rotates it. Check the size with `journalctl --user --disk-usage`; cap it with
`SystemMaxUse=` in `/etc/systemd/journald.conf`. If you redirect a manual run into a file, that
file is not rotated.

Logs are redacted: the bot token, your user id and token-shaped strings never appear.

## Where state lives

| What | Where |
|---|---|
| Secrets | `~/.config/ctc/.env` (keep it `chmod 600`) |
| Projects | `~/.config/ctc/projects.yaml`, re-read on every command |
| Queue, chains, answers, outbox, audit events | `~/.local/share/ctc/ctc.db` (+ `-wal`, `-shm`), mode 0600 |
| One-bot lock | `~/.local/share/ctc/ctc.lock` (leave it; the lock ends with the process) |
| Permission socket | `~/.local/share/ctc/permission.sock` (0600; the folder is kept 0700; recreated at start) |
| Claude sessions | `~/.claude/projects/` (Claude Code's own) |
| Work done by tasks | each project's git repository and tracker |

`CTC_DATA_DIR`, `CTC_PROJECTS_FILE` and `CTC_ENV_FILE` move these.

## Reset a stuck job

Start with `status` and `queue` in Telegram.

| What you see | Do |
|---|---|
| A job runs too long or does the wrong thing | `cancel` (kills it, pauses its chain) |
| Waiting to retry (⏳) | `cancel` to drop it; otherwise it retries by itself |
| Usage-limit pause (⏸️) | `resume` to try now |
| `Queue held: …` | fix the cause (for a login error: `claude /login` on the PC), then `resume` |
| Chain paused on ❓ | `answer <project> <N>: …`, or `skip <project> <N>` |
| Chain paused on ⛔ | `continue <chain>` to re-run, `skip <project> <N>`, or `clear` |
| Waiting jobs you no longer want | `clear` |
| A 🔐 request waits (`status` shows it) | tap a button; without a tap it is denied after `CTC_PERMISSION_TIMEOUT_MINUTES` |
| The bot does not answer | `systemctl --user status ctc`, read the log, `systemctl --user restart ctc` |

After a cancelled or failed task, look at the project (`git status`, `git log`): CTC never
reverts files.

**Last resort** (the database itself is the problem): stop the bot, then move the database aside.
This forgets the queue, chains and pending questions; project files are untouched.

```bash
systemctl --user stop ctc
mkdir -p ~/ctc-backup && mv ~/.local/share/ctc/ctc.db* ~/ctc-backup/
systemctl --user start ctc
```

## Resource use

Idle, the bot waits on Telegram long polling and one timer: about 60 MB of memory and close to
0 % CPU (measured 2026-11-29). A running task adds the `claude` process.
