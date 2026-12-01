# Adding a project to CTC

About 10 minutes per project. The bot reads a project's tasks only from the task table in its
`CLAUDE.md`. Proactive stays the source of truth; the table mirrors the ids and the Status column.

Templates live in `templates/`:

| File | Goes into |
|------|-----------|
| `CLAUDE-task-table.md` | the project's `CLAUDE.md` (Task table) |
| `CLAUDE-task-workflow.md` | the project's `CLAUDE.md` (task workflow) |
| `CLAUDE-telegram-rules.md` | the project's `CLAUDE.md` (short Telegram rules) |
| `settings.allowlist.json` | the project's `.claude/settings.json` |

## Steps

1. **Create the Proactive project and its tasks and prompts.** One task per step, each with its own
   prompt (model, effort, advisor and "Depends on" in the prompt text). Note each prompt id and task id.
2. **Make sure the project is a git repo with a `CLAUDE.md`.**
3. **Register it** in `~/.config/ctc/projects.yaml` with `name`, `path`, `aliases` and
   `timeout_minutes`. Unknown keys are rejected. The file is re-read on every command.
4. **Add the task table** from `CLAUDE-task-table.md` to `CLAUDE.md`. Fill in one row per task:
   `#`, `Task`, `Model`, `Effort` (required), then `Advisor`, `Prompt id`, `Task id`, `Depends`,
   `Status` (optional). Model and effort must be spelled as in the table: `Opus`, `Sonnet`, `Haiku`;
   `low`, `medium`, `high`, `xhigh`, `max`.
5. **Add the task workflow** from `CLAUDE-task-workflow.md`. It includes the line "after setting the
   Proactive task status, set the same value in the table's Status column and commit it".
6. **Add the Telegram rules** from `CLAUDE-telegram-rules.md` (keep it short; the bot adds its own rules).
7. **Add the allowlist** from `templates/settings.allowlist.json` as `.claude/settings.json`, and adapt
   it (see below).
8. **Trust the folder once.** Open Claude Code in the project folder and accept the trust prompt. Without
   it, the allowlist is ignored and the bot warns about it.
9. **Check from the phone:** `tasks <name>` should list every task with model · effort.
10. **Run one trivial task first**, then the real ones.

## What each allowlist entry is for

| Entry | Why a task needs it |
|-------|---------------------|
| `Bash(uv run:*)` | Runs the project's checks (`uv run pytest`, `uv run ruff check .`). Replace with the project's own command if it uses something else. |
| `Bash(git add:*)`, `Bash(git commit:*)` | Commits the work. Each task ends with a commit. |
| `Bash(git push:*)` | Pushes to `origin`. Remove it if a project should never push from Telegram runs. |
| `Bash(git status:*)`, `Bash(git diff:*)`, `Bash(git log:*)` | Reads the state (needed for resumed runs). |
| `mcp__proactive__*` | Reads prompts and tasks and writes the report and status. Without it the task cannot fetch its prompt. |
| deny `Bash(git push --force:*)`, `Bash(git push -f:*)` | Force-pushes are never allowed. |
| deny `Bash(rm -rf:*)` | No broad deletes. |

Allow only what the project's tasks really need. A call outside the list is sent to the owner's
phone for approval and is denied if there is no answer.

## Common mistakes

| Symptom | Cause | Fix |
|---------|-------|-----|
| `projects` shows ⚠️ and the table is not read | Heading does not contain "Task table", or the header lacks `#`, `Task`, `Model` or `Effort` | Use the heading "Task table" and the exact column names |
| Table rejected with "unknown model" | Model typo, e.g. `Sonet` | Use `Opus`, `Sonnet` or `Haiku` |
| Table rejected with "N cells, the header has M" | A row is missing a cell (`–` still counts) | Every row needs one cell per header column |
| Table rejected with "invalid Depends" | A range such as `01-03` | Write `01, 02, 03` |
| Run ends BLOCKED on a tool call | Its allowlist entry is missing | Add the entry to `.claude/settings.json` and run again |
| Run asks nothing, or the allowlist warning appears | Folder not trusted in Claude Code | Open the folder once and accept the trust prompt |
| Bot suggests the wrong next task | Status column not updated after a task | Set the Status in the table and commit it with the task |

## What the bot reads

The parser reads `#`, `Task`, `Model`, `Effort`, `Advisor`, `Prompt id`, `Depends` and `Status`
(`todo`, `in progress`, `review`, `done`, `blocked`). `Status` and `Depends` drive the menu icons and
`next`. `Task id` is not read; it is for the project's own workflow. Proactive stays the source of
truth, so keep Status in step with it.
