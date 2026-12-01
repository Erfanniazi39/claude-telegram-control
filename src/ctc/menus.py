"""Button menus (task 13, D47): task state, the `next` rule, callback data and screens.

Pure functions only: `bot.py` reads the registry and the store, calls these, and sends or edits.

Callback data is `m1:<verb>[:args]`, at most 64 bytes. It only names things (a project, a task, a
job); every tap is checked against the current state before anything happens.
"""

from __future__ import annotations

from dataclasses import dataclass

from ctc.db import PAUSING, Chain, Job
from ctc.registry import Project, Task

VERSION = "m1"
CALLBACK_PATTERN = r"^m[0-9]+:"  # older versions are answered as out of date
CALLBACK_MAX = 64  # bytes, Telegram's limit
PAGE_SIZE = 8
LABEL_MAX = 48

STALE = "This is out of date"

# The persistent reply keyboard: each label is also a text command.
KEYBOARD_COMMANDS = {
    "▶️ Run": "pick",
    "📊 Status": "status",
    "❓ Questions": "questions",
    "📥 Queue": "queue",
}
KEYBOARD = [["▶️ Run", "📊 Status"], ["❓ Questions", "📥 Queue"]]

ICONS = {
    "done": "✅",
    "running": "▶️",
    "queued": "📥",
    "waiting": "📥",
    "review": "❓",
    "blocked": "⛔",
    "failed": "⛔",
}
LOCKED_ICON = "🔒"
NEXT_ICON = "⏭"
BLANK_ICON = "▫️"

_LIVE_STATES = {
    "RUNNING": "running",
    "QUEUED": "queued",
    "RETRY_WAIT": "waiting",
    "LIMIT_WAIT": "waiting",
    "REVIEW": "review",
    "BLOCKED": "blocked",
    "FAILED": "failed",
    "INTERRUPTED": "failed",
}
_STATE_TEXT = {"waiting": "waiting to retry", "": "todo"}

Rows = list[list[tuple[str, str]]]


@dataclass(frozen=True)
class Screen:
    text: str
    rows: Rows


def encode(verb: str, *args: object) -> str:
    data = ":".join([VERSION, verb, *(str(a) for a in args)])
    if len(data.encode()) > CALLBACK_MAX:
        raise ValueError(f"callback data too long: {verb}")
    return data


def cut(text: str, limit: int = LABEL_MAX) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def nn(numbers: list[int] | tuple[int, ...]) -> str:
    return ", ".join(f"{n:02d}" for n in numbers)


# --- task state ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class View:
    """One task with its merged state: CTC's live job, else the table's Status, else CTC's own
    DONE (only when the table says nothing), else ""."""

    task: Task
    state: str
    live: Job | None
    stale_done: bool  # CTC finished it, but the table says otherwise
    unmet: tuple[int, ...] = ()  # dependencies not done

    @property
    def number(self) -> int:
        return self.task.number

    @property
    def done(self) -> bool:
        return self.state == "done"

    @property
    def state_text(self) -> str:
        return _STATE_TEXT.get(self.state, self.state)


class Board:
    """A project's tasks in table order, merged with what CTC knows."""

    def __init__(self, tasks: list[Task], live: dict[int, Job], latest: dict[int, str]):
        self.has_status = any(t.has_status for t in tasks)
        self.has_history = bool(latest)
        views = []
        for task in tasks:
            job = live.get(task.number)
            ctc_done = latest.get(task.number) == "DONE"
            if job is not None:
                state = _LIVE_STATES.get(job.status, "")
            else:
                state = task.status or ("done" if ctc_done else "")
            stale = job is None and ctc_done and state != "done"
            views.append(View(task, state, job, stale))
        # Without a Status column CTC can't know about older work, so (D29) `next` looks after the
        # last task it saw finish, and counts the earlier ones as done for dependencies.
        self.start = 0
        if not self.has_status:
            finished = [i for i, v in enumerate(views) if latest.get(v.number) == "DONE"]
            self.start = finished[-1] + 1 if finished else 0
        met = {v.number for i, v in enumerate(views) if v.done or (i < self.start and not v.live)}
        self.views = [
            View(
                v.task,
                v.state,
                v.live,
                v.stale_done,
                tuple(d for d in v.task.depends if d not in met),
            )
            for v in views
        ]

    @property
    def knows_nothing(self) -> bool:
        """D29's refusal: nothing says which task is next."""
        return not self.has_status and not self.has_history and not any(v.live for v in self.views)

    def view(self, number: int) -> View | None:
        return next((v for v in self.views if v.number == number), None)

    def next(self) -> View | None:
        """The first task in table order that is not done and whose dependencies are done."""
        if self.knows_nothing:
            return None
        return next((v for v in self.views[self.start :] if not v.done and not v.unmet), None)

    def no_next(self, name: str) -> str:
        """Why `next` has nothing to offer."""
        if self.knows_nothing:
            return (
                f"⛔ CTC hasn't run any task of {name} yet, so it can't tell which one is"
                f" next. Start with: run {name} <N>"
            )
        left = [v for v in self.views[self.start :] if not v.done]
        if not left:
            if self.has_status:
                return f"✅ {name}: every task is done."
            return f"✅ {name}: every task after the last finished one is done."
        waits = "; ".join(f"{v.number:02d} waits for {nn(v.unmet)}" for v in left[:3])
        return f"⛔ {name}: no task is ready — {waits}."

    @property
    def open_count(self) -> int:
        return sum(not v.done for v in self.views)

    def icon(self, view: View, upcoming: View | None) -> str:
        if view.state in ICONS:
            return ICONS[view.state]
        if view.unmet:
            return LOCKED_ICON
        if upcoming is not None and upcoming.number == view.number:
            return NEXT_ICON
        return BLANK_ICON

    def chain_from(
        self, index: int, limit: int, *, chosen: bool = False
    ) -> tuple[list[int], list[str]]:
        """(tasks a chain from `index` would run, why others were left out). A task is included
        only if every unfinished dependency is included before it. `chosen`: the owner picked the
        task at `index`, so it is included whatever its state."""
        included: list[int] = [self.views[index].number] if chosen else []
        skipped: list[str] = []
        for view in self.views[index + chosen :]:
            if view.done:
                continue
            missing = [d for d in view.unmet if d not in included]
            if view.live is not None:
                skipped.append(f"{view.number:02d} is {view.state_text}")
            elif view.stale_done:
                skipped.append(f"{view.number:02d} was already finished by CTC")
            elif missing:
                skipped.append(f"{view.number:02d} waits for {nn(missing)}")
            elif len(included) >= limit:
                skipped.append(f"{view.number:02d} is over the {limit}-task limit")
            else:
                included.append(view.number)
        return included, skipped

    def index(self, number: int) -> int:
        return next(i for i, v in enumerate(self.views) if v.number == number)

    def warnings(self, numbers: list[int]) -> list[str]:
        """What the owner should know before starting these tasks (in this order)."""
        out: list[str] = []
        earlier: set[int] = set()
        for number in numbers:
            view = self.view(number)
            if view is None:
                continue
            missing = [d for d in view.unmet if d not in earlier]
            if view.done:
                out.append(f"⚠️ {number:02d} is already done.")
            elif view.stale_done:
                out.append(
                    f"⚠️ CTC already finished {number:02d}; the table says {view.state_text}."
                )
            elif view.state in ("in progress", "review", "blocked"):
                out.append(f"⚠️ The table says {number:02d} is {view.state}.")
            if missing and not view.done:
                out.append(f"⚠️ {number:02d} depends on {nn(missing)}, not done.")
            earlier.add(number)
        return out


def status_warnings(tasks: list[Task]) -> list[str]:
    return [
        f'⚠️ Task {t.number:02d}: unknown Status "{t.bad_status}" ignored'
        for t in tasks
        if t.bad_status
    ]


# --- screens ------------------------------------------------------------------------------------


def home() -> Screen:
    return Screen(
        "CTC — what next?",
        [
            [("▶️ Run", encode("p")), ("📊 Status", encode("s"))],
            [("❓ Questions", encode("qs")), ("📥 Queue", encode("q"))],
        ],
    )


def projects(entries: list[tuple[Project, str]]) -> Screen:
    """`entries`: (project, detail such as "3 open")."""
    rows: Rows = []
    for project, detail in entries:
        name = f"{project.emoji} {project.name}".strip()
        rows.append([(cut(f"{name} · {detail}"), encode("l", project.name, 0))])
    rows.append([("⬅️ Back", encode("h"))])
    return Screen("Choose a project:", rows)


def page_of(board: Board, number: int) -> int:
    return board.index(number) // PAGE_SIZE


def _clamp(board: Board, page: int) -> tuple[int, int]:
    pages = max(1, (len(board.views) + PAGE_SIZE - 1) // PAGE_SIZE)
    return min(max(page, 0), pages - 1), pages


def _task_rows(board: Board, page: int, button) -> Rows:  # type: ignore[no-untyped-def]
    """One row per task on this page, with a header row where the phase changes."""
    rows: Rows = []
    phase = ""
    for view in board.views[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]:
        if view.task.phase and view.task.phase != phase:
            rows.append([(f"— {view.task.phase} —", encode("x"))])
        phase = view.task.phase
        rows.append([button(view)])
    return rows


def _pager(verb: str, project: str, page: int, pages: int) -> Rows:
    row = []
    if page > 0:
        row.append(("◀", encode(verb, project, page - 1)))
    if page < pages - 1:
        row.append(("▶", encode(verb, project, page + 1)))
    return [row] if row else []


def _title(view: View) -> str:
    title = view.task.title
    prefix = f"{view.task.phase}:"
    return title[len(prefix) :].strip() if view.task.phase else title


def task_list(project: str, board: Board, page: int) -> Screen:
    page, pages = _clamp(board, page)
    upcoming = board.next()

    def button(view: View) -> tuple[str, str]:
        label = f"{board.icon(view, upcoming)} {view.number:02d} · {_title(view)}"
        return cut(label), encode("c", project, view.number)

    head = f"{project} — {board.open_count} open"
    if pages > 1:
        head += f" · page {page + 1}/{pages}"
    text = "\n".join([head, *status_warnings([v.task for v in board.views])])
    rows = _task_rows(board, page, button) + _pager("l", project, page, pages)
    rows.append([("▶️ Run next", encode("n", project)), ("⛓ Run next → end", encode("ne", project))])
    rows.append([("☑️ Choose tasks", encode("ch", project, page))])
    rows.append([("⬅️ Back", encode("p"))])
    return Screen(text, rows)


def card(project: Project, board: Board, view: View) -> Screen:
    task = view.task
    lines = [
        f"{project.name} · Task {task.number:02d}",
        task.title,
        f"{task.model_for(project).capitalize()} · {task.effort_for(project)}",
        f"Depends: {nn(task.depends) if task.depends else '–'}",
        f"State: {board.icon(view, board.next())} {view.state_text}",
    ]
    if view.unmet and not view.done:
        lines.append(f"{LOCKED_ICON} Not done yet: {nn(view.unmet)}")
    if view.live is not None and view.live.reason:
        lines.append(cut(view.live.reason, 200))
    rows: Rows = []
    if view.live is None:
        rows.append(
            [
                ("▶️ Run", encode("r", project.name, task.number)),
                ("⛓ Run from here to end", encode("re", project.name, task.number)),
            ]
        )
    else:
        rows.append([("📊 Status", encode("s"))])
    rows.append([("⬅️ Back", encode("l", project.name, page_of(board, task.number)))])
    return Screen("\n".join(lines), rows)


def choose(project: str, board: Board, page: int, chosen: set[int]) -> Screen:
    page, pages = _clamp(board, page)
    upcoming = board.next()

    def button(view: View) -> tuple[str, str]:
        mark = "☑️" if view.number in chosen else board.icon(view, upcoming)
        label = cut(f"{mark} {view.number:02d} · {_title(view)}")
        return label, encode("t", project, view.number, page)

    rows = _task_rows(board, page, button) + _pager("ch", project, page, pages)
    if chosen:
        word = "task" if len(chosen) == 1 else "tasks"
        rows.append([(f"▶️ Run {len(chosen)} {word}", encode("cr", project, len(chosen)))])
    rows.append([("⬅️ Back", encode("l", project, page))])
    head = f"{project}: tap tasks to tick them. They run as one chain, in table order."
    return Screen(head, rows)


def confirm(
    project: Project,
    board: Board,
    numbers: list[int],
    nonce: str,
    back: str,
    notes: list[str],
) -> Screen:
    parts = []
    for number in numbers:
        task = board.view(number).task
        model = task.model_for(project).capitalize()
        parts.append((number, f"{model}·{task.effort_for(project)}"))
    if len(parts) == 1:
        lines = [f"Start {project.name} {parts[0][0]:02d} · {parts[0][1]}?"]
    else:
        lines = [f"Start a chain of {len(parts)} tasks in {project.name}?"]
        lines.extend(f"{number:02d} · {detail}" for number, detail in parts)
    lines.extend(board.warnings(numbers))
    if notes:
        lines.append("Left out: " + "; ".join(notes[:5]) + ("; …" if len(notes) > 5 else ""))
    rows = [
        [("✅ Start", encode("go", nonce)), ("✖ Cancel", encode("no", nonce))],
        [("⬅️ Back", back)],
    ]
    return Screen("\n".join(lines), rows)


def with_back(text: str, back: str, *extra: tuple[str, str]) -> Screen:
    rows: Rows = [list(extra)] if extra else []
    rows.append([("⬅️ Back", back)])
    return Screen(text, rows)


# --- buttons under the bot's own messages -------------------------------------------------------

REFRESH_ROWS: Rows = [[("🔄 Refresh", encode("sr"))]]


def start_buttons(job: Job) -> Rows:
    return [[("📊 Status", encode("ss")), ("⏹ Cancel", encode("cx", job.id))]]


def outcome_buttons(job: Job, chain: Chain) -> Rows | None:
    """For the message that ends a launch. `job.finished_at` ties a button to this outcome, so an
    old ⛔ message can't act on a later failure of the same job."""
    if job.status == "DONE":
        if chain.status != "DONE":
            return None
        return [[("▶️ Run next", encode("rn", job.project))]]
    if chain.status != "PAUSED":
        return None
    mark = (job.id, job.finished_at or 0)
    skip = ("⏭ Skip", encode("sk", *mark))
    if job.status == "REVIEW":
        return [[skip]]
    row = [("🔁 Continue", encode("co", *mark))]
    if job.status in PAUSING:
        row.append(skip)
    row.append(("🧹 Clear", encode("cl", *mark)))
    return [row]
