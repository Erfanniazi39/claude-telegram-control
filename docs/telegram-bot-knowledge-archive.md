# Project Knowledge Archive — Telegram Remote Control for Claude Code

Created 2026-11-28 from a planning conversation. Self-contained: everything needed to start this
project in a new workspace. Items marked **[verify]** come from docs/blog posts and must be checked
against the current Claude Code docs before relying on them.

---

## 1. Goal

Control Claude Code from a phone via a Telegram bot while away from the computer:
- send "run task N" → Claude does the task (with the right model/effort) and reports back
- chain tasks ("do 07 then 08"), stopping when a task needs the owner's input
- ask for status, answer task questions, all from Telegram

First user/use case: the owner's NBA analytics project (tasks tracked in Proactive, each task has an
assigned model · effort and a stored prompt). The bot design itself should stay generic so it works
for any project that has a "task table" in its CLAUDE.md.

Subscription: **Claude Pro** (claude.ai login, not an API key).

---

## 2. Key facts about the underlying feature (Claude Code Channels)

- **Claude Code Channels** routes messages from an external chat (Telegram, Discord, webhooks) into a
  **running local Claude Code session**; Claude can reply back to the chat. Research preview /
  experimental, recent (cited around v2.1.80) **[verify]**.
- Official Telegram plugin: install inside Claude Code with
  `/plugin install telegram@claude-plugins-official` **[verify]**
- Bot token stored at `~/.claude/channels/telegram/.env` (or provided via a shell variable) **[verify exact variable name]**
- Channel must be enabled **per launch** with a flag, e.g.
  `claude --channels plugin:telegram@claude-plugins-official` **[verify]** — installing the plugin alone is not enough.
- **Pairing:** message the bot → it returns a code → enter the code in the terminal. After that only
  the paired Telegram account is obeyed.
- Team/Enterprise plans need an admin to enable channels; Pro/Max individual: available.
- Docs: https://code.claude.com/docs/en/channels

**Alternative feature — Remote Control:** the Claude mobile app can drive a Claude Code session
running on the computer. Simpler to set up, more polished, but same limits (computer on, one session).

---

## 3. Hard limits (design around these)

1. **Computer must stay on** (no sleep), terminal with the session open, Docker etc. running.
   Nothing runs in the cloud.
2. **A Telegram message = a normal prompt to the same session.** It cannot restart the session,
   open a new one, or run `/model` / `/clear` — so it can't switch models by itself.
3. **Permission prompts block unattended work.** Any command not pre-allowed stops the task until
   someone approves at the terminal.
4. **Pro usage limits** (reset roughly every 5 hours). Opus burns the limit much faster than Sonnet:
   plan ~1–2 Opus·high tasks per window.
5. Experimental feature → expect rough edges / breaking changes.

---

## 4. Architecture options

| | A. Coordinator + helper agents **(recommended)** | B. Headless script runner | C. Remote Control (mobile app) |
|---|---|---|---|
| How | One long-running session with Telegram channel; on "run task N" it spawns a **subagent** with the task's model + effort | Shell script loops tasks: `claude -p "run task N" --model <m>` one after another | Claude app drives a local session |
| Fresh context per task | Yes (each subagent starts clean) | Yes (each process is new) | No |
| Correct model per task | Yes (Agent tool `model` + `effort` params) | Yes (`--model`; effort flag **[verify]**) | Manual |
| Chat from phone | Yes | No (notifications only, if added) | Yes |
| Complexity | Medium | Low | Lowest |

**Why A:** the coordinator does almost no work itself (receive → dispatch → relay), so its context
stays small and it can run many tasks; each helper gets a clean memory and the right model, which is
equivalent to "a new session per task".

---

## 5. Recommended design (Option A) in detail

### 5.1 Flow for "run task 06"
1. Coordinator receives the Telegram message as a prompt.
2. Looks up task 06 in the project's CLAUDE.md task table → model · effort + prompt id.
3. Checks dependencies in the task tracker (Proactive): all DONE? If not → tell owner, stop.
4. Sends ack: "Starting 06 with Opus · high…".
5. Spawns a helper agent (`model`, `effort` from the table) with the task prompt.
6. Helper follows the project's normal task workflow (status → work → tests → commit + push →
   report into the task → update project state) and returns a short summary.
7. Coordinator relays the summary to Telegram.
8. If a chain was requested and status is DONE → next task; otherwise stop.

### 5.2 Telegram commands (proposed protocol)
| Message | Action |
|---|---|
| `status` | Phase progress, last finished task, what's next, open questions |
| `run task N` / `do N` | Run one task |
| `run N then M` / `do N, M, K` | Chain; stops on REVIEW / BLOCKED / failure |
| `next` | Run the next task in order |
| `questions` | List open "needs your input" items |
| `answer N: …` | Record owner's answer for task N's questions in the tracker |
| `stop` | Finish current task, don't start further ones |

### 5.3 Reply formats
- Start: `▶️ Task 06 · Opus · high · deps OK`
- Done: `✅ Task 06 done — <1–2 sentence summary> · tests X passed · commit abc123 · pushed yes/no · next: 07 (Sonnet · low)`
- Review: `❓ Task 02 needs you:` + numbered questions; chain paused
- Blocked/failed: `⛔ Task 08 blocked — <reason>`; chain stopped
- Waiting on permission: `⏸️ Waiting for approval at the terminal: <command>`
- Keep messages short; full report lives in the tracker.

### 5.4 Failure handling
| Situation | Behaviour |
|---|---|
| Task in REVIEW (questions) | Send questions, pause chain, wait for `answer` |
| BLOCKED / tests fail | Send reason, stop chain |
| Un-allowed command | Work pauses; notify owner if possible |
| Usage limit hit | Stops until reset; owner sees silence → `status` later |
| PC sleeps / terminal closed | Bot silent; restart coordinator; tracker shows where it stopped |
| Push fails | Noted in report; commit stays local |

### 5.5 Which tasks suit remote runs
- Good remotely: simple/medium Sonnet tasks (scaffolding, jobs, validation, API, UI scaffold).
- Better at the desk: Opus·high tasks that may need back-and-forth (engines, analyzers, what-if tools).

---

## 6. Setup checklist

1. **Owner:** Telegram → @BotFather → `/newbot` → copy token. (Never paste the token into a tracker, repo or chat log.)
2. Install the Telegram channel plugin in Claude Code.
3. Save token in `~/.claude/channels/telegram/.env` (outside any repo).
4. Add coordinator rules to the target project's CLAUDE.md (template §7).
5. Add a permission allowlist to the project's `.claude/settings.json` (template §8) so tasks don't block.
6. Disable sleep / keep Docker running.
7. Start: `claude --channels plugin:telegram@claude-plugins-official` **[verify]** in the project folder.
8. Pair: message the bot, enter the code in the terminal.
9. Test: `status`, then a tiny/low-risk task.

---

## 7. Template — coordinator rules (paste into target project's CLAUDE.md)

```markdown
## Telegram coordinator mode
When a message arrives from the Telegram channel:
- You are the coordinator. Do not do task work yourself; delegate each task to a helper agent.
- "run task N": look up N in the task table → spawn a helper agent with that row's model and effort,
  passing the task prompt (fetched by prompt id). Before spawning, check dependencies are DONE.
- Send a short start message, then the helper's summary when it finishes (format: ✅/❓/⛔ lines).
- Chains ("N then M"): run in order; stop on REVIEW, BLOCKED, failed tests or failed push of code.
- "status": read project state from the tracker and reply in ≤8 lines.
- "answer N: …": record the answer in the tracker / decisions log, then confirm.
- Never send secrets, tokens or personal data to Telegram.
- Keep Telegram messages short; full reports go into the tracker.
```

## 8. Template — permission allowlist (adapt per project)

```json
{
  "permissions": {
    "allow": [
      "Bash(uv run:*)", "Bash(uv sync:*)", "Bash(pytest:*)", "Bash(ruff:*)",
      "Bash(git add:*)", "Bash(git commit:*)", "Bash(git push:*)", "Bash(git status:*)",
      "Bash(git diff:*)", "Bash(git log:*)",
      "Bash(docker compose:*)", "Bash(graphify:*)",
      "mcp__proactive__*"
    ],
    "deny": ["Bash(git push --force:*)", "Bash(rm -rf:*)"]
  }
}
```
Review before use — allow only what tasks really need. Never allow force-push or broad deletes.

---

## 9. Security notes
- Token = full control of the bot: keep it only in `~/.claude/channels/telegram/.env`.
- Pairing restricts commands to the owner's Telegram account; keep it that way (no group chats).
- Permission-skipping modes give full remote power at the cost of safety — prefer a narrow allowlist.
- Don't relay secrets, `.env` contents or personal info to Telegram.

---

## 10. Open questions / to verify first
1. Exact current commands: plugin install name, `--channels` flag syntax, token variable name.
2. Can Channels relay permission prompts to Telegram (approve from phone)? If yes, allowlist can be narrower.
3. Does a subagent's `effort` setting work as expected on a Pro plan?
4. Headless `claude -p` effort flag (for Option B fallback).
5. How the coordinator behaves after many tasks (context growth) — may need periodic restart.
6. Notification when the session dies (e.g. a small watchdog script pinging Telegram).

## 11. Possible later extensions
- Option B fallback script for unattended overnight chains.
- Watchdog: if the coordinator process exits, send a Telegram alert via the bot API.
- Scheduled `status` digest each evening.
- Multi-project support: `run nba 07`, `run other-project 03`.

## Sources
- https://code.claude.com/docs/en/channels
- https://dev.to/alanwest/claude-code-channels-control-your-ai-coding-agent-from-telegram-2b0n
- https://genaiunplugged.substack.com/p/claude-code-channels-guide-telegram-discord
- https://medium.com/@craig_mccart/i-set-up-claude-code-channels-with-telegram-on-day-one-heres-what-the-docs-don-t-tell-you-3f6c9e1a4d59
