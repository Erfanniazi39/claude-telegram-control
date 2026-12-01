# Decisions (D1–D47 are in the vault note "CTC · Decisions Log"; newer ones are here, newest at the bottom)

**D48 · 2026-12-01 · Menu rules** (task 13)
- A table without a Status column keeps D29's start point (after the last CTC-finished task), so `next` can't jump back to task 01.
- If CTC finished a task but the table disagrees, `next` refuses and the confirm screen warns.
- Automatic chains skip open tasks and unmet dependencies; a hand-picked task runs with a warning.
- Start is refused if anything shown changed. Skip, Continue and Cancel act at once; only Clear asks.

**D49 · 2026-12-01 · Expired usage figures, ping script copy** (task 14)
- A window whose reset time has passed shows "reset", not the old percentage; with no reset time the figure gets "as of <date>". Why: a stale 91% was shown when the real value was 2%. Alternative: drop the window silently.
- ctc-ping runs a copy of its script in `~/.local/bin`, so it still alerts when the repo's drive isn't mounted. Cost: recopy after script changes.

**D50 · 2026-12-01 · `acceptEdits` stays the default permission mode** (owner, closes the task 02 question)
- Runs may create and edit files inside the project folder without asking; everything else outside the allowlist goes to 🔐 buttons, and the hard deny list (D42) always applies. Why: tasks write dozens of files, so per-edit approval would stall chains; every change lands in a git commit and can be reverted. Alternative: `manual` for all projects (still available per project via `permission_mode: manual`).

**D51 · 2026-12-01 · What the 📊 token line counts** (task 15)
- Tokens = the result lines' `usage`, summed over every result line and launch; subagent tokens are not included. Why: `usage` is the only per-launch figure. Alternative: `modelUsage` (includes subagents) is a running total that carries over `--resume`, and when it restarts is unknown.
- Usage deltas: the first and latest `rate_limit_event` utilization the job saw, written as they arrive. They measure the account's windows, so other use in that time counts too.
