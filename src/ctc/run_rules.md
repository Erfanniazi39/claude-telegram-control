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
