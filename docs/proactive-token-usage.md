# Why Claude Code sessions burn so many tokens with the Proactive MCP (and how to fix it)

## The problem

When a Claude Code session uses the Proactive MCP server (tasks, prompts, knowledge vault),
it uses far more tokens than the actual work needs. On a Claude Pro plan that means hitting the
usage limit much sooner: a task that should cost a little ends up spending a big part of the
5-hour window on tracker bookkeeping.

It looks like the session "reads every document at once", and in practice that's close to what
happens.

## Why it happens

It's both: partly how Proactive is built, partly how we set up our projects to use it. Claude
Code's normal MCP behaviour makes both worse.

### Proactive's side (we can't change it, only work around it)

1. **Responses are very verbose.** Every call returns much more than the field you asked for:
   `createdBy`, `updatedBy`, timestamps, the full category object repeated on every item, every
   tag as its own object with ids and dates. A create or update call echoes the whole record back.

2. **List calls are huge.** `knowledge_prompts_list`, `knowledge_resources_list` and `tasks_list`
   return every item with all that metadata. One prompts list can be so big it gets truncated.

3. **No "append" or partial edit.** Rich-text fields (task description, project description, vault
   notes) can only be replaced as a whole. To add a report or change one line, the session must
   read the full field and send all of it back, so each small change costs the field's size twice.

4. **No way to ask for fewer fields.** You can't request "just the status" or "just the title".
   Checking whether a dependency task is DONE returns the entire task.

5. **Broken endpoints.** `knowledge_search`, `vector_ask` and `task_context_pack_get` returned 404
   for us, which wastes calls and pushes sessions into listing everything instead of searching.

### Our side (fixable in CLAUDE.md and prompts)

6. **"Read first for context" lists.** Our prompts and CLAUDE.md told the session to read several
   vault notes before starting, and many of them repeated what CLAUDE.md already said. Sessions
   also tend to read related notes "to be safe" unless told not to.

7. **No ids for vault notes in CLAUDE.md.** Without the ids, a session lists everything to find a
   note. (Task and prompt ids were there; note ids weren't.)

8. **Growing documents in places that get rewritten in full.** We kept the decisions log as a
   vault note and a long about/goals/plan text inside the project description. Because of point 3,
   every new decision or project-state change re-sends all of it, and it keeps growing.

9. **Long reports and descriptions.** Every extra paragraph is paid for twice (read, then write
   back) on every update.

### Claude Code's side (normal for any MCP server)

10. **Everything stays in context.** Whatever a tool returns stays in the conversation for the
    rest of the session and gets processed again at every later step. That's true for all MCP
    tools, but it multiplies the cost of Proactive's large responses in long sessions.

### What could fix Proactive's side

If the Proactive developers added slimmer responses (no repeated metadata), field selection
(e.g. `fields=status,title`), an append/patch operation for rich-text fields, and working search,
most of points 1–5 would go away. Until then, the rules below reduce how often those costs are
triggered.

## How to fix it

Add rules like these to your project's `CLAUDE.md`:

### 1. Put every id in CLAUDE.md
A table with the task id and prompt id for every task, and the id of every vault note. Then the
session never needs a list call to find something.

### 2. Ban list calls during a task
> Never call `knowledge_prompts_list`, `knowledge_resources_list`, `tasks_list`, `projects_list`
> or `knowledge_categories_list` during a task. Fetch by id only.

### 3. Read only what the task needs
> Fetch the task's prompt and the task itself, then only the vault notes the prompt explicitly
> lists under "Read first". Don't read other notes, prompts, tasks or the project description
> "for context".

Also mark notes the session should never read (setup guides meant for humans, notes that
duplicate CLAUDE.md). Keep each prompt's "Read first" list short, or make prompts self-contained.

### 4. Prefer repo files over vault notes
Once a topic is written up in the repo (e.g. `docs/architecture.md`), the session reads the local
file, which is much cheaper than a vault note wrapped in JSON metadata.

### 5. Read each thing once
> Keep the `task_get` result from the start and reuse it for the report. Don't re-read after an
> update; a successful update response is enough.

### 6. Keep writes small
Short reports (≈150–250 words), a short project-state block (≤ 8 lines), short decision entries.
Change only the part you need and keep the rest exactly as it was.

### 7. Optional bigger wins
- **Slim the project description** down to just the small "project state" block, and move the
  long about/goals/plan text to a vault note that rarely changes. State updates get roughly 10×
  smaller.
- **Keep the decisions log in the repo** (`docs/decisions.md`) instead of a vault note. Appending
  becomes a cheap local edit instead of re-sending the whole log.
- **Hand bookkeeping to a cheap subagent:** let a Haiku subagent write the report, set the status
  and update project state, so the bulky JSON stays out of the main session.

## Copy-paste block for CLAUDE.md

```markdown
## Proactive token rules (important: Proactive responses are large)
- Read only what this task needs: the task's prompt, the task itself, and only the vault notes
  the prompt lists under "Read first". No extra reading "for context".
- Fetch by id, never by listing. All ids are in the tables in this file. Never call
  knowledge_prompts_list, knowledge_resources_list, tasks_list, projects_list or
  knowledge_categories_list during a task.
- Prefer repo files over vault notes once a docs/ file covers the topic.
- Read each thing once. Reuse the task_get result for the report; don't re-read after updates.
- Dependencies: check only the tasks listed in "Depends" (status only).
- Keep writes small: report ≈150–250 words, project state ≤ 8 lines, decisions 3–5 lines.
- Don't use knowledge_search, vector_ask or task_context_pack_get (they may return 404).
```
