"""Button menus (task 13): state and `next` rules, callback data, screens and taps."""

import re

import pytest
from harness import OWNER, arg

from ctc import menus
from ctc.db import NewJob, Store
from ctc.registry import ProjectsError, load_projects, parse_task_table


def table(*rows: str, status: bool = True) -> str:
    extra = " Status |" if status else ""
    head = f"## Task table\n| # | Task | Model | Effort | Depends |{extra}\n"
    head += "|---|---|---|---|---|" + ("---|" if status else "") + "\n"
    return head + "".join(f"{row}\n" for row in rows)


def row(number, title="Task", depends="–", status=None):
    tail = "" if status is None else f" {status} |"
    return f"| {number:02d} | {title} | Sonnet | medium | {depends} |{tail}"


def board(text, live=None, latest=None):
    return menus.Board(parse_task_table(text), live or {}, latest or {})


@pytest.fixture
def job():
    """A real job row in a given status."""
    store = Store(":memory:")

    def make(task=1, status="RUNNING"):
        _, (created,) = store.add_chain("p", "run", [NewJob(task, "t", "sonnet", "low")])
        store.conn.execute("UPDATE jobs SET status = ? WHERE id = ?", (status, created.id))
        return store.job(created.id)

    yield make
    store.close()


# --- parser -------------------------------------------------------------------------------------


def test_status_and_phase_are_read():
    tasks = parse_task_table(
        table(
            row(1, "P1: Start", status="Done"),
            row(2, "P12: More", status="In  Progress"),
            row(3, "Plain", status="–"),
            row(4, "P: no number", status="wip"),
        )
    )
    assert [t.status for t in tasks] == ["done", "in progress", None, None]
    assert [t.phase for t in tasks] == ["P1", "P12", "", ""]
    assert [t.bad_status for t in tasks] == [None, None, None, "wip"]
    assert all(t.has_status for t in tasks)
    assert menus.status_warnings(tasks) == ['⚠️ Task 04: unknown Status "wip" ignored']
    assert not parse_task_table(table(row(1), status=False))[0].has_status


def test_project_emoji(tmp_path):
    file = tmp_path / "projects.yaml"
    file.write_text("projects:\n  - name: a\n    path: /x\n    emoji: 🏀\n")
    assert load_projects(file)[0].emoji == "🏀"
    file.write_text("projects:\n  - name: a\n    path: /x\n    emoji: two words\n")
    with pytest.raises(ProjectsError, match="emoji"):
        load_projects(file)


# --- merged state and next ----------------------------------------------------------------------


def test_live_state_wins_over_the_table(job):
    text = table(row(1, status="done"), row(2, status="blocked"), row(3, status="todo"))
    b = board(text, live={1: job(1, "RUNNING")}, latest={3: "DONE"})
    assert [v.state for v in b.views] == ["running", "blocked", "todo"]
    assert [v.stale_done for v in b.views] == [False, False, True]


@pytest.mark.parametrize(
    ("status", "icon"),
    [
        ("RUNNING", "▶️"),
        ("QUEUED", "📥"),
        ("RETRY_WAIT", "📥"),
        ("LIMIT_WAIT", "📥"),
        ("REVIEW", "❓"),
        ("BLOCKED", "⛔"),
        ("FAILED", "⛔"),
    ],
)
def test_icons_of_live_jobs(job, status, icon):
    b = board(table(row(1, status="todo")), live={1: job(1, status)})
    assert b.icon(b.views[0], b.next()) == icon


def test_icons_done_locked_next_and_blank():
    text = table(
        row(1, status="done"),
        row(2, status="todo"),
        row(3, depends="02", status="todo"),
        row(4, status="todo"),
    )
    b = board(text)
    assert [b.icon(v, b.next()) for v in b.views] == ["✅", "⏭", "🔒", "▫️"]


def test_next_is_the_first_open_task_whose_dependencies_are_done():
    text = table(row(1, status="done"), row(2, depends="03", status="todo"), row(3, status="todo"))
    assert board(text).next().number == 3
    stuck = board(table(row(1, depends="09", status="todo")))
    assert stuck.next() is None and "01 waits for 09" in stuck.no_next("p")
    assert board(table(row(1, status="done"))).no_next("p") == "✅ p: every task is done."


def test_a_status_column_needs_no_history():
    assert board(table(row(1, status="–"))).next().number == 1


def test_without_a_status_column_history_decides():
    text = table(row(1), row(2), row(3, depends="01"), status=False)
    assert board(text).next() is None and board(text).knows_nothing
    after = board(text, latest={2: "DONE"})
    assert after.next().number == 3  # 01 is before the last finished task: counted as done
    assert after.views[2].unmet == ()


def test_chain_from_leaves_out_what_cannot_run(job):
    text = table(
        row(1, status="done"),
        row(2, status="todo"),
        row(3, depends="02", status="todo"),
        row(4, status="todo"),
        row(5, depends="04", status="todo"),
        row(6, status="todo"),
    )
    b = board(text, live={4: job(4, "QUEUED")})
    numbers, notes = b.chain_from(0, 30)
    assert numbers == [2, 3, 6]
    assert notes == ["04 is queued", "05 waits for 04"]
    assert b.chain_from(0, 1)[0] == [2]  # 03's dependency is in; the limit is what stops it
    assert b.chain_from(4, 30, chosen=True)[0] == [5, 6]
    assert b.warnings([5]) == ["⚠️ 05 depends on 04, not done."]
    assert b.warnings([2, 3]) == []


# --- callback data and screens ------------------------------------------------------------------


def test_callback_data_fits_telegrams_limit():
    name = "p" * 40
    longest = [menus.encode(v, name, 999, 999) for v in ("t", "ch", "re")]
    longest.append(menus.encode("co", 10**12, 10**10))
    assert all(len(d.encode()) <= 64 and d.startswith("m1:") for d in longest)
    assert all(re.match(menus.CALLBACK_PATTERN, d) for d in longest)
    with pytest.raises(ValueError):
        menus.encode("t", "p" * 70)


def test_task_list_pages_and_phase_headers():
    rows = [row(n, f"P{1 if n < 5 else 2}: T{n}", status="todo") for n in range(1, 11)]
    b = board(table(*rows))
    first = menus.task_list("p", b, 0)
    labels = [label for line in first.rows for label, _ in line]
    assert first.text.startswith("p — 10 open · page 1/2")
    assert labels[:3] == ["— P1 —", "⏭ 01 · T1", "▫️ 02 · T2"]
    assert "— P2 —" in labels and "▶" in labels and "◀" not in labels
    assert labels[-1] == "⬅️ Back"
    second = menus.task_list("p", b, 7)  # clamped
    labels = [label for line in second.rows for label, _ in line]
    assert labels[:2] == ["— P2 —", "▫️ 09 · T9"] and "◀" in labels


# --- taps ---------------------------------------------------------------------------------------


async def open_menu(harness) -> int:
    await harness.say("menu")
    return harness.message_id()


async def tap(harness, message_id: int, label: str) -> None:
    """Press the button whose label contains `label`."""
    buttons = harness.buttons(message_id)
    matches = [data for text, data in buttons.items() if label in text]
    assert matches, f"no button {label!r} in {list(buttons)}"
    await harness.press(matches[0], message_id)


def screen(harness) -> str:
    return harness.request.edits[-1][1]


async def test_start_a_task_using_only_taps(make_harness):
    harness = await make_harness()
    await harness.say("/start")
    keyboard = harness.request.markups[harness.message_id(-2)]["keyboard"]
    assert [b["text"] for line in keyboard for b in line] == list(menus.KEYBOARD_COMMANDS)
    menu = harness.message_id()
    await tap(harness, menu, "Run")
    assert screen(harness) == "Choose a project:"
    await tap(harness, menu, "demo · 3 open")
    await tap(harness, menu, "02 · Second")
    assert "Opus · high" in screen(harness)
    await tap(harness, menu, "▶️ Run")
    assert screen(harness) == "Start demo 02 · Opus·high?"
    assert harness.launches() == []
    await tap(harness, menu, "Start")
    await harness.settle()
    assert [arg(a, "-p") for a in harness.launches()] == ["run task 02"]
    assert "⬅️ Back" in harness.buttons(menu)


async def test_keyboard_labels_are_commands(make_harness):
    harness = await make_harness()
    await harness.say("▶️ Run")
    assert harness.sent[-1] == "Choose a project:"
    await harness.say("📥 Queue")
    assert harness.sent[-1] == "Queue is empty."
    await harness.say("❓ Questions")
    assert harness.sent[-1] == "No questions are waiting."
    await harness.say("📊 Status")
    assert harness.sent[-1].startswith("Idle.")


async def test_double_tap_on_start_starts_once(make_harness, blocking_run):
    harness = await make_harness(run=blocking_run)
    menu = await open_menu(harness)
    await harness.press(menus.encode("r", "demo", 1), menu)
    start = harness.buttons(menu)["✅ Start"]
    await harness.press(start, menu)
    edits = len(harness.request.edits)
    await harness.press(start, menu)
    assert harness.request.toasts[-1] == "Already started"
    assert len(harness.request.edits) == edits
    assert len(harness.bot.store.chain_jobs(1)) == 1 and harness.bot.store.chain(2) is None
    blocking_run.release.set()
    await harness.settle()


async def test_an_older_confirm_screen_cannot_rerun_a_finished_task(make_harness):
    harness = await make_harness()
    old = await open_menu(harness)
    await harness.press(menus.encode("r", "demo", 1), old)
    await harness.say("run demo 1")
    await harness.settle()
    await tap(harness, old, "Start")
    assert harness.request.toasts[-1] == menus.STALE
    assert harness.bot.store.chain(2) is None


async def test_run_next_with_a_broken_table_keeps_the_report(make_harness, tmp_path):
    harness = await make_harness()
    await harness.say("run demo 1")
    await harness.settle()
    done = harness.message_id()
    (tmp_path / "proj" / "CLAUDE.md").write_text("no table")
    await tap(harness, done, "Run next")
    assert harness.request.edits == []
    assert harness.sent[-1].startswith("⛔ demo:")


async def test_cancel_on_the_confirm_screen(make_harness):
    harness = await make_harness()
    menu = await open_menu(harness)
    await harness.press(menus.encode("r", "demo", 1), menu)
    start = harness.buttons(menu)["✅ Start"]
    await tap(harness, menu, "Cancel")
    assert "Task 01" in screen(harness)  # back to the card
    await harness.press(start, menu)
    assert harness.bot.store.chain(1) is None


async def test_confirm_is_stale_after_the_state_changed(make_harness, blocking_run, tmp_path):
    harness = await make_harness(run=blocking_run)
    menu = await open_menu(harness)
    await harness.press(menus.encode("r", "demo", 1), menu)
    await harness.say("run demo 1")
    await harness.running()
    await tap(harness, menu, "Start")
    assert harness.request.toasts[-1] == menus.STALE
    assert "already running" in screen(harness)
    assert harness.bot.store.chain(2) is None

    await harness.press(menus.encode("r", "demo", 2), menu)
    claude_md = tmp_path / "proj" / "CLAUDE.md"
    claude_md.write_text(claude_md.read_text().replace("high", "low"))
    await tap(harness, menu, "Start")
    assert "the tasks changed" in screen(harness)
    assert harness.bot.store.chain(2) is None
    blocking_run.release.set()
    await harness.settle()


@pytest.mark.parametrize(
    "data",
    ["m0:h", "m1:nope", "m1:go:unknown", "m1:c:gone:1", "m1:c:demo:99", "m1:cx:7", "m1:co:7:0"],
)
async def test_stale_and_unknown_buttons(make_harness, data):
    harness = await make_harness()
    menu = await open_menu(harness)
    await harness.press(data, menu)
    assert harness.request.toasts[-1] == menus.STALE
    assert harness.bot.store.chain(1) is None


async def test_only_the_owner_can_tap(make_harness):
    harness = await make_harness()
    menu = await open_menu(harness)
    for kwargs in ({"user": OWNER + 1}, {"chat_type": "group"}):
        await harness.press(menus.encode("p"), menu, **kwargs)
    assert harness.request.edits == [] and harness.request.toasts == []


async def test_choose_two_tasks_for_one_chain(make_harness):
    harness = await make_harness()
    menu = await open_menu(harness)
    await harness.press(menus.encode("l", "demo", 0), menu)
    await tap(harness, menu, "Choose tasks")
    await tap(harness, menu, "03 · Third")
    await tap(harness, menu, "01 · First")
    assert any(label.startswith("☑️ 03") for label in harness.buttons(menu))
    await tap(harness, menu, "Run 2 tasks")
    assert screen(harness).splitlines()[:3] == [
        "Start a chain of 2 tasks in demo?",
        "01 · Sonnet·medium",
        "03 · Sonnet·medium",
    ]
    await tap(harness, menu, "Start")
    await harness.settle()
    assert [arg(a, "-p") for a in harness.launches()] == ["run task 01", "run task 03"]
    assert harness.bot.store.chain(2) is None


async def test_ticks_lost_in_a_restart_are_stale(make_harness):
    harness = await make_harness()
    menu = await open_menu(harness)
    await harness.press(menus.encode("cr", "demo", 2), menu)
    assert harness.request.toasts[-1] == menus.STALE
    assert harness.bot.store.chain(1) is None


async def test_run_next_and_to_the_end(make_harness, tmp_path):
    (tmp_path / "proj" / "CLAUDE.md").write_text(
        table(
            row(1, "A", status="done"),
            row(2, "B", status="todo"),
            row(3, "C", "02", status="todo"),
        )
    )
    harness = await make_harness()
    menu = await open_menu(harness)
    await harness.press(menus.encode("n", "demo"), menu)
    assert screen(harness) == "Start demo 02 · Sonnet·medium?"
    await harness.press(menus.encode("ne", "demo"), menu)
    assert screen(harness).startswith("Start a chain of 2 tasks")
    await tap(harness, menu, "Start")
    await harness.settle()
    assert [arg(a, "-p") for a in harness.launches()] == ["run task 02", "run task 03"]
    # The table still says todo, but CTC finished them: `next` won't redo them by itself.
    await harness.say("next demo")
    assert harness.sent[-1].startswith("⛔ CTC already finished demo · Task 02")
    await harness.press(menus.encode("n", "demo"), menu)
    assert "CTC already finished 02" in screen(harness)


async def test_done_message_offers_run_next(make_harness):
    harness = await make_harness()
    await harness.say("run demo 1")
    await harness.settle()
    done = harness.message_id()
    report = harness.sent[-1]
    await tap(harness, done, "Run next")
    assert harness.buttons(done) == {}
    confirm = harness.message_id()
    assert screen(harness) == "Start demo 02 · Opus·high?"
    assert harness.request.edits[-1][0] == confirm != done
    assert report not in [text for _, text in harness.request.edits]


async def test_start_message_buttons(make_harness, blocking_run):
    harness = await make_harness(run=blocking_run)
    await harness.say("run demo 1-2")
    await harness.running()
    started = harness.message_id()
    cancel = harness.buttons(started)["⏹ Cancel"]
    await tap(harness, started, "Status")
    assert harness.sent[-1].startswith("Running demo · Task 01")
    await harness.press(cancel, started)
    assert harness.request.toasts[-1] == "Cancelling demo · Task 01…"
    await harness.settle()
    assert harness.statuses() == ["CANCELLED", "QUEUED"]
    cancelled = harness.message_id()
    assert list(harness.buttons(cancelled)) == ["🔁 Continue", "🧹 Clear"]
    await harness.press(cancel, started)
    assert harness.request.toasts[-1] == menus.STALE


async def test_skip_a_question_with_its_button(make_harness, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "review")
    harness = await make_harness()
    await harness.say("run demo 1")
    await harness.settle()
    asked = harness.message_id()
    skip = harness.buttons(asked)["⏭ Skip"]
    await harness.press(skip, asked)
    assert harness.statuses() == ["CANCELLED"]
    assert harness.buttons(asked) == {}
    assert harness.sent[-1] == "⏭️ Skipped demo · Task 01. Chain 1 is finished."
    await harness.press(skip, asked)
    assert harness.request.toasts[-1] == menus.STALE


async def test_continue_and_clear_after_a_failure(make_harness, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "review")
    harness = await make_harness()
    await harness.say("run demo 1-2")
    await harness.settle()
    harness.bot.store.conn.execute("UPDATE jobs SET status = 'FAILED' WHERE task_no = '01'")
    job = harness.bot.store.chain_jobs(1)[0]
    chain = harness.bot.store.chain(1)
    buttons = menus.outcome_buttons(job, chain)[0]
    assert [label for label, _ in buttons] == ["🔁 Continue", "⏭ Skip", "🧹 Clear"]
    menu = await open_menu(harness)

    await harness.press(buttons[2][1], menu)
    confirm = harness.message_id()
    assert harness.sent[-1].startswith("🧹 Clear removes 1 waiting job")
    assert harness.chain_status() == "PAUSED"
    await tap(harness, confirm, "Keep")
    assert harness.chain_status() == "PAUSED"

    await harness.press(buttons[2][1], menu)
    confirm = harness.message_id()
    yes = harness.buttons(confirm)["✅ Clear"]
    await harness.press(yes, confirm)
    assert harness.chain_status() == "CANCELLED"
    await harness.press(yes, confirm)
    assert harness.request.toasts[-1] == "Already cleared"
    await harness.press(buttons[0][1], menu)  # Continue on the cleared chain
    assert harness.request.toasts[-1] == menus.STALE


async def test_continue_button(make_harness, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "review")
    harness = await make_harness()
    await harness.say("run demo 1")
    await harness.settle()
    harness.bot.store.conn.execute("UPDATE jobs SET status = 'BLOCKED'")
    job = harness.bot.store.chain_jobs(1)[0]
    resume = menus.encode("co", job.id, job.finished_at)
    menu = await open_menu(harness)
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "done")
    await harness.press(resume, menu)
    await harness.settle()
    assert harness.statuses() == ["DONE"]
    await harness.press(resume, menu)
    assert harness.request.toasts[-1] == menus.STALE


async def test_status_refresh_edits_in_place(make_harness):
    harness = await make_harness()
    await harness.say("status")
    status = harness.message_id()
    sent = len(harness.sent)
    await tap(harness, status, "Refresh")
    assert harness.request.edits[-1][0] == status and screen(harness).startswith("Idle.")
    assert len(harness.sent) == sent and "🔄 Refresh" in harness.buttons(status)


async def test_commands_are_registered(make_harness):
    harness = await make_harness(start=False)
    await harness.bot.start(harness.app)
    await harness.bot._commands_task
    names = [c["command"] for c in harness.request.commands]
    assert names[:2] == ["menu", "status"] and "help" in names


async def test_bad_status_is_reported_by_tasks(make_harness, tmp_path):
    (tmp_path / "proj" / "CLAUDE.md").write_text(table(row(1, status="finished")))
    harness = await make_harness()
    await harness.say("tasks demo")
    assert harness.sent[-1].endswith('⚠️ Task 01: unknown Status "finished" ignored')
