# Claude Telegram Control (CTC)

A self-hosted Telegram bot that runs Claude Code tasks headless (`claude -p`) for any registered
project, using each task's model and effort, and reports results back to Telegram.
Design: Proactive vault note "CTC · Architecture & Plan" (and `docs/architecture.md` once task 02 is done).

## Where things live
| What | Where |
|---|---|
| Tracker | Proactive project "Claude Telegram Control" (id `cmx1ib9xu006v4dqgwvka1gv2`) |
| Current status | "📍 Project State" block at the top of the project description |
| Task prompts | Proactive knowledge prompts "01 · …" to "12 · …" (ids in the table below) |
| Design, protocol, setup, decisions | Vault category "Claude Telegram Control" (notes titled "CTC · …") |
| Task results | 📋 Report section inside each Proactive task |
| Background research | `docs/telegram-bot-knowledge-archive.md` (§4–§7 assumed Channels; superseded by Decisions Log D2) |

## Task table
| # | Task | Model | Effort | Advisor | Prompt id | Task id | Depends |
|---|------|-------|--------|---------|-----------|---------|---------|
| 01 | P1: Project scaffolding | Sonnet | low | – | cmx1ii1hv00834dqgaj5dr70d | cmx1igkt900734dqg1s2qm0oe | – |
| 02 | P1: Architecture & Claude CLI verification | Opus | high | – | cmx1ii27700894dqg5gzjngok | cmx1iglk200764dqg8bd8kock | 01 |
| 03 | P1: Claude runner | Opus | medium | – | cmx1ii2x3008f4dqgk0ua8dhf | cmx1igmbo00794dqgn6voohod | 02 |
| 04 | P1: Telegram bot core | Sonnet | medium | Opus | cmx1ii3p3008l4dqg98aax08h | cmx1igmz8007c4dqgo3oipy2e | 01, 03 |
| 05 | P2: Project registry & task-table parser | Sonnet | medium | – | cmx1ii4d4008s4dqg52ob7qhd | cmx1ignub007f4dqgeddj16at | 01 |
| 06 | P2: Job queue & task chains | Opus | high | – | cmx1ii513008y4dqgokpbenai | cmx1igog6007i4dqgjqb2xtpy | 03, 04, 05 |
| 07 | P2: Questions & answer flow | Sonnet | medium | Opus | cmx1ij7dv00944dqg3e8l6i89 | cmx1igp3l007l4dqg1fcpw0ow | 06 |
| 08 | P3: Retry & resume after errors and usage limits | Opus | high | – | cmx1ij82g009b4dqggiyhyfor | cmx1igprm007o4dqg35woinky | 06 |
| 09 | P3: End-to-end test on a real project & hardening | Sonnet | medium | – | cmx1ij8no009h4dqg10b4n00m | cmx1igqfw007r4dqg9rprvilr | 07, 08 |
| 10 | P4: Permission approval buttons on phone | Opus | high | – | cmx1ij9cs009n4dqgmep74pby | cmx1igqzt007u4dqgb95wy22a | 09 |
| 11 | P4: Watchdog & evening digest | Sonnet | low | – | cmx1ij9yv009u4dqgwmeci8d9 | cmx1igrok007x4dqgc6i1hxj4 | 09 |
| 12 | P4: New-project onboarding docs & templates | Haiku | low | – | cmx1ijajw00a04dqggphva4pt | cmx1igs9q00804dqg0ryrg0em | 09 |

Pro usage: don't run two Opus·high tasks (02, 06, 08, 10) in the same 5-hour window.

## Task workflow ("run task NN")
1. **Fetch:** find NN in the table → `knowledge_prompt_get` (prompt id) → `task_get` (task id).
   If the session's model/effort differs from the row, tell the user before starting.
2. **Dependencies:** every task in "Depends" must be DONE in Proactive. If not, stop and say so.
3. **Status:** move the task to IN_PROGRESS.
4. **Orient with graphify** before reading code: `graphify query "<what this task touches>"`, plus
   `graphify explain` / `graphify path` for specific pieces (see the graphify section below). Only
   open raw files once the graph has shown you where to look. (Before task 01 builds the graph, skip this.)
5. **Advisor** (rows with "Opus"): write a short plan, spawn an Opus subagent (Agent tool,
   model "opus") to review it, apply the feedback or log why not in "CTC · Decisions Log".
6. **Work** inside the task's scope. Write tests alongside the code.
7. **Verify:** `uv run ruff check .` and `uv run pytest` pass; report real numbers.
   Then run `graphify update .` so the graph includes the new code.
8. **Commit and push:** commit with the subject `NN: <task title>`, then `git push` (remote `origin`,
   branch `main`). If the push fails, say so in the report. Never force-push.
9. **Report:** write the 📋 Report into the task (format below). Required, not optional.
10. **Status:** DONE, REVIEW (questions for the user, listed in the report) or BLOCKED (reason).
11. **Project State:** update the "📍 Project State" block in the project description
    (phase, last task, next task, open questions, date). Read the description first; it gets replaced.
12. **Decisions:** add design choices to the vault note "CTC · Decisions Log" (Dn · date · decision · why · alternatives).
13. Finish with a short summary for the user and the name of the next task.

## Task report (inside the task)
`task_get`, then `task_update` with the full description: keep the existing top part (model line,
task text) and append, after an `<hr>`, a `<h2>📋 Report</h2>` section in this order:
1. Small table: Status · Commit hash + files/lines changed · Model · Effort **actually used** in this session · Pushed yes/no
2. `<h3>What was built</h3>`: 2–4 sentences in plain language
3. `<h3>Key files</h3>`: list
4. `<h3>How to run</h3>`: commands, if anything new can be run
5. `<h3>Tests &amp; checks</h3>`: real numbers (tests passed/failed, lint, live checks)
6. `<h3>Decisions</h3>`: choices made and why
7. `<h3>⚠️ Needs your input</h3>`: questions for the owner, each highlighted with
   `<mark data-color="#fef3c7" style="background-color: #fef3c7">`; write "Nothing." if none
8. `<h3>Left over</h3>`: known gaps, follow-ups, risks

## graphify
This project keeps a knowledge graph in `graphify-out/` (git-ignored, rebuilt locally). Task 01 builds it first.
- For codebase questions, first run `graphify query "<question>"` when `graphify-out/graph.json` exists.
  Use `graphify path "<A>" "<B>"` for relationships and `graphify explain "<concept>"` for focused concepts.
- If `graphify-out/wiki/index.md` exists, use it for broad navigation instead of raw source browsing.
- Read `graphify-out/GRAPH_REPORT.md` only for broad architecture review or when query/path/explain aren't enough.
- After modifying code, run `graphify update .` to keep the graph current (AST-only, no API cost).

## Rules
- Never print, log or commit secrets (bot token, `~/.config/ctc/.env`). Use placeholders in examples.
- Never use `--dangerously-skip-permissions`, force-push, or broad deletes.
- Proactive rich-text fields are HTML (not Markdown). Updates replace the whole field.
- If a vault note turns out wrong, fix it and log the change.
- Stay inside the task's scope; note extra ideas as follow-ups in the report.
