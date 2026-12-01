# Task table block (copy into the project's CLAUDE.md)

Put this under a heading that contains the words "Task table". The bot reads the first table under
such a heading and nothing else. Replace the `<…>` ids with the real ids from Proactive.

## Task table

| # | Task | Model | Effort | Advisor | Prompt id | Task id | Depends | Status |
|---|------|-------|--------|---------|-----------|---------|---------|--------|
| 01 | P1: Project scaffolding | Sonnet | low | – | `<prompt id 01>` | `<task id 01>` | – | done |
| 02 | P1: Architecture & CLI check | Opus | high | – | `<prompt id 02>` | `<task id 02>` | 01 | todo |
| 03 | P2: Feature after 02 | Sonnet | medium | Opus | `<prompt id 03>` | `<task id 03>` | 01, 02 | blocked |

## Column rules

| Column | Required | Meaning |
|--------|----------|---------|
| `#` | yes | Task number, 1–999, unique. Dependencies refer to it. |
| `Task` | yes | Title. A `P1:` / `P2:` … prefix is the phase (the button menus group by it). |
| `Model` | yes | `Opus`, `Sonnet` or `Haiku` (with or without a version, e.g. `Sonnet 5.5`). A typo rejects the whole table. |
| `Effort` | yes | `low`, `medium`, `high`, `xhigh` or `max`. |
| `Advisor` | no | Free text, `–` or empty. Informational for the human and the task prompt. |
| `Prompt id` | no | Proactive prompt id. The bot uses it to start the task. |
| `Task id` | no | Proactive task id. Lets the bot read the live status. |
| `Depends` | no | Plain list of numbers, e.g. `01` or `01, 03`. No ranges like `01-03`. |
| `Status` | no | `todo`, `in progress`, `review`, `done` or `blocked`. Same meaning as the Proactive statuses. |

Rules that make the parser reject the table:

- Every row must have exactly as many cells as the header.
- The header must contain `#`, `Task`, `Model` and `Effort` (matched by name, case-insensitive).
- A column name may not appear twice; a task number may not appear twice.
- Empty cells (`–`) are fine for optional columns.
