# Task workflow block (copy into the project's CLAUDE.md)

Put this under a heading such as "Task workflow". The bot's Telegram runs follow it, and it keeps the
task table's Status column in step with Proactive.

## Task workflow ("run task NN")

1. **Fetch:** find NN in the task table. Fetch the prompt with `knowledge_prompt_get` (its prompt id)
   and the task with `task_get` (its task id). Fetch by id from the table; never list Proactive.
2. **Dependencies:** every task in "Depends" must be `done` (in Proactive and in the table). If not,
   stop and say so (BLOCKED).
3. **Status:** set the task to IN_PROGRESS in Proactive, and `in progress` in the table's Status column.
4. **Work** inside the task's scope. Write tests alongside the code.
5. **Verify:** run the project's checks (for example `uv run ruff check .` and `uv run pytest`) and
   report the real numbers.
6. **Commit and push:** commit with the subject `NN: <task title>`, then `git push` (branch `main`).
   Never force-push.
7. **Report:** write the report into the Proactive task (required).
8. **Status:** set the Proactive task to DONE, REVIEW or BLOCKED. At the end of every task, after updating
   the Proactive task status, set the same value in this table's Status column and commit it with the
   task. Use the same spelling as the table: `done`, `review` or `blocked`.
9. Finish with a short summary and the name of the next task.
