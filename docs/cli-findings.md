# Claude CLI findings (print mode)

Verified on **Claude Code 2.1.332**, Linux, Claude Pro login (OAuth, no API key), 2026-11-29.
All probes ran in a throwaway folder (`/tmp/ctc-cli-test`, an empty git repo), mostly with
`--model haiku`. About 30 runs, ≈ $0.5 notional cost (Pro plan, so not billed per call).

Outputs are trimmed. `…` marks removed parts. Session ids are examples.

**Summary for the runner (task 03)**

| Question | Answer |
|---|---|
| JSON result fields | See §1. Use `is_error` + `terminal_reason`, **not** `subtype` (an API error still says `"subtype": "success"`). |
| `--model` | Aliases (`haiku`, `sonnet`, `opus`) and full ids both work. A bad model fails fast: exit 1, `api_error_status: 404`. |
| `--effort` | Accepted in print mode (`low medium high xhigh max`). A bad value is **ignored with a warning** on stderr, so CTC must validate it. |
| `--session-id` / `--resume` | Both work in print mode. We can choose the id up front. Resume keeps context, also after SIGTERM mid-tool, also with another model, also from another cwd. |
| `--append-system-prompt` | Works with `-p`. Recorded once per session and reused on resume (`--system-prompt-snapshot on` is the default). |
| Not-allowed tool | Denied automatically. Run continues, ends `is_error: false`; the call is listed in `permission_denials`. MCP tools are denied too unless allowlisted. |
| Network error | ~3 min of built-in retries, then exit 1, `is_error: true`, `terminal_reason: "api_error"`, `api_error_status: null`. |
| Usage limit | **Verified 2026-11-29 (task 08):** a `rejected` `rate_limit_event` with `resetsAt`, then exit 1, `is_error: true`, `api_error_status: 429`, `api_error: "usage_limit_reached"`, text `You've hit your 5-hour limit · resets 3:10pm (Asia/Tehran)`, 0 tokens, $0. See §6. |
| Structured output | `--json-schema` works; adds a top-level `structured_output` field. Worked 4/4, incl. with `--resume` and after a permission denial. |
| Max turns / timeout | `--max-turns N` exists (hidden from `--help`). `--max-budget-usd` exists. **No wall-clock timeout flag**: CTC must enforce it. |
| stdin | Without a stdin pipe, a backgrounded run waits 3 s and warns. Always pass `stdin=DEVNULL` (`< /dev/null`). |

---

## 1. JSON output fields

```bash
claude -p "say hi" --model haiku --output-format json
```

Exit 0, ≈ 6 s wall time. Single JSON object on stdout:

```json
{
  "type": "result",
  "subtype": "success",
  "is_error": false,
  "result": "Hi! What can I help you with …",
  "session_id": "75200166-5a80-4a56-822d-a6565848b66a",
  "num_turns": 1,
  "stop_reason": "end_turn",
  "terminal_reason": "completed",
  "api_error_status": null,
  "duration_ms": 2951,
  "duration_api_ms": 2803,
  "total_cost_usd": 0.00330804,
  "usage": {"input_tokens": 2, "output_tokens": 62,
            "cache_creation_input_tokens": 15912, "cache_read_input_tokens": 9444,
            "output_tokens_details": {"thinking_tokens": 0}, "service_tier": "standard", …},
  "modelUsage": {"claude-haiku-5-5": {"inputTokens": 2, "outputTokens": 62, "costUSD": 0.0033,
                 "contextWindow": 1000000, "maxOutputTokens": 128000, …}},
  "permission_denials": [],
  "subagent_stats": {"spawned": 0, …},
  "safety_stops": 0,
  "fast_mode_state": "off",
  "ttft_ms": 2884,
  "uuid": "8cfb8470-…",
  "result_index": 0,
  "queued_turn_count": 0,
  "credential_expires_at": "2026-12-25T…"
}
```

**Token counts across result lines and resumes** (checked 2026-12-01, CLI 2.1.333, haiku):
- One process can print **more than one `result` line** (seen after a subagent that ran in the background).
- `usage` covers only its own result line's part, and only the **main conversation** (no subagent tokens).
  A launch's tokens = the sum over its result lines.
- `modelUsage` and `total_cost_usd` include subagents and are **running totals**, also across `--resume`
  (second launch: cost 0.00755 → 0.00802). CTC sums `total_cost_usd` per launch into `jobs.cost_usd`, so a
  resumed job's notional cost is too high. Whether the totals carry over after another session has run in
  the same folder was not checked.
- `rate_limit_event` appeared once per launch in these short runs; its utilization is under
  `unifiedWindows` (no top-level `utilization` while `allowed`).

Fields CTC uses: `usage` (4 token counts, §above), `is_error`, `subtype`, `terminal_reason`, `api_error_status`, `result`,
`structured_output` (§7), `session_id`, `num_turns`, `duration_ms`, `total_cost_usd`,
`permission_denials`, `errors` (present on `error_*` subtypes), `modelUsage` keys (actual model ids).

Values seen for the outcome fields:

| Case | exit | `subtype` | `is_error` | `terminal_reason` | `api_error_status` |
|---|---|---|---|---|---|
| Normal | 0 | `success` | false | `completed` | null |
| Unknown model | 1 | `success` | **true** | `api_error` | 404 |
| Connection refused | 1 | `success` | **true** | `api_error` | null |
| `--max-turns` hit | 1 | `error_max_turns` | true | `max_turns` | – |
| `--max-budget-usd` hit | 1 | `error_max_budget_usd` | true | `budget_exhausted` | – |
| Tool denied | 0 | `success` | false | `completed` | null |

`--output-format stream-json --verbose` prints one JSON object per line. The last line is the same
`result` object as above. Earlier lines include:

- `{"type":"system","subtype":"init", "session_id", "model", "permissionMode", "cwd", "tools",
  "mcp_servers", "claude_code_version", "per_turn_effort_active", …}` (first line; `effort` is null even
  with `--effort low`, so effort can't be confirmed from output)
- `{"type":"assistant", …}` / `{"type":"user", …}` messages (tool calls and results)
- `{"type":"rate_limit_event", "rate_limit_info": {…}}` (§6)

## 2. `--model` and `--effort`

```bash
claude -p "reply with just: ok" --model claude-haiku-5-5 --output-format json   # exit 0, modelUsage: claude-haiku-5-5
claude -p "reply with just: ok" --model sonnet --effort low --output-format json  # exit 0, modelUsage: claude-sonnet-5-5
claude -p "reply with just: ok" --model haiku --effort high  …                    # exit 0
claude -p "reply with just: ok" --model haiku --effort max   …                    # exit 0
claude -p "reply with just: ok" --model haiku --effort bogus …                    # exit 0 (!)
#   stderr: Warning: Unknown --effort value 'bogus' — ignoring it and using the default effort.
#           Valid values: low, medium, high, xhigh, max.
claude -p "reply with just: ok" --model not-a-model …                             # exit 1
#   result: "There's an issue with the selected model (not-a-model). It may not exist or you may
#            not have access to it. Run --model to pick a different model."
#   api_error_status: 404, terminal_reason: api_error, total_cost_usd: 0
#   stderr: [claude-code:unrecognized_model] {"model":"not-a-model","query_source":"sdk"}
```

Effort has an effect (indicative, one sample): the same reasoning prompt on haiku used 305 thinking
tokens at `--effort low` and 680 at `--effort max`. A trivial prompt used 0 at both levels.

→ The task table says `Sonnet` / `Opus` / `Haiku`; the runner lowercases it to the alias. CTC validates
effort against `low|medium|high|xhigh|max` itself, because the CLI silently falls back.

## 3. `--session-id` and `--resume`

```bash
U=$(python3 -c "import uuid;print(uuid.uuid4())")
claude -p "Remember this secret word: PELICAN-42. Reply only: noted" --model haiku --session-id $U --output-format json
#   exit 0, session_id == $U, result "noted"
claude -p "What was the secret word? Reply with only the word." --model haiku --resume $U --output-format json
#   exit 0, session_id == $U (same id, not a new one), result "PELICAN-42"
claude -p "And the word again, lowercase?" --model sonnet --effort low --resume $U …
#   exit 0, result "pelican-42" (model can change on resume)
cd /tmp && claude -p "secret word?" --model haiku --resume $U …
#   exit 0, result "PELICAN-42" (resume works from another cwd)
claude -p "hi" --model haiku --session-id $U …
#   exit 1, stdout empty, stderr: Error: Session ID <U> is already in use.
claude -p "hi" --model haiku --resume 00000000-0000-4000-8000-000000000000 …
#   exit 1, stdout empty, stderr: No conversation found with session ID: 00000000-…
```

**Resume after a crash.** Started a run with `--session-id`, allowed `Bash(echo *)` and `Bash(python3 *)`:
step 1 `echo ALPHA-STEP-DONE`, step 2 `python3 -c 'import time; time.sleep(92)'`, step 3 `echo GAMMA-STEP-DONE`.
Sent SIGTERM to `claude` 3 s into step 2:

- exit **143**, stdout **empty** (no result object), stderr empty
- the tool's child process was gone a second later (no orphan)
- `--resume` then answered: *"Step 1 finished and printed `ALPHA-STEP-DONE`; step 2 (the 92-second
  sleep) was interrupted with exit code 137 and did not finish, so step 3 never ran."*

→ Context survives a kill, including the interrupted tool call. A resumed run must re-check state
(git status) because it can't know which side effects of the killed tool happened.

Side notes: the Bash tool refuses a standalone `sleep N` ("blocked by the harness"); and `echo one > f`
counts as a file write, so `Bash(echo *)` does not allow it.

## 4. `--append-system-prompt`

```bash
claude -p "say hi" --model haiku --append-system-prompt 'Always end your final message with a line exactly of the form: CTC-RESULT: {"status":"DONE"}' --output-format json
#   result: "Hi there! …\n\nCTC-RESULT: {\"status\":\"DONE\"}"
```

Works. `--help` documents `--system-prompt-snapshot` (default `on`): the system prompt, including the
appended text, is recorded on the first request and reused on every resume "even when a later launch
passes different text", until compaction. So changing the run rules does not affect resumed sessions.

## 5. Permissions in print mode

`--permission-mode` choices in this version: `acceptEdits auto bypassPermissions manual dontAsk plan`
(`default` is still accepted and shows as `"permissionMode": "default"` in the init line).
`--permission-prompts host|none` (default `host`): `none` = "anything that would prompt is denied
automatically". `--permission-prompt-tool` is hidden from `--help` but accepted.
The user-level `~/.claude/settings.json` had no permission rules during these probes.

Prompt: *"Run exactly this Bash command: mkdir probe_dir . Then reply OK or DENIED."*

| Flags | exit | dir created | `permission_denials` |
|---|---|---|---|
| `--permission-mode manual` | 0 | no | `[mkdir probe_dir]` |
| `--permission-mode dontAsk` | 0 | no | `[mkdir probe_dir]` |
| `--permission-mode manual --permission-prompts none` | 0 | no | `[mkdir probe_dir]` |
| `--permission-mode acceptEdits` | 0 | **yes** | `[]` |
| `--permission-mode manual --allowedTools "Bash(mkdir*)"` | 0 | yes | `[]` |
| `--permission-prompt-tool mcp__nope__approve` (tool doesn't exist) | **1** | no | stdout empty; stderr `Error: MCP tool mcp__nope__approve (passed via --permission-prompt-tool) not found. Available MCP tools: …` |

Read-only commands (`uname -s`) ran in every mode without an allow rule.

The **Write tool** (prompt: *"Use the Write tool (not Bash) to create w.txt"*):

| Flags | file created | `permission_denials` |
|---|---|---|
| `--permission-mode manual` | no | `[Write]` |
| `--permission-mode manual --allowedTools Write` | yes | `[]` |
| `--permission-mode acceptEdits` | yes | `[]` |

Denial entry shape:

```json
"permission_denials": [
  {"tool_name": "Bash", "tool_use_id": "toolu_01…",
   "tool_input": {"command": "echo one > step1.txt && cat step1.txt", "description": "…"}}
]
```

The run does **not** fail: `is_error: false`, `terminal_reason: completed`. The model explains the denial
in `result` and stops. It did not try to work around it.

**MCP tools** (user-level MCP servers are loaded in `-p` runs):

| Flags | result |
|---|---|
| none | denied, `permission_denials: [mcp__proactive__me_get]` |
| `--allowedTools mcp__proactive__me_get` | called |
| `--allowedTools mcp__proactive` | called (server-wide rule works) |
| `--allowedTools "mcp__proactive__*"` | called |

→ A project's allowlist must include its tracker's MCP server, or the task workflow can't even fetch
its prompt.

## 6. Error shapes

**Network failure.** `HTTPS_PROXY=http://127.0.0.1:9` seemed **ignored** (the call succeeded). Most likely
the lowercase `https_proxy`, still pointing at the working proxy, won: in task 08 `claude` used the proxy
once *all* proxy variables (both cases) pointed at a local relay, and cutting the relay cut its network.
A dead API endpoint also works as a simulation:

```bash
ANTHROPIC_BASE_URL=http://127.0.0.1:9 claude -p "say hi" --model haiku --output-format json < /dev/null
#   exit 1 after 186 s (built-in retries with backoff)
#   {"type":"result","subtype":"success","is_error":true,
#    "result":"API Error: Connection refused — a firewall or proxy may be blocking it (ECONNREFUSED)",
#    "api_error_status":null,"terminal_reason":"api_error","stop_reason":"stop_sequence",
#    "num_turns":1,"duration_ms":182413,"total_cost_usd":0,"session_id":"eb586bd6-…"}
#   stderr empty
```

**Startup errors** (bad session id, missing prompt tool): exit 1, **stdout empty**, one-line message on
stderr. **Killed by signal:** exit 143 (SIGTERM), stdout empty.

**Usage limit** (could not trigger it; would need to burn the Pro window). What the CLI shows:

- `stream-json` emits this on every run (values from a real run, trimmed):

  ```json
  {"type": "rate_limit_event",
   "rate_limit_info": {
     "status": "allowed_warning", "resetsAt": 1796112000, "rateLimitType": "seven_day",
     "utilization": 0.76, "surpassedThreshold": 0.75, "isUsingOverage": false,
     "overageStatus": "rejected", "overageDisabledReason": "org_level_disabled",
     "unifiedWindows": {
       "five_hour": {"utilization": 0.2, "resetsAt": 1795952400, "status": "allowed"},
       "seven_day": {"utilization": 0.76, "resetsAt": 1796112000, "status": "allowed_warning",
                     "surpassedThreshold": 0.75}}}}
  ```

  `resetsAt` is Unix seconds. The CLI's own schema (from the binary) allows
  `status: allowed | allowed_warning | rejected` and
  `rateLimitType: five_hour | seven_day | seven_day_opus | seven_day_sonnet | seven_day_overage_included | overage`.
  It is built from the HTTP headers `anthropic-ratelimit-unified-status`, `-reset`, `-representative-claim`.
- **Verified on a real hit** (2026-11-29, task 08, haiku run on a Pro account whose 5-hour window was
  used up): the stream had `rate_limit_info` `{"status": "rejected", "rateLimitType": "five_hour",
  "resetsAt": 1795952400, "utilization": 1}` (the 7-day window said `allowed_warning`, 0.87), then 2 s
  after start the last line was:

  ```json
  {"type": "result", "subtype": "success", "is_error": true, "num_turns": 1,
   "terminal_reason": "api_error", "api_error_status": 429, "api_error_type": "rate_limit_error",
   "api_error": "usage_limit_reached", "api_error_origin": "first_party",
   "result": "You've hit your 5-hour limit · resets 3:10pm (Asia/Tehran)",
   "total_cost_usd": 0, "usage": {"input_tokens": 0, "output_tokens": 0,
   "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, …}, "duration_ms": 1222, …}
  ```

  Exit 1. A rejected request uses **no tokens**, so relaunching the waiting job to probe the limit costs
  no usage (architecture §7.1, D36). The text's `resets 3:10pm (Asia/Tehran)` matches `resetsAt`. Other
  strings in the binary (*"You've hit your session limit"*, *"Usage limit reached"*) stay matched too.

## 7. Structured output (`--json-schema`)

```bash
SCHEMA='{"type":"object","properties":{"status":{"type":"string","enum":["DONE","REVIEW","BLOCKED","FAILED"]},"summary":{"type":"string"},"questions":{"type":"array","items":{"type":"string"}},"commit":{"type":["string","null"]},"tests":{"type":["string","null"]}},"required":["status","summary","questions","commit","tests"],"additionalProperties":false}'
claude -p "Run the Bash command 'echo hello > note.txt' then report your outcome." --model haiku --json-schema "$SCHEMA" --output-format json
```

Exit 0. One extra top-level key, `structured_output`; `result` holds the same JSON as a string:

```json
"structured_output": {"status": "BLOCKED",
  "summary": "The command `echo hello > note.txt` was not run. Bash refused it before execution …",
  "questions": ["Do you want to approve the shell write to /tmp/ctc-cli-test/note.txt …?"],
  "commit": null, "tests": null},
"num_turns": 4, "permission_denials": [{…"echo hello > note.txt"…}]
```

| Probe | Valid `structured_output` |
|---|---|
| Tool call denied, then report | yes (`BLOCKED`, sensible question) |
| Plain greeting, `--output-format text` | yes (stdout is the JSON) |
| `--resume <that session>` + schema + an answer | yes (`DONE`) |
| Schema with `--output-format json`, trivial prompt | yes |

Cost: it is delivered through an extra tool turn (4 turns vs 2 for the same task without schema).
Runs that end on an error (`error_max_turns`, API error, kill) have no `structured_output`.

→ Evaluation: more reliable than parsing a free-text line (schema-validated, enum-checked, no regex),
and works on resume. Adopted as the result protocol in `docs/architecture.md`.

## 8. Max turns, budget, timeout

```bash
claude -p "Run these three Bash commands one at a time …" --model haiku --max-turns 1 --allowedTools "Bash(echo *)" --output-format json
#   exit 1: {"subtype":"error_max_turns","is_error":true,"terminal_reason":"max_turns","num_turns":2,
#            "stop_reason":"tool_use","errors":["Reached maximum number of turns (1)"],"result":""}
claude -p "Write a 300-word poem." --model haiku --max-budget-usd 0.0001 --output-format json
#   exit 1: {"subtype":"error_max_budget_usd","is_error":true,"terminal_reason":"budget_exhausted",
#            "errors":["Reached maximum budget ($0.0001)"],"total_cost_usd":0.0028}
```

- `--max-turns` works but is not listed in `--help`. Useful as a runaway guard.
- `--max-budget-usd` works; costs are notional on Pro, so CTC does not use it.
- No wall-clock timeout flag. The env var `API_TIMEOUT_MS` (seen in the binary) only limits one API
  request. CTC enforces a per-job timeout by killing the process group.

## Other notes

- `--bare` is unusable for CTC: it skips CLAUDE.md discovery and accepts only `ANTHROPIC_API_KEY`
  (no OAuth/Pro login).
- `--no-session-persistence` would break resume. Not used.
- `--fallback-model` would silently change the task's model. Not used.
- `-p` skips the workspace-trust dialog ("only use this in directories you trust"). Registered project
  folders are trusted by definition.
- `--include-partial-messages` is not needed; whole messages are enough for progress.
