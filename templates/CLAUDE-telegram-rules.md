# Telegram run rules (copy into the project's CLAUDE.md)

Keep this block short. The bot appends its own run rules (`src/ctc/run_rules.md`) to every run and asks
for a structured result, so this block only adds project-specific points.

## Telegram runs

- Never print secrets: `.env` files, tokens or keys.
- If the owner must decide something before the work can go on: finish what is safe, list the
  questions in the report and end with status REVIEW.
- If a tool call is denied or something blocks you: stop with status BLOCKED and name the blocked
  tool call.
