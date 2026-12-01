# CTC architecture

Claude Telegram Control (CTC) is a self-hosted Telegram bot that runs Claude Code tasks headless
(`claude -p`) in any registered project folder, with each task's model and effort, and reports the
outcome back to one Telegram user.

This file is the frozen design (task 02). It replaces the vault notes "CTC · Architecture & Plan" and
"CTC · Telegram Protocol" for implementation work. CLI behaviour it relies on is verified in
[`cli-findings.md`](cli-findings.md) (Claude Code 2.1.332). Decisions are numbered as in the
Decisions Log (D1–D11 from planning and task 01, D12+ from this task).

## 1. Overview

```
Telegram (owner's phone, one user id, private chat)
   │  long polling (python-telegram-bot)
   ▼
ctc (one Python process, systemd user service)
   ├─ bot       : parses commands, replies, owner-only filter
   ├─ registry  : projects.yaml (name → folder) + each project's CLAUDE.md task table
   ├─ queue     : SQLite (chains, jobs, answers, events, kv) — survives restarts
   ├─ worker    : one job at a time, globally; timers for retry / limit waits
   ├─ runner    : spawns claude -p, reads stream-json, returns a RunOutcome
   └─ notifier  : formats ▶️ ✅ ❓ ⛔ ⏳ ⏸️ 🔐 messages, redacts secrets
```

Constraints that shape the design: Claude Pro with CLI login (shared usage windows: 5-hour and 7-day),
the PC must stay on, only the owner's user id is obeyed (D6), never `--dangerously-skip-permissions` (D7),
the repo is public so nothing personal or secret is committed (D9), and the bot stays generic: each
project's own CLAUDE.md does the task work (D3).

## 2. Components

All live in `src/ctc/`. One asyncio event loop; the runner uses `asyncio.create_subprocess_exec`.

| Module | Task | Responsibility |
|---|---|---|
| `config.py` | 01 | Settings from env / `~/.config/ctc/.env` (exists). |
| `runner.py` | 03 | Build the `claude` command line, run it, parse the stream, classify the outcome. No DB, no Telegram. |
| `bot.py` | 04 | Telegram application, owner filter, command parsing, reply-to tracking. |
| `registry.py` | 05 | Load `projects.yaml`; parse a project's CLAUDE.md task table → `(number, title, model, effort, advisor, prompt_id, depends)`. |
| `db.py` + `migrations/*.sql` | 06 | SQLite connection, migrations, typed queries. |
| `worker.py` | 06 | The scheduling loop and the state machine (§3). |
| `notifier.py` | 04/06 | Message formats (§9), splitting, redaction and sending. |
| `answers.py` | 07 | Questions list, answer parsing, building resume prompts. |
| `retry.py` | 08 | Backoff and limit-wait policy (§7): `RetryPolicy`, `plan_outcome()` → finish / retry / limit. |
| `permissions.py` | 10 | Hard deny list (`--disallowedTools` rules + `hard_deny()`), the safe view of a tool request (§13). |
| `permission_mcp.py` | 10 | The permission tool: a stdio MCP server per run, forwards requests over the Unix socket (§13). |
| `approvals.py` | 10 | Bot side: the socket, per-run tokens, the 🔐 buttons, timeouts (§13). |

Dependency direction: `bot → worker → runner`, `worker → db`, `worker → notifier → bot (send)`.
The runner knows nothing about Telegram or SQLite so it can be tested alone with a fake `claude` script.

## 3. Jobs, chains and the state machine

A **job** is one task run in one project (`run nba 8` → one job). A **chain** is an ordered group of jobs
created by one command (`run nba 8-10` → one chain of three jobs). A single `run` also gets a chain of
one, so every job has a chain.

### Job states

| State | Meaning | Terminal? |
|---|---|---|
| `QUEUED` | Waiting for the worker. | no |
| `RUNNING` | `claude` process is alive. At most one job is RUNNING. | no |
| `RETRY_WAIT` | Transient failure, first timeout, or found RUNNING at startup; will resume the same session at `not_before`. Nothing else starts meanwhile (D35). | no |
| `LIMIT_WAIT` | Usage limit; will resume the same session at `not_before` (reset + 120 s, or the next probe). The whole queue is paused. | no |
| `REVIEW` | Run finished and asks the owner questions. Chain paused. | waits for owner |
| `BLOCKED` | Run can't proceed (denied permission, missing dependency…). Chain paused. | waits for owner |
| `FAILED` | Run failed (tests, no result, timeout, retries exhausted, config error). Chain paused. | waits for owner |
| `INTERRUPTED` | Legacy (tasks 06–07): found `RUNNING` at startup. Since task 08 no longer created (startup uses `RETRY_WAIT`); old rows still work with `continue` / `skip`. | waits for owner |
| `DONE` | Task finished. | yes |
| `CANCELLED` | Cancelled or skipped by the owner. `cancel_reason` says which. | yes |

### Transitions

| From | To | Trigger | By |
|---|---|---|---|
| — | `QUEUED` | `run` / `next` command | bot |
| `QUEUED` | `RUNNING` | Job is the next eligible one (§3 "Picking") and the worker is idle, not held, not limit-paused | worker |
| `QUEUED` | `CANCELLED` | `clear` (reason `cleared`) | bot |
| `RUNNING` | `DONE` / `REVIEW` / `BLOCKED` / `FAILED` | Run ended with a valid structured result; state = its `status` | runner → worker |
| `RUNNING` | `FAILED` | Task failure or config error (§7), or a valid `REVIEW` with no questions. Never retried | runner → worker |
| `RUNNING` | `RETRY_WAIT` | Transient error and `attempts < 3`, or the first timeout (§7.2) | worker (`retry.py`) |
| `RUNNING` | `FAILED` | Transient error and `attempts == 3` (reason `transient error, gave up after 3 retries: …`), or a second timeout | worker |
| `RUNNING` | `LIMIT_WAIT` | Usage limit detected (§7); the queue is paused (kv `limit_pause`) | worker |
| `RUNNING` | `CANCELLED` | `cancel` (reason `cancelled`; process group killed). The chain pauses if jobs are left | bot → worker |
| `RUNNING` | `RETRY_WAIT` | Found RUNNING at startup: `not_before = now`, reason `bot restarted`, leftover `claude` group killed (§7.3) | recovery |
| `RUNNING` | `FAILED` | Found RUNNING at startup for the 3rd time in a row (`interrupted by 3 restarts in a row`) | recovery |
| `RETRY_WAIT` / `LIMIT_WAIT` | `RUNNING` | `not_before` reached, no hold, no limit pause | worker |
| `RETRY_WAIT` / `LIMIT_WAIT` | `CANCELLED` | `clear`, or `cancel` while nothing runs (chain pauses if jobs are left) | bot |
| `REVIEW` | `QUEUED` | Owner answered all questions (`answer` or reply). Resume prompt carries the answers | bot (07) |
| `REVIEW` / `BLOCKED` / `FAILED` / `INTERRUPTED` | `QUEUED` | `continue <chain>`: re-run the same task by resuming its session; `attempts` reset to 0 | bot |
| `REVIEW` / `BLOCKED` / `FAILED` / `INTERRUPTED` | `CANCELLED` | `skip <p> N` (reason `skipped`); chain resumes with the next job | bot |

`DONE` and `CANCELLED` never change again. A re-run of a DONE task is a new job.

### Chain states

`ACTIVE` → `PAUSED` when one of its jobs enters `REVIEW`, `BLOCKED` or `FAILED`.
`ACTIVE` → `PAUSED` also when its RUNNING job is cancelled and jobs are left (`continue` then runs the rest).
`PAUSED` → `ACTIVE` on `answer` (all questions), `continue` or `skip`.
`ACTIVE` → `DONE` when every job is `DONE` or `CANCELLED`.
Any → `CANCELLED` on `clear` (all its waiting jobs become `CANCELLED`). A running job finishes, but its
cleared chain stays `CANCELLED`, so nothing follows it.
Jobs of a paused chain stay `QUEUED` but are not eligible.

### Picking the next job

The worker is idle when no job is RUNNING. Then, unless the global hold (`stop`) or a limit pause is on:

1. If any job is in `LIMIT_WAIT` / `RETRY_WAIT`, it is the only candidate: it runs when its
   `not_before` is reached, and nothing else starts before it (D35). It was already started and its
   working tree may be half-done, and an outage that stopped it would stop the next job too.
2. Otherwise the `QUEUED` job with the lowest `(chain.created_at, job.position)` whose chain is `ACTIVE`
   and which is the first non-terminal job of its chain. Before launching it, the stored rate-limit
   windows are checked (§7.1).

So chains run in the order they were created, and a chain never runs two jobs at once.
`stop` lets the RUNNING job finish, then holds; `resume` releases. The hold is stored in `kv` so it
survives restarts.

**Answers (task 07, `answers.py`).** `answer <p> N: …` or a reply to a ❓ message stores rows in
`answers`; the job is queued once every question has one (`all: …` covers all; stored as number 0).
Answers stay pending until a run returns a valid result, so a usage limit, a crash or `continue` can't
lose them: the worker builds the prompt from the pending rows at each launch. `jobs.review_round` counts
REVIEW endings and `tg_messages.round` records which round a ❓ asked, so a reply to an old ❓ is
rejected (migration `0002`). A ❓ that never arrived is sent again at startup; `questions` sends one
replyable message per job. A job whose chain was cleared can't be answered.

**Holds and pauses (task 08).** An auth or missing-binary config error ends the job `FAILED` and sets the
hold; `resume` releases it. A usage limit no longer fails the job: it waits in `LIMIT_WAIT` and the queue is
paused until the reset (§7.1); `resume` ends that pause early and tries now. All waiting runs on the
store's clock (injectable), so the tests move time instead of sleeping. A job's model and effort are
copied from the task table at enqueue, so later table edits don't change jobs already queued.

### Session handling (D14)

- At enqueue, CTC creates `session_id = uuid4()` and stores it in the job.
- The first launch uses `--session-id <id>`. Every later launch (retry, limit, restart recovery,
  answer, continue) uses `--resume <id>`, so the run keeps its context (verified after SIGTERM mid-tool).
- `session_started` is set to 1 when the stream's `system/init` line arrives. If it is 0, the next launch
  uses `--session-id` again. If `--resume` fails with `No conversation found` (exit 1, empty stdout),
  the runner relaunches once with `--session-id` and the original prompt.

### Resume prompts

| Why | Prompt sent with `--resume` |
|---|---|
| Retry / restart / limit wait | `CTC: the previous run of task NN was interrupted (<reason>). Continue the task from where you stopped. First check git status, recent commits and the tracker task, so you don't redo or duplicate finished steps.` (`<reason>` e.g. `transient error: API Error: …`, `timeout: …`, `usage limit`, `bot restarted`). A retry whose session never started reruns the first-launch prompt |
| Restart, dirty working tree | `CTC: you were interrupted while working on task NN (the bot restarted), and the working tree has uncommitted changes. Check git status and git diff first: finish the task if the changes are yours and sound, or clean up what is half-done, then continue per CLAUDE.md. …` |
| Answers (07) | `CTC: the owner answered your questions for task NN.` + each question with its answer + `Continue the task per CLAUDE.md. …`. If the session is gone: the first-launch prompt plus the same block, and the owner is told |
| `continue` after BLOCKED/FAILED | `CTC: the owner says continue task NN.` + optional owner note. `Re-check what blocked you before retrying.` |

## 4. Runner contract (task 03)

### Command line

```
claude -p "<prompt>"
  --model <alias>                     # task table "Sonnet" → "sonnet" (aliases verified)
  --effort <level>                    # validated by CTC: low|medium|high|xhigh|max
  --output-format stream-json --verbose
  --json-schema '<RESULT_SCHEMA>'     # §5
  --append-system-prompt '<RUN_RULES>'  # §6
  --permission-mode <project.permission_mode, default acceptEdits>   # §11
  --mcp-config '<ctc server>' --permission-prompt-tool mcp__ctc__approve   # §13 (task 10)
      # or, with the buttons off: --permission-prompts none
  --max-turns <project.max_turns, default 300>
  [--allowedTools <project.allowed_tools…>]
  --disallowedTools <hard deny rules…>   # §13, every run
  --session-id <uuid>   |   --resume <uuid>
```

Process settings:

- `cwd` = the project folder; `stdin` = `DEVNULL` (otherwise the CLI waits 3 s and warns).
- `start_new_session=True` so CTC can kill the whole process group (claude and its tool children).
- Environment: the service's environment **minus** CTC's own secrets (`TELEGRAM_BOT_TOKEN`,
  `ALLOWED_USER_ID`, every `CTC_*` variable). A task must never be able to read the bot token.
- Wall-clock timeout: `project.timeout_minutes` (default 90). On timeout or `cancel`: SIGTERM to the
  group, wait 30 s, then SIGKILL. The CLI has no timeout flag (D16).
- Output: read stdout line by line (lines can be large; no fixed limit), keep stderr (capped, e.g. 64 KB).

### What the runner reads from the stream

| Line | Use |
|---|---|
| `system/init` | `session_started = 1`; actual `model`; log `permissionMode`. |
| `assistant` with `tool_use` | Progress for `status` (last tool name + short input, redacted). |
| `rate_limit_event` | Save `rate_limit_info` (both windows) to `kv.rate_limit`; `status == "rejected"` → usage limit. |
| `result` | The last one is the final outcome (§5, §7). `usage` token counts are added up over every `result` line of the launch (task 15). |

### RunOutcome (Python, runner → worker)

```python
@dataclass
class RunOutcome:
    kind: Literal[
        "result", "transient", "usage_limit", "task_failure", "config_error", "cancelled", "timeout"
    ]
    result: TaskResult | None  # validated structured output (§5), when kind == "result"
    reason: str  # short, redacted, for Telegram
    session_id: str
    reset_at: int | None  # unix seconds, for usage_limit
    permission_denials: list[dict]  # from the result line
    exit_code: int | None
    num_turns: int | None
    duration_ms: int | None
    cost_usd: float | None  # notional on Pro; logged only
    # task 15, from `usage` (None = not reported; subagent tokens are not in it):
    input_tokens: int | None
    output_tokens: int | None
    cache_creation_input_tokens: int | None
    cache_read_input_tokens: int | None
    # added in task 03:
    hold: bool  # auth error / missing binary → global hold + alert
    session_started: bool  # system/init seen → next launch uses --resume
    model: str | None  # actual model from system/init
    rate_limits: list[dict]  # every rate_limit_info seen (worker stores them in kv)
    last_tool: str | None  # last tool call, redacted
    raw_result: dict | None  # the final result line
    wall_ms: int | None  # measured by CTC
```

Implemented in `src/ctc/runner.py` as `run_task(spec: RunSpec, *, cancel=None, on_event=None)`.
`cancel` (an `asyncio.Event`) gives outcome `cancelled`. Cancelling the asyncio task kills the group
and re-raises. `on_event` sees every stream line (for live `status` and `kv.rate_limit`). A usage-limit
`rejected` event only counts when the run didn't finish cleanly (`is_error: false` with a result wins).
The §6 run rules live in `src/ctc/run_rules.md`. The tests use the fake CLI in `tests/fake_claude.py`.

## 5. Result protocol (D13)

The run's outcome comes from **CLI structured output** (`--json-schema`), not a parsed text line.
It is schema-validated by the CLI, worked in all probes (including on `--resume` and after a denial),
and needs no regex. The draft `CTC-RESULT:` line (D8) is dropped.

`RESULT_SCHEMA` (kept in `src/ctc/runner.py` as a constant, sent minified):

```json
{
  "type": "object",
  "properties": {
    "status":    {"type": "string", "enum": ["DONE", "REVIEW", "BLOCKED", "FAILED"]},
    "summary":   {"type": "string", "description": "1-2 plain sentences for Telegram, max 300 chars"},
    "questions": {"type": "array", "items": {"type": "string"},
                  "description": "Owner questions; non-empty only when status is REVIEW"},
    "commit":    {"type": ["string", "null"], "description": "Short hash of the task's commit"},
    "tests":     {"type": ["string", "null"], "description": "e.g. '42 passed, 0 failed'"}
  },
  "required": ["status", "summary", "questions", "commit", "tests"],
  "additionalProperties": false
}
```

Reading the result:

1. `result` line has `is_error: false` and a `structured_output` object → validate it again in Python
   (pydantic) → job state = `status`.
2. No `structured_output` but `result` text parses as JSON matching the schema → use it.
3. Otherwise → `FAILED`, reason `no result`.

Sanity rules: `REVIEW` with no questions → `FAILED` (`REVIEW without questions`). `summary` is truncated to
300 chars and redacted before sending. Telegram shows every question.

If the end-to-end test (task 09) shows structured output failing on long runs, the fallback is the
`CTC-RESULT:` line from D8: add one rule to §6 and a parser in step 2.

## 6. Telegram run rules (appended system prompt)

Sent with `--append-system-prompt` on every launch. The CLI records it on the first request of a session
and reuses that text on resumes (`--system-prompt-snapshot on`), so edits apply to new sessions only.

```text
# CTC run rules (unattended run, controlled from Telegram)

You are running unattended. The owner started this task from their phone through CTC (Claude Telegram
Control). Nobody is watching this terminal, and nobody can answer you until the run has ended.

1. Do the task exactly as this project's CLAUDE.md task workflow describes (fetch, work, tests, commit,
   push, tracker report, status), including the parts about reports and status updates.
2. You cannot ask questions during the run, and interactive tools such as AskUserQuestion or plan mode
   will not reach anyone. Make reasonable choices yourself and record them in the report. Stop and ask
   only when the decision is genuinely the owner's and a wrong guess would waste the task. Then finish
   everything that doesn't depend on the answer, and end with status REVIEW and your questions.
3. Permissions: a tool call outside this project's allowlist is sent to the owner's phone for approval
   and may wait several minutes; without an answer it is denied. Ask only for what the task needs. Do
   not work around a denial with another tool or command that has the same effect. If the task cannot
   be done without the denied action, stop and end with status BLOCKED, naming the exact tool call you
   need (for example: Bash(docker compose up)).
4. Safety: never use --dangerously-skip-permissions, never force-push, never run broad deletes, never
   print, log or commit secrets (.env files, tokens, keys). Everything in your final result is sent to
   Telegram: no secrets, no file contents, no personal data.
5. Stay inside the task's scope. Note extra ideas as follow-ups in the report instead of doing them.
6. If this prompt says the run was interrupted or resumed, first check git status, recent commits and
   the tracker task. Don't redo finished steps and don't create duplicate commits or reports.
7. Your final answer is a structured result with these fields:
   - status: DONE = the task workflow is complete, checks pass, work is committed.
             REVIEW = you need the owner's input; questions must not be empty.
             BLOCKED = something outside your control stops you (denied permission, missing dependency,
                       missing credentials, unfinished prerequisite task).
             FAILED = you tried and it doesn't work (for example tests still fail).
   - summary: 1-2 plain sentences, at most 300 characters, readable on a phone.
   - questions: for REVIEW only. Each question stands alone, is short and is answerable in one line.
     Number nothing; CTC numbers them. Use [] otherwise.
   - commit: the short hash of this task's commit, or null.
   - tests: a short count such as "42 passed, 0 failed", or null.
```

## 7. Error classification (D15)

Decided by the runner from the exit code, the `result` line (if any), `rate_limit_event`s and stderr.
Checked top to bottom; the first match wins.

| # | Signal | Class | Action |
|---|---|---|---|
| 1 | CTC killed it for `cancel` | cancelled | `CANCELLED` |
| 2 | CTC killed it for wall-clock timeout | timeout | `RETRY_WAIT` once (like transient, §7.2); a second timeout → `FAILED` (`timeout after N min, again after a retry`) |
| 3 | `rate_limit_event.status == "rejected"` seen, or `is_error` with `api_error == "usage_limit_reached"`, or `api_error_status == 429` and text matching `usage limit\|hit your .*limit\|limit reached` | usage limit | `LIMIT_WAIT` until `resetsAt + 120 s` (§7.1). Pause the whole worker. Doesn't count as an attempt |
| 4 | `is_error`, `api_error_status` 401/403, or text matching `/login\|authentication\|oauth token` | config (auth) | `FAILED` + global hold + alert "run `claude /login` on the PC, then `resume`" |
| 5 | `is_error`, `api_error_status == 404` (unknown model) | config | `FAILED` (`unknown model <m>`); chain paused |
| 6 | `is_error`, `terminal_reason == "api_error"`, status null / 408 / 409 / 429 (no limit text) / 5xx / 529 | transient | `RETRY_WAIT` (§7.2) |
| 7 | `subtype == "error_max_turns"` | task failure | `FAILED` (`hit max turns N`) |
| 8 | Other `is_error: true` result | task failure | `FAILED` with the first line of `result`/`errors` |
| 9 | No result line, exit 143/137 or other signal, not caused by CTC | transient | `RETRY_WAIT` (resume) |
| 10 | No result line, exit 1, stderr `No conversation found` | — | Relaunch once with `--session-id` (§3); if again, config `FAILED` |
| 11 | No result line, exit ≠ 0, other stderr (bad flag, missing prompt tool, session in use) | config | `FAILED` with the first stderr line, redacted |
| 12 | `claude` binary not found / spawn error | config | `FAILED` + global hold + alert |
| 13 | `is_error: false`, structured result present | result | State = `status` (§5) |
| 14 | `is_error: false`, no usable result | task failure | `FAILED` (`no result`) |

`permission_denials` is not an error class. Any denials are listed in the outcome message
(`🔐 denied: Bash(mkdir x)`) whatever the state, so the owner can widen the allowlist.

### 7.1 Usage limits

- Every `rate_limit_event` is stored in `kv.rate_limit` (latest per window: utilization, status, resetsAt).
- **Before starting a job:** if a stored window has `status == "rejected"` and its `resetsAt` is in the
  future, don't start; set a limit pause until `resetsAt + 120 s`.
- **On a hit:** the job goes to `LIMIT_WAIT` with `not_before = resetsAt + 120 s` and kv `limit_pause`
  `{until, known}` pauses the whole queue. Reset time source, in order: `rate_limit_event.resetsAt` (the
  window that is `rejected`) → a time parsed from "resets …" in the text → unknown (`reset_at = None`):
  probe every 30 min (`CTC_LIMIT_PROBE_MINUTES`). A reset time already in the past also counts as unknown.
  Message: `⏸️ Usage limit — resuming at HH:MM` (or `reset time unknown, checking at HH:MM and every 30 min`).
- **The probe (D36)** is the waiting job itself: at the probe time CTC resumes its session as usual. If the
  limit is still on, the API rejects the first request (429), which uses no usage, and the job goes back
  to `LIMIT_WAIT` silently (a newly reported reset time is used and announced). If the limit is gone, the
  "probe" is the real work. No cheaper check exists: `claude auth status` reports no usage, and a separate
  tiny `claude -p` probe would spend ~16k (cached) system-prompt tokens every time it succeeds. Cost: one
  extra "interrupted (usage limit)" turn in the session per rejected probe.
- **`resume`** during the pause lifts it and makes the `LIMIT_WAIT` job due now.
- **Warnings:** the first time a window reports `allowed_warning` (or utilization ≥ 0.75) per reset
  period, send `⚠️ Usage: 7-day window at 76%, resets Tue 11:30` once (kv `usage_warned`). `status` shows
  the latest utilization per window (kv `rate_limit`).
- The usage-limit shape is **verified** (first real hit 2026-11-29, cli-findings §6): a `rejected` event
  with `resetsAt`, then `api_error_status: 429`, `api_error: "usage_limit_reached"`, text
  `You've hit your 5-hour limit · resets 3:10pm (Asia/Tehran)`, zero tokens. The runner checks the event,
  then `api_error`, then the loose text matcher. Every hit still logs the raw result line (WARNING,
  redacted) and stores it as an `events` row of kind `limit_raw`.

### 7.2 Transient retries

Backoff before attempt 2, 3 and 4: 2 min, 10 min, 30 min (`attempts` counts retries; the number of values
in `CTC_RETRY_BACKOFF_MINUTES`, default `2,10,30`, is the maximum). The CLI already retries one request
for ~3 min, so an outage that reaches CTC is real. Each retry resumes the session with the "interrupted"
prompt (or reruns the first prompt if the session never started). One `⏳` message on the first retry;
later retries, and the relaunch itself, are silent until the job ends. After 3 retries → `FAILED`
(`transient error, gave up after 3 retries: <last reason>`) with the chain hints. A wall-clock timeout
is retried the same way once (`jobs.timeouts`), then `FAILED`. `continue` and answers reset both counters.

### 7.3 Restart recovery

At startup (task 08): run migrations; kill a leftover process group if its `pid` still runs a `claude`
process; then every job in `RUNNING` → `RETRY_WAIT`, `not_before = now`, reason `bot restarted`, not
counted as a retry. `jobs.restarts` counts restarts in a row (reset when a launch ends normally); the 3rd
→ `FAILED` (`interrupted by 3 restarts in a row`, chain paused) so a job that keeps killing the bot can't
loop. If `git status --porcelain` in the project lists anything, the resume prompt asks to finish or clean
up (§3). `RETRY_WAIT` / `LIMIT_WAIT` jobs and the limit pause are already in the DB and simply continue.
The 🟢 message reports it all:

```
🟢 CTC online — 1 interrupted job recovered, 2 queued
🔁 nba · Task 08 was interrupted by the restart and resumes now. Its project has uncommitted changes, so it will check git status and finish or clean up.
⏳ nba · Task 05 retries at 14:30 (transient error: …).
⏸️ Usage limit — resuming at 17:05. Send resume to try now.
```

### 7.4 Telegram unreachable (task 08, D38)

The worker never waits for Telegram. A message part that fails with a network error (after the usual 3
tries) goes to the SQLite `outbox` table (redacted), and so does every later message while the outbox is
not empty, so order is kept. A background task retries every 30 s; any incoming update (proof the network
is back) flushes the outbox before the bot replies. A part delivered ≥ 2 min late starts with
`🕓 from HH:MM:`. Parts Telegram refuses for good (400/403) are dropped, as before. A queued ❓ is mapped
to its job when it is delivered, and counts as sent, so a restart doesn't send it twice. At most 500 parts
are kept (oldest dropped). Polling itself is PTB's: it keeps retrying `getUpdates` while offline.

## 8. SQLite schema (task 06)

File: `$CTC_DATA_DIR/ctc.db` (default `~/.local/share/ctc/ctc.db`). `PRAGMA journal_mode=WAL`,
`foreign_keys=ON`, `busy_timeout=5000`. Times are INTEGER Unix seconds (UTC).

### Migrations

- Plain SQL files in `src/ctc/migrations/`, named `NNNN_<name>.sql` (`0001_init.sql`, `0002_…`).
- The applied version is `PRAGMA user_version`. On startup, every file with a higher number is applied in
  order, each in its own transaction, then `user_version` is set to its number.
- Files are never edited after release; changes go in a new file. A test applies all migrations to an
  empty DB and checks the final schema.

### `0001_init.sql`

```sql
CREATE TABLE chains (
  id          INTEGER PRIMARY KEY,
  project     TEXT    NOT NULL,
  command     TEXT    NOT NULL,                 -- original text, e.g. "run nba 8-10"
  status      TEXT    NOT NULL DEFAULT 'ACTIVE'
              CHECK (status IN ('ACTIVE','PAUSED','DONE','CANCELLED')),
  created_at  INTEGER NOT NULL,
  updated_at  INTEGER NOT NULL
);

CREATE TABLE jobs (
  id               INTEGER PRIMARY KEY,
  chain_id         INTEGER NOT NULL REFERENCES chains(id),
  position         INTEGER NOT NULL,            -- order inside the chain, from 0
  project          TEXT    NOT NULL,
  task_no          TEXT    NOT NULL,            -- as in the task table, e.g. "08"
  task_title       TEXT,
  model            TEXT    NOT NULL,            -- alias passed to --model
  effort           TEXT    NOT NULL,
  prompt           TEXT    NOT NULL,            -- first-launch prompt, e.g. "run task 08"
  status           TEXT    NOT NULL DEFAULT 'QUEUED'
                   CHECK (status IN ('QUEUED','RUNNING','DONE','REVIEW','BLOCKED','FAILED',
                                     'RETRY_WAIT','LIMIT_WAIT','INTERRUPTED','CANCELLED')),
  session_id       TEXT    NOT NULL UNIQUE,     -- uuid4, chosen at enqueue
  session_started  INTEGER NOT NULL DEFAULT 0,  -- 1 after the first system/init line
  next_prompt      TEXT,                        -- resume prompt for the next launch (NULL = first launch)
  attempts         INTEGER NOT NULL DEFAULT 0,  -- transient retries used
  not_before       INTEGER,                     -- due time for RETRY_WAIT / LIMIT_WAIT
  pid              INTEGER,                     -- process group id while RUNNING
  reason           TEXT,                        -- short, redacted: why FAILED/BLOCKED/waiting/cancelled
  cancel_reason    TEXT CHECK (cancel_reason IN ('cancelled','cleared','skipped')),
  result_json      TEXT,                        -- validated structured output
  summary          TEXT,
  commit_hash      TEXT,
  tests            TEXT,
  num_turns        INTEGER,
  duration_ms      INTEGER,                     -- sum over launches
  cost_usd         REAL,                        -- notional, sum over launches
  created_at       INTEGER NOT NULL,
  started_at       INTEGER,                     -- first launch
  finished_at      INTEGER,                     -- entered a terminal or owner-waiting state
  updated_at       INTEGER NOT NULL,
  UNIQUE (chain_id, position)
);
CREATE INDEX jobs_status ON jobs(status);
CREATE INDEX jobs_project_task ON jobs(project, task_no);   -- for `next`
CREATE UNIQUE INDEX jobs_one_running ON jobs(status) WHERE status = 'RUNNING';

CREATE TABLE answers (
  id           INTEGER PRIMARY KEY,
  job_id       INTEGER NOT NULL REFERENCES jobs(id),
  question_no  INTEGER NOT NULL,                -- 1-based, as shown in Telegram
  text         TEXT    NOT NULL,
  created_at   INTEGER NOT NULL,
  consumed_at  INTEGER                          -- set when sent in a resume prompt
);
-- One pending answer per question; answering again replaces it (UPSERT on this index).
CREATE UNIQUE INDEX answers_pending ON answers(job_id, question_no) WHERE consumed_at IS NULL;

CREATE TABLE events (                           -- append-only audit log
  id       INTEGER PRIMARY KEY,
  ts       INTEGER NOT NULL,
  job_id   INTEGER REFERENCES jobs(id),
  chain_id INTEGER REFERENCES chains(id),
  kind     TEXT    NOT NULL,                    -- state_change, launch, exit, rate_limit, denial, command, notify
  data     TEXT                                 -- JSON, redacted
);
CREATE INDEX events_job ON events(job_id, ts);

CREATE TABLE tg_messages (                      -- maps bot messages to jobs, for "reply to answer"
  message_id INTEGER PRIMARY KEY,
  job_id     INTEGER NOT NULL REFERENCES jobs(id),
  kind       TEXT    NOT NULL,                  -- start, done, review, blocked, retry, limit
  created_at INTEGER NOT NULL
);

CREATE TABLE kv (                               -- small global state
  key   TEXT PRIMARY KEY,                       -- worker_hold, limit_pause_until, rate_limit, digest
  value TEXT NOT NULL                           -- JSON
);
```

`jobs_one_running` enforces "one job at a time" in the database itself. Implemented in
`src/ctc/migrations/0001_init.sql` and `src/ctc/db.py` (task 06).

`0002_question_rounds.sql` (task 07): `jobs.review_round`, `tg_messages.round`.
`0003_retries_outbox.sql` (task 08): `jobs.timeouts`, `jobs.restarts`, and
`outbox (id, created_at, text, job_id, round)` for messages waiting for Telegram (§7.4).
`0004_tokens.sql` (task 15): `jobs.input_tokens`, `output_tokens`, `cache_creation_input_tokens`,
`cache_read_input_tokens` (sums over launches, NULL = never reported) and `five_hour_start`,
`five_hour_end`, `seven_day_start`, `seven_day_end` (utilization 0..1: first value the job saw, latest one).

## 9. Telegram protocol

Only messages from `ALLOWED_USER_ID` in a private chat are handled; everything else is ignored silently
(D6). Plain text and the `/slash` form both work. `<p>` = a project name or alias from `projects.yaml`.

### Commands

| Message | Action | Task |
|---|---|---|
| `ping` · `help` | Alive check / command list | 04 |
| `status` | Current job (task, model, effort, running time, last tool), queue length, paused chains, usage windows, last 3 results | 04 → 06 |
| `run <p> N` | Run one task | 04 |
| `run <p> N-M` · `run <p> N,M,K` | Chain. It pauses on REVIEW, BLOCKED or FAILED | 06 |
| `next <p>` | Run the next unfinished task (rule below) | 06 |
| `queue` · `clear` | Show / empty waiting jobs (`clear` also closes paused chains) | 06 |
| `stop` · `resume` | Finish the current job, then hold / release the hold; `resume` also ends a usage-limit pause and tries now (08) | 06 |
| `cancel` | Kill the current job now; with nothing running, cancel a job waiting in `RETRY_WAIT`/`LIMIT_WAIT` (08) | 06 |
| `continue <chain>` | Resume a paused chain (re-runs the paused task by resuming its session); without a number when exactly one chain is paused | 06 |
| `projects` · `tasks <p>` | List projects / a project's task table | 05 |
| `questions` | Everything waiting for the owner's input | 07 |
| `answer <p> N: …` or reply to the ❓ message | Answer, then the task resumes and the chain continues | 07 |
| `menu` · `/start` | Button menus (below) | 13 |
| `skip <p> N` | Leave a paused (REVIEW, BLOCKED, FAILED or INTERRUPTED) task and continue the chain | 07 |
| `digest` · `digest off\|on\|HH:MM` | Daily summary now / schedule it | 11 |

Change from the protocol note: `skip` also works for BLOCKED and FAILED tasks, not only REVIEW
(same mechanics, one fewer dead end).

`run <p> …` accepts `N`, `N-M`, `N,M,K` and mixes such as `1-3,7` (at most 30 tasks, no repeats); every
task must exist in the table. One command = one chain. The bot answers `📥 Chain 4: nba 03 → 04 → 05` for
chains, or when the job has to wait; otherwise ▶️ follows at once.

`next <p>` (D29, changed by D47): the first task in table order that is not done and whose dependencies
are done, using the merged state below. If that task already has an open job (queued, running or in a
paused chain) it says so. If CTC already finished it but the table's Status says otherwise, it refuses and
asks for `run <p> N`. A table **without** a Status column keeps D29's behaviour: it looks after the last
task whose newest CTC job is `DONE` (earlier ones count as done), and with no CTC history it refuses.

**Merged task state** (`menus.Board`): CTC's live job (running, queued, waiting for retry or limit,
review, blocked or failed in an open chain), else the table's Status (`todo` · `in progress` · `review` ·
`done` · `blocked`; anything else is ignored with a warning in `tasks`), else done if CTC's newest job
of the task is `DONE`, else none.

### Button menus (task 13, `menus.py`)

`menu`, `/start` and the reply keyboard (▶️ Run · 📊 Status · ❓ Questions · 📥 Queue; sent with 🟢 and
`/start`) lead to: Home → project picker (open-task count, optional `emoji`) → task list (8 per page,
phase headers from the `P<n>:` title prefix) → task card → confirm. One message is edited in place;
menu screens have ⬅️ Back. `/` lists the commands (`setMyCommands`).

Icons: ✅ done · ▶️ running · 📥 queued or waiting · ❓ review · ⛔ blocked/failed · 🔒 a dependency is
not done · ⏭ next · ▫️ todo.

- ▶️ Run next, ⛓ Run next → end, ⛓ Run from here to end, ☑️ Choose tasks (one chain, table order).
  Automatic chains leave out done and open tasks, tasks CTC already finished, and tasks whose
  dependencies are neither done nor earlier in the same chain (listed on the confirm screen); max 30.
  A task the owner picks by hand may run anyway, with a warning.
- Nothing from a menu starts without the confirm screen; ✅ Start calls the same `enqueue` as `run`.
- Under messages: ▶️ → 📊 Status · ⏹ Cancel; ✅ (chain over) → ▶️ Run next (opens a confirm screen);
  ❓ → ⏭ Skip; ⛔ → 🔁 Continue · ⏭ Skip · 🧹 Clear (asks first; it clears everything, like `clear`);
  status → 🔄 Refresh. A message delayed in the outbox arrives without buttons.

**Callbacks:** `m1:<verb>[:args]`, at most 64 bytes (🔐 buttons keep `perm:`). Only the owner's taps
pass the guard. Every tap re-reads the registry and the store; a stale one answers "This is out of date"
and refreshes the screen or removes the buttons. A confirm button carries a one-time nonce, and Start is
refused if a task's model, effort, state or warnings changed. Message buttons name the job and the
outcome they were made for. Nonces and ticks are in memory, so a restart makes old screens stale.

### Reply formats

- Start: `▶️ nba · Task 08 · Sonnet · medium`
- Done: `✅ nba · Task 08 done — <1–2 sentences> · tests 42 passed · commit abc123 · 14 min · next: 09 (Sonnet · medium)`
- Review: `❓ nba · Task 02 needs you:` + numbered questions + "chain paused, reply to answer"
- Blocked/failed: `⛔ nba · Task 08 blocked — <reason>` + how to continue (`continue 12` / `skip nba 8`)
- Retry (first retry only): `⏳ nba · Task 08 — transient error: API Error: Connection refused. Retrying at 14:30 (1/3). Next message when it ends or gives up.`
- Usage limit: `⏸️ Usage limit — resuming at 17:05` + `nba · Task 08 waits; nothing else starts until then. Send resume to try earlier.`
- Late message from the outbox: `🕓 from 14:02: <original text>`
- Usage warning (new): `⚠️ Usage: 7-day window at 76%, resets Tue 11:30`
- Tokens (task 15), one line under ✅ ❓ ⛔: `📊 1.84M tokens (in 21k · out 38k · cache 1.78M) · 5-hour +6% · 7-day +1%`.
  Whole job (all launches); total = input + output + cache write + cache read. Unknown parts are left out,
  no token counts → no line. The deltas are the account's window movement while the job existed (other
  use counts too); a negative one shows `5-hour reset`. Subagent tokens are not included.
- Denials (new, appended to any outcome): `🔐 denied: Bash(docker compose up)`
- Permission request (task 10, §13): `🔐 nba · Task 08 wants to run:` + tool name + command/input + `No answer in 15 min = deny.` + [✅ Allow once] [❌ Deny] [⛔ Deny + stop]; after the decision the buttons go and a line like `→ ✅ Allowed once` is added
- Bot restarted: `🟢 CTC online — 1 interrupted job recovered, 3 queued, 1 paused chain` + one line per recovered job (§7.3). Rate-limited: 3 starts in 10 min, then one ⚠️, then quiet
- Digest (task 11, `digest.py`): finished today per project, waiting chains, failures, queue, run totals (with tokens), usage windows; state in `kv.digest`. Heartbeat: `watchdog.py`
- Chain hints (task 06), appended to outcomes: `Chain 4 paused, 2 more waiting. Send: continue 4 · or clear`,
  `🏁 Chain 4 done: 3/3 tasks.`; ▶️ shows `chain 4 (2/3)` for chains of more than one task

Messages stay short; the full report lives in the project's tracker task. Every outgoing text goes
through redaction: the bot token, anything that looks like a key or token (`sk-…`, `ghp_…`,
`xox…`, long base64/hex runs), `KEY=value` lines from `.env`-style text, and the home directory path.

## 10. Concurrency (D5 confirmed, D17)

One job at a time, globally, enforced in the worker and by `jobs_one_running`. Reasons, now with data:

- The Pro usage windows are per account. One stream showed the 5-hour window at 20% and the 7-day at
  76% after normal use. Parallel runs would reach the limit sooner and then both stall in `LIMIT_WAIT`.
- Two runs in one repo would fight over the working tree and commits. Two runs in different repos
  would be safe for git but still share the limit.
- One process at a time makes cancel, timeout, recovery and `status` simple.

Revisit only if the plan changes (e.g. Max) and with a per-project lock, never two jobs in the same project.

## 11. Projects and permissions

`projects.yaml` (re-read on every command; unknown keys are rejected):

```yaml
projects:
  - name: example
    path: /path/to/example-project
    aliases: [ex]
    default_model: sonnet      # used when a task's Model cell is empty
    default_effort: medium     # used when a task's Effort cell is empty
    timeout_minutes: 90        # wall-clock limit per launch
    max_turns: 300             # --max-turns guard
    permission_mode: acceptEdits   # or manual
    allowed_tools: []          # extra --allowedTools rules, optional
    emoji: "🏀"                # optional, shown on the project's button
```

Each path must exist, be a git repository and contain a `CLAUDE.md`. A broken file structure fails
every command; a bad folder or task table only marks that project (⚠️ in `projects`) (D25).

Task table: the first table under a heading containing "Task table". Columns are matched by name in
any order: `#`, `Task`, `Model`, `Effort` (required), `Advisor`, `Prompt id`, `Depends`, `Status` (optional);
others are ignored. Models normalise to `opus`/`sonnet`/`haiku`. Any bad row rejects the whole table,
and `run` refuses a task that isn't in it.

The allowlist lives primarily in each project's own `.claude/settings.json` (`permissions.allow`), so
interactive and headless runs behave the same. `allowed_tools` in `projects.yaml` adds rules for CTC runs
only.

**Folder trust (verified 2026-11-29):** Claude Code ignores a project's `.claude/settings.json` allow rules
until the folder has been trusted once interactively (stderr: `Ignoring N permissions.allow entries … this
workspace has not been trusted`), so a headless run then denies them all. CTC warns when queueing a task
of such a project (`allowlist_ignored` reads `~/.claude.json` → `projects[<path>].hasTrustDialogAccepted`).
Onboarding (task 12): open `claude` in the folder once and accept the trust prompt.

Permission mode: **`acceptEdits` by default** (`permission_mode: manual` per project to tighten). Verified:
in `manual` mode even the `Write` tool is denied without a rule; `acceptEdits` allows file edits and
filesystem commands like `mkdir` inside the working directory, but still denies other Bash commands,
network tools and MCP tools that aren't allowlisted.

Since task 10 a call outside the allowlist asks the owner on Telegram instead of being denied (§13);
the hard deny list is never asked about.

Verified needs for a typical project's allowlist: its tracker's MCP server (e.g. `mcp__proactive`; MCP
tools are denied in `-p` unless allowed), git commands including `git commit` / `git push`, and the test
and lint commands (e.g. `Bash(uv run *)`). Read-only commands (`ls`, `uname`, …) need no rule. Task 12's
onboarding template ships a starter allowlist. CTC never passes `bypassPermissions` or
`--dangerously-skip-permissions`.

## 12. Decisions made in this task

| # | Decision |
|---|---|
| D12 | Runner reads `--output-format stream-json --verbose`, not `json`: gives the session at start, live progress for `status`, and `rate_limit_event` with reset times. Last line = same result object. |
| D13 | Result protocol = `--json-schema` structured output (§5). `CTC-RESULT` line dropped, kept as documented fallback. |
| D14 | Session id chosen by CTC at enqueue (`--session-id`), every later launch uses `--resume`. |
| D15 | Error classification by `is_error` + `terminal_reason` + `api_error_status` + rate-limit events (§7); `subtype` is not trusted. |
| D16 | CTC enforces the wall-clock timeout (process group kill) and passes `--max-turns`; the CLI has no timeout flag. |
| D17 | Permissions until task 10: `--permission-mode acceptEdits` (per-project `manual` option) + `--permission-prompts none`; denials surface in messages. Child env excludes CTC secrets. One job at a time confirmed, enforced by a partial unique index. |
| D18 | SQLite migrations = numbered SQL files + `PRAGMA user_version`; times as Unix seconds. |

Later decisions that changed this design (full text in the Decisions Log): D35 a job waiting to be retried
blocks the queue; D36 the usage-limit probe is the waiting job itself; D37 restart recovery and timeouts;
D38 the outbox (all task 08); D40–D44 permission requests on the phone (task 10, §13).

## 13. Permission requests on the phone (task 10)

A tool call that no rule allows or denies asks the owner on Telegram instead of failing the task.

```
claude -p … --mcp-config '{"mcpServers":{"ctc":{…}}}' --permission-prompt-tool mcp__ctc__approve
   │  a tool call outside the allowlist
   ▼
permission_mcp.py   stdio MCP server, one per run: python -I -m ctc.permission_mcp
   │  on the hard deny list → deny now, nobody is asked
   │  else one JSON line over $CTC_DATA_DIR/permission.sock (0600, folder 0700; no network)
   ▼
approvals.py        run token → job; 🔐 message with [✅ Allow once] [❌ Deny] [⛔ Deny + stop]
   │  a tap by the owner · the timeout · the run ending
   ▼
allow / deny back to the CLI
```

### Tool contract (verified on Claude Code 2.1.332, 2026-11-29)

- Input: `{"tool_name": "Bash", "input": {…}, "tool_use_id": "toolu_…"}`; `_meta.progressToken` comes
  with the call. Recorded messages: `tests/fixtures/permission_mcp_recorded.jsonl`.
- Result: one text content block holding JSON. `{"behavior": "allow", "updatedInput": {…}}` runs the
  call (`updatedInput` may be left out; CTC always sends the input the owner saw).
  `{"behavior": "deny", "message": "…"}` denies it: the model reads the message and the call is listed
  in `permission_denials`. With `"interrupt": true` the run ends (`is_error: true`,
  `terminal_reason: "aborted_tools"`, exit 1).
- Order: deny rules, then allow rules and the permission mode, then the tool. So the tool only sees calls
  outside the allowlist; with `acceptEdits`, file edits and reads inside the project never reach it.
- A tool call that sends nothing for the CLI's MCP idle timeout is aborted as an **error** (the model then
  retries the call). The probe with `CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT=15000` aborted after 30 s; with
  `notifications/progress` every 5 s a 40 s wait worked. The tool sends progress every 15 s.
- The CLI first sends `server/discover`; the tool answers JSON-RPC `-32601` and the CLI goes on with
  `initialize`.

### Buttons and outcomes

| Event | Answer to the CLI | Message edit | Job |
|---|---|---|---|
| ✅ Allow once | allow, this one call | `→ ✅ Allowed once` | runs on |
| ❌ Deny | deny; "don't work around it; go on without it or end BLOCKED naming the call" | `→ ❌ Denied` | the model decides (usually BLOCKED) |
| ⛔ Deny + stop | deny + `interrupt` | `→ ⛔ Denied, task stopped` | BLOCKED `stopped by you on Telegram after denying …`; the chain pauses (`continue` / `skip`) |
| No tap in time (`CTC_PERMISSION_TIMEOUT_MINUTES`, default 15) | deny | `→ ⌛ No answer in 15 min, denied` | the model decides |
| Run ends first (cancel, timeout, crash, abort) | deny | `→ The run ended before an answer` | – |
| Telegram unreachable | deny at once (requests are not queued in the outbox) | – | the model decides |

Nothing is remembered: every request is asked again (no "allow always" in v1, D43). `status` shows
`🔐 Waiting for your tap: Bash(…)`. The job's wall-clock timeout keeps running while it waits.
`CTC_PERMISSION_TIMEOUT_MINUTES=0` turns the buttons off (`--permission-prompts none`, as before), and so
does a socket path over 107 bytes (the 🟢 message says so).

The view on the phone: the tool name, then the command (Bash) or the path/URL plus the other fields as
compact JSON, cut at 700 / 300 characters with the full length shown, bidi/zero-width/control characters
replaced by `�`, then redacted like every other message. Bash calls also show the model's `description`
as `Why:`.

### Hard deny list (never asked)

Two layers, so neither a tap nor a project's allowlist can open these (deny rules win over allow rules):

| What | `--disallowedTools` rule on every run | Check in the tool (and again in the bot) |
|---|---|---|
| `~/.ssh`, `~/.config/ctc`, `$CTC_DATA_DIR`, the env file | `Read(<path>/**)`, `Edit(<path>/**)` | any path that resolves there (symlinks too), in file tools and in Bash words |
| `.env` files | `Read(**/.env)`, `Read(**/.env.*)`; these also stop `cat .env` / `head .env` (verified) | a `.env` / `.env.*` name in file tools and in Bash words |
| Force-push | `Bash(git push --force*)`, `Bash(git push -f*)`, `… * --force*`, `… * -f*`, `… +*` | `git push` with `--force*`, `f` in a short-flag cluster, or a `+refspec`, also after `cd`, `VAR=`, `sudo` |
| `rm -r` outside the project | – | a recursive `rm` whose target resolves outside the project (after `cd`), is the project itself, or can't be resolved (`$VAR`) |
| The permission tool itself | – | `mcp__ctc__*` |

Limits: the Bash check is best effort (`grep -r key ~` reads `~/.ssh` without naming it). A command the
allowlist already approves never reaches the tool, so a broad allow rule (`Bash(rm:*)`) skips the `rm`
check; the deny rules still apply. `.env.example` is blocked too.

### Threat model

| Threat | What stops it | What is left |
|---|---|---|
| **Stolen phone or Telegram account** | Only `ALLOWED_USER_ID` in its private chat is obeyed (D6), so the thief needs the owner's account. A tap allows one call, never more. The hard deny list holds whatever is tapped: no keys, no `.env`, no CTC token or database, no force-push, no deletes outside the project. | The thief can approve other single calls for running tasks and start tasks. Response: end the other sessions in Telegram, stop the bot (`systemctl --user stop ctc`). Use Telegram's two-step verification. |
| **Spoofed callbacks** | The guard drops updates from anyone else and from groups, before any handler. Telegram delivers callback data only from buttons the bot sent. The data is a random 96-bit request id plus an action; it works only while that request is open and only on its own message. Anything else gets "This request is no longer open." | – |
| **Prompt injection from repo content asking for permissions** | The owner sees the exact command, cleaned of characters that disguise text, with its full length; the model's reason is shown separately as `Why:`. The hard deny list can't be tapped open. Allow is once only. Run rule 3 says to ask only for what the task needs. | A convincing request can still fool the owner. Judge the command, not the reason; use ⛔ Deny + stop when in doubt. |
| **Other local users and processes** | No network listener. The socket is 0600 inside a 0700 folder. Each run has a random token, revoked when the run ends; requests with another token are denied without asking. | Processes of the same user (including a task's allowed commands) can read the token from the `claude` command line and send requests. Those only reach the owner's phone, and allowing one permits nothing, because no real tool call waits on it. Same-user code is trusted by design. |
| **Repo code inside the permission tool** | It runs as `python -I`: the project folder (its cwd) is not on `sys.path`, `PYTHON*` variables are ignored. | – |
| **Bot or Telegram down** | Every failure path is a deny: no socket, a bad reply, no message sent, no answer in time. | – |
