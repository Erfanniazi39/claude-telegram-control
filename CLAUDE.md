# Claude Telegram Control (CTC)

A self-hosted Telegram bot that runs Claude Code tasks headless (`claude -p`) for any registered
project, using each task's model and effort, and reports results back to Telegram.
Design: Proactive vault note "CTC · Architecture & Plan" (and `docs/architecture.md` once task 02 is done).

## Where things live
| What | Where |
|---|---|
| Tracker | Proactive project "Claude Telegram Control" (id `cmx1ib9xu006v4dqgwvka1gv2`) |
| Current status | "📍 Project State" block at the top of the project description |
| Task prompts | Proactive knowledge prompts "01 · …" to "15 · …" (ids in the table below) |
| Design, protocol, setup | Vault category "Claude Telegram Control" (notes titled "CTC · …") |
| Decisions | `docs/decisions.md` (D48 on); D1–D47 in the vault note "CTC · Decisions Log" |
| Task results | 📋 Report section inside each Proactive task |
| Background research | `docs/telegram-bot-knowledge-archive.md` (§4–§7 assumed Channels; superseded by Decisions Log D2) |

## Vault notes (fetch by id with `knowledge_resource_get`)
| Note | Id | Read when |
|---|---|---|
| CTC · Architecture & Plan | cmx1ilb6600a84dqguhwxlwhr | Only if the prompt names it and `docs/architecture.md` doesn't exist yet |
| CTC · Telegram Protocol | cmx1ilc0k00ac4dqg0m07l7el | Only if the prompt names it (bot commands / reply formats) |
| CTC · Decisions Log | cmx1iletz00aw4dqgg0bu1q2l | Only if the prompt names it (D1–D47; new ones go to `docs/decisions.md`) |
| CTC · New Project Onboarding | cmx1ilfew00b04dqgt166hvbt | Task 12 only |
| CTC · Setup Guide | cmx1ildg300an4dqg4600vzsl | Never in a task session (it's for the human) |
| CTC · Model & Effort Guide | cmx1ilclw00ah4dqgh6uctgzl | Never in a task session (same info as the table below) |
| CTC · Task Workflow & Process | cmx1ile4t00as4dqg8ekf8b9y | Never in a task session (same info as this file) |

## Proactive token rules (important: Proactive responses are large)
- **Read only what this task needs.** Fetch the task's prompt and the task itself, then only the
  vault notes the prompt explicitly lists under "Read first". Don't read other notes, other
  prompts, other tasks or the project description "for context".
- **Fetch by id, never by listing.** All ids are in the tables in this file. Never call
  `knowledge_prompts_list`, `knowledge_resources_list`, `tasks_list`, `projects_list` or
  `knowledge_categories_list` during a task.
- **Prefer repo files over vault notes.** Once a `docs/` file covers a topic (e.g.
  `docs/architecture.md` after task 02), read the repo file, not the vault note.
- **Read each thing once.** Keep the `task_get` result from step 1 and reuse it for the report.
  Don't re-read after an update; a successful update response is enough.
- **Dependencies:** check only the tasks listed in "Depends" (one `task_get` each, status only).
- **Keep writes small:** report ≈150–250 words; Project State block stays ≤ 8 lines; one
  decision entry ≈ 3–5 lines. Only change the part you need; keep the rest byte-for-byte.
- **Don't use** `knowledge_search`, `vector_ask` or `task_context_pack_get` (they returned 404 in
  the NBA project and waste a call).

## Task table
| # | Task | Model | Effort | Advisor | Prompt id | Task id | Depends | Status |
|---|------|-------|--------|---------|-----------|---------|---------|--------|
| 01 | P1: Project scaffolding | Sonnet | low | – | cmx1ii1hv00834dqgaj5dr70d | cmx1igkt900734dqg1s2qm0oe | – | done |
| 02 | P1: Architecture & Claude CLI verification | Opus | high | – | cmx1ii27700894dqg5gzjngok | cmx1iglk200764dqg8bd8kock | 01 | done |
| 03 | P1: Claude runner | Opus | medium | – | cmx1ii2x3008f4dqgk0ua8dhf | cmx1igmbo00794dqgn6voohod | 02 | done |
| 04 | P1: Telegram bot core | Sonnet | medium | Opus | cmx1ii3p3008l4dqg98aax08h | cmx1igmz8007c4dqgo3oipy2e | 01, 03 | done |
| 05 | P2: Project registry & task-table parser | Sonnet | medium | – | cmx1ii4d4008s4dqg52ob7qhd | cmx1ignub007f4dqgeddj16at | 01 | done |
| 06 | P2: Job queue & task chains | Opus | high | – | cmx1ii513008y4dqgokpbenai | cmx1igog6007i4dqgjqb2xtpy | 03, 04, 05 | done |
| 07 | P2: Questions & answer flow | Sonnet | medium | Opus | cmx1ij7dv00944dqg3e8l6i89 | cmx1igp3l007l4dqg1fcpw0ow | 06 | done |
| 08 | P3: Retry & resume after errors and usage limits | Opus | high | – | cmx1ij82g009b4dqggiyhyfor | cmx1igprm007o4dqg35woinky | 06 | done |
| 09 | P3: End-to-end test on a real project & hardening | Sonnet | medium | – | cmx1ij8no009h4dqg10b4n00m | cmx1igqfw007r4dqg9rprvilr | 07, 08 | done |
| 10 | P4: Permission approval buttons on phone | Opus | high | – | cmx1ij9cs009n4dqgmep74pby | cmx1igqzt007u4dqgb95wy22a | 09 | done |
| 11 | P4: Watchdog & evening digest | Sonnet | low | – | cmx1ij9yv009u4dqgwmeci8d9 | cmx1igrok007x4dqgc6i1hxj4 | 09 | done |
| 12 | P4: New-project onboarding docs & templates | Haiku | low | – | cmx1ijajw00a04dqggphva4pt | cmx1igs9q00804dqg0ryrg0em | 09 | done |
| 13 | P5: Button menus | Sonnet | medium | Opus | cmx1xyn1400dv4dqgbzcowpea | cmx1xz16400e24dqgkbz79zpq | 11, 12 | done |
| 14 | P5: Polish & follow-ups | Sonnet | low | – | cmx4h1e9n02im4dqgs4ies16g | cmx4h1j8b02it4dqgi9fsrbv0 | 13 | done |
| 15 | P5: Token & usage per task | Sonnet | medium | – | cmx4i9gsl02r44dqg9f8dh5ri | cmx4i9n7k02rb4dqgfl45vx4e | 14 | in progress |

Pro usage: don't run two Opus·high tasks (02, 06, 08, 10) in the same 5-hour window.

## Task workflow ("run task NN")
1. **Fetch:** find NN in the table → `knowledge_prompt_get` (prompt id) → `task_get` (task id).
   If the session's model/effort differs from the row, tell the user before starting.
2. **Dependencies:** every task in "Depends" must be DONE in Proactive. If not, stop and say so.
3. **Status:** move the task to IN_PROGRESS. Right after **every** Proactive status change, set the
   same value in the task table's Status column (`todo`, `in progress`, `review`, `done`, `blocked`)
   and commit it with the task (D46).
4. **Orient with graphify** before reading code: `graphify query "<what this task touches>"`, plus
   `graphify explain` / `graphify path` for specific pieces (see the graphify section below). Only
   open raw files once the graph has shown you where to look. (Before task 01 builds the graph, skip this.)
5. **Advisor** (rows with "Opus"): write a short plan, spawn an Opus subagent (Agent tool,
   model "opus") to review it, apply the feedback or log why not in `docs/decisions.md`.
6. **Work** inside the task's scope. Write tests alongside the code.
7. **Verify:** `uv run ruff check .` and `uv run pytest` pass; report real numbers.
   Then run `graphify update .` so the graph includes the new code.
8. **Commit and push:** commit with the subject `NN: <task title>`, then `git push` (remote `origin`,
   branch `main`). If the push fails, say so in the report. Never force-push.
9. **Report:** write the 📋 Report into the task (format below). Required, not optional.
10. **Status:** DONE, REVIEW (questions for the user, listed in the report) or BLOCKED (reason).
    Mirror it in the table (step 3), then commit and push that change.
11. **Project State:** update the "📍 Project State" block in the project description
    (phase, last task, next task, open questions, date). Read the description first; it gets replaced.
12. **Decisions:** append design choices to `docs/decisions.md` (Dn · date · decision · why · alternatives)
    and commit it. D1–D47 are in the vault note "CTC · Decisions Log"; don't rewrite that note.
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
