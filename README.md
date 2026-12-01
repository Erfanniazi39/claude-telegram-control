# Claude Telegram Control (CTC)

A self-hosted Telegram bot that runs [Claude Code](https://docs.claude.com/en/docs/claude-code)
tasks headless (`claude -p`) in any registered project, with each task's model and effort, and
reports the result back to Telegram.

> **Status: early development.** The bot queues tasks and chains across projects in SQLite and runs
> them one at a time, with the model and effort from each project's task table. A task's questions can be
> answered from Telegram. Connection errors are retried, usage limits are waited out, and a run cut
> off by a restart resumes on its own.

## Why

Claude Code Channels and Remote Control both attach to one live session in one folder. CTC is
designed to start a fresh process per task instead, so that it can:

- switch between projects
- pick the model and effort for each task
- queue and chain tasks, pausing when a task has questions
- retry and resume after connection errors and usage limits

All four work now, but the project is young: expect rough edges.

## Requirements

- Linux
- Python 3.12
- [uv](https://docs.astral.sh/uv/)
- Claude Code CLI, installed and logged in

## Install

```bash
git clone https://github.com/Erfanniazi39/claude-telegram-control.git
cd claude-telegram-control
uv sync
```

## Configure

1. In Telegram, create a bot with @BotFather (`/newbot`) and copy the token.
2. Find your numeric Telegram user ID.
3. Create the config files:

```bash
mkdir -p ~/.config/ctc
cp .env.example ~/.config/ctc/.env
chmod 600 ~/.config/ctc/.env
cp projects.example.yaml ~/.config/ctc/projects.yaml
```

4. Edit both files. Environment variables override the env file; set `CTC_ENV_FILE` to use a
   different file.

| Variable | Required | Default |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | yes | |
| `ALLOWED_USER_ID` | yes | |
| `CTC_DATA_DIR` | no | `~/.local/share/ctc` |
| `CTC_PROJECTS_FILE` | no | `~/.config/ctc/projects.yaml` |
| `CLAUDE_BIN` | no | `claude` |
| `CTC_RETRY_BACKOFF_MINUTES` | no | `2,10,30` (waits before each retry; three values = three retries) |
| `CTC_LIMIT_PROBE_MINUTES` | no | `30` (usage limit with an unknown reset time: try again this often) |
| `CTC_PERMISSION_TIMEOUT_MINUTES` | no | `15` (a 🔐 permission request with no tap is denied after this; `0` = no buttons, such calls are denied) |

## Run

```bash
uv run python -m ctc --version
uv run python -m ctc            # starts the bot; exits with code 2 if the configuration is wrong
```

In your private chat with the bot (plain text or `/slash`):

| Message | Action |
|---|---|
| `menu` · `/start` | Run and manage tasks with buttons |
| `ping` | Alive check |
| `help` | Command list |
| `status` | Current job, last tool, queue length, paused chains, last 3 results |
| `projects` | Registered projects with their task counts |
| `tasks <project>` | The task table: number, title, model and effort |
| `run <project> <N>` | Queue `claude -p "run task NN"` in that project's folder |
| `run <project> N-M` · `N,M,K` | Queue a chain; it pauses when a task ends in review, blocked or failed |
| `questions` | Every task waiting for your answers, oldest first |
| `answer <project> <N>: <text>` | Answer (or reply to the ❓ message); number several answers `1. …`, `2. …`, or use `all: …` |
| `skip <project> <N>` | Leave a paused task and go on with its chain |
| `next <project>` | Queue the first task that is not done and whose dependencies are done |
| `queue` · `clear` | Show / remove waiting jobs |
| `stop` · `resume` | Let the current job finish, then hold / release the hold (`resume` also ends a usage-limit wait early) |
| `cancel` | Kill the current job, or drop one waiting to retry |
| `continue <chain>` | Resume a paused chain (resumes the paused task's session) |

You don't have to type: `menu` (or the ▶️ Run key under the text box) walks through project → task →
confirm, and can queue several ticked tasks as one chain. The bot's own messages carry buttons too
(Cancel, Skip, Continue, Clear, Run next, Refresh). An optional `Status` column in the task table
(`todo`, `in progress`, `review`, `done`, `blocked`) feeds the icons and `next`.

Each project needs a "Task table" heading in its `CLAUDE.md`; see `projects.example.yaml`.
Open `claude` once in each project folder and accept the trust prompt: until then Claude Code
ignores the project's `.claude/settings.json` allowlist, and the bot warns about it.

Jobs live in `$CTC_DATA_DIR/ctc.db` and survive a restart. A job that was running when the bot
stopped resumes its session automatically; if the project has uncommitted changes, it is told to check
them and finish or clean up. A job that keeps getting cut off by restarts stops after the third time.

When something goes wrong unattended:

- **Connection error, API overloaded, 5xx, claude killed:** retried after 2, 10 and 30 minutes,
  resuming the same session. You get one ⏳ message, then the result or a ⛔ when it gives up.
- **Wall-clock timeout** (`timeout_minutes` in `projects.yaml`): retried once, then ⛔.
- **Usage limit:** the whole queue pauses until the reset time (+2 min) and then continues
  (`⏸️ Usage limit — resuming at HH:MM`). If the reset time is unknown, the waiting job is simply tried
  again every 30 minutes; a rejected try uses no usage.
- **Task failures and config errors** (failed tests, max turns, unknown model, bad login) are never
  retried automatically.
- **Telegram unreachable:** work continues; messages are stored and sent in order once Telegram
  is reachable again, marked `🕓 from HH:MM` if they are late.

Behind a proxy, set `HTTPS_PROXY` (or `ALL_PROXY`) in the environment; the systemd unit needs it
as an `Environment=` line.

Messages sent while the bot is offline are dropped, so an old `run` never starts later.

A systemd user unit template is in [`deploy/ctc.service`](deploy/ctc.service). Start/stop, logs,
where state lives and how to reset a stuck job: [`docs/operations.md`](docs/operations.md).

## Development

```bash
uv run ruff check .
uv run pytest
```

## Security

- The bot is meant to run code on your computer. It is designed to obey a **single Telegram user
  ID** in a private chat.
- **Never commit the bot token.** Keep it in `~/.config/ctc/.env`, outside any repository. If it
  leaks, revoke it with @BotFather.
- Give each project a narrow permission allowlist. Do not use `--dangerously-skip-permissions`.

## Docs

See [`docs/`](docs/). The archive there is background research; its Channels-based design was
not adopted.

## License

[MIT](LICENSE)
