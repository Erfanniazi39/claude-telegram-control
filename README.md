# Claude Telegram Control (CTC)

A self-hosted Telegram bot that runs [Claude Code](https://docs.claude.com/en/docs/claude-code)
tasks headless (`claude -p`) in any registered project, with each task's model and effort, and
reports the result back to Telegram.

> **Status: early development.** The bot can run one task at a time, with the model and effort from
> the project's task table. There is no queue yet and no way to answer a task's questions from
> Telegram.

## Why

Claude Code Channels and Remote Control both attach to one live session in one folder. CTC is
designed to start a fresh process per task instead, so that it can:

- switch between projects
- pick the model and effort for each task
- queue and chain tasks, pausing when a task has questions
- retry and resume after connection errors and usage limits

These are goals, not finished features.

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

## Run

```bash
uv run python -m ctc --version
uv run python -m ctc            # starts the bot; exits with code 2 if the configuration is wrong
```

In your private chat with the bot (plain text or `/slash`):

| Message | Action |
|---|---|
| `ping` | Alive check |
| `help` | Command list |
| `status` | Current run, last tool and recent results |
| `projects` | Registered projects with their task counts |
| `tasks <project>` | The task table: number, title, model and effort |
| `run <project> <N>` | Run `claude -p "run task NN"` in that project's folder |

Each project needs a "Task table" heading in its `CLAUDE.md`; see `projects.example.yaml`.

Behind a proxy, set `HTTPS_PROXY` (or `ALL_PROXY`) in the environment; the systemd unit needs it
as an `Environment=` line.

Messages sent while the bot is offline are dropped, so an old `run` never starts later.

A systemd user unit template is in [`deploy/ctc.service`](deploy/ctc.service).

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
