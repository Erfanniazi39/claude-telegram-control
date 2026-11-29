from pathlib import Path

import pytest

from ctc.registry import (
    Project,
    ProjectsError,
    Task,
    TaskTableError,
    allowlist_ignored,
    check_project,
    claude_config_file,
    find_project,
    load_projects,
    load_tasks,
    normalise_model,
    parse_task_table,
)

FIXTURES = Path(__file__).parent / "fixtures"
REPO = Path(__file__).parents[1]


def write(tmp_path, text):
    file = tmp_path / "projects.yaml"
    file.write_text(text)
    return file


def test_loads_defaults_and_aliases(tmp_path):
    projects = load_projects(
        write(tmp_path, "projects:\n  - name: Demo\n    path: /srv/demo\n    aliases: [d]\n")
    )
    project = find_project(projects, "D")
    assert project is find_project(projects, "demo")
    assert (project.default_model, project.default_effort, project.permission_mode) == (
        "sonnet",
        "medium",
        "acceptEdits",
    )
    assert project.timeout_s == 90 * 60
    assert find_project(projects, "other") is None


@pytest.mark.parametrize(
    "extra",
    [
        "permission_mode: bypassPermissions",
        "allowed_tools: ['--dangerously-skip-permissions']",
        "default_model: '--dangerously-skip-permissions'",
        "default_effort: huge",
        "timeout_minutes: 0",
        "max_turns: lots",
        "aliases: abc",
    ],
)
def test_rejects_bad_values(tmp_path, extra):
    file = write(tmp_path, f"projects:\n  - name: demo\n    path: /srv/demo\n    {extra}\n")
    with pytest.raises(ProjectsError, match=extra.split(":")[0]):
        load_projects(file)


def test_manual_permission_mode_is_accepted(tmp_path):
    file = write(tmp_path, "projects:\n  - {name: a, path: /srv/a, permission_mode: manual}\n")
    assert load_projects(file)[0].permission_mode == "manual"


@pytest.mark.parametrize(
    "text", ["", "projects: []", "- a", "projects:\n  - name: a\n    path: relative"]
)
def test_rejects_bad_files(tmp_path, text):
    with pytest.raises(ProjectsError):
        load_projects(write(tmp_path, text))


def test_errors_do_not_quote_the_file(tmp_path):
    with pytest.raises(ProjectsError) as exc:
        load_projects(write(tmp_path, "projects: [secretvalue: : :"))
    assert "secretvalue" not in str(exc.value)
    with pytest.raises(ProjectsError, match="not found"):
        load_projects(tmp_path / "missing.yaml")


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ("model: opus", "rename `model` to `default_model`"),
        ("effort: low", "rename `effort` to `default_effort`"),
        ("timeout: 5", "unknown key `timeout`"),
    ],
)
def test_rejects_old_and_unknown_keys(tmp_path, extra, message):
    file = write(tmp_path, f"projects:\n  - name: demo\n    path: /srv/demo\n    {extra}\n")
    with pytest.raises(ProjectsError, match=message):
        load_projects(file)


@pytest.mark.parametrize("second", ["{name: A, path: /b}", "{name: b, path: /b, aliases: [a]}"])
def test_rejects_clashing_names(tmp_path, second):
    file = write(tmp_path, f"projects:\n  - {{name: a, path: /a}}\n  - {second}\n")
    with pytest.raises(ProjectsError, match="reuses"):
        load_projects(file)


def test_check_project(tmp_path):
    project = Project("p", tmp_path / "p")
    assert "does not exist" in check_project(project)
    project.path.mkdir()
    assert "not a git repository" in check_project(project)
    (project.path / ".git").write_text("gitdir: elsewhere\n")  # a worktree
    assert "no CLAUDE.md" in check_project(project)
    with pytest.raises(TaskTableError, match="no CLAUDE.md"):
        load_tasks(project)
    (project.path / "CLAUDE.md").write_bytes((FIXTURES / "reordered.md").read_bytes())
    assert check_project(project) is None
    assert len(load_tasks(project)) == 3


def test_parses_this_repos_claude_md():
    tasks = {t.number: t for t in parse_task_table((REPO / "CLAUDE.md").read_text("utf-8"))}
    assert sorted(tasks) == list(range(1, 13))
    assert (tasks[2].model, tasks[2].effort, tasks[2].advisor) == ("opus", "high", None)
    assert tasks[4].advisor == "Opus"
    assert tasks[6].depends == (3, 4, 5)
    assert tasks[1].depends == ()
    assert tasks[5].prompt_id == "cmx1ii4d4008s4dqg52ob7qhd"


def test_parses_another_layout():
    """Other column order, extra column, no Advisor, versioned models, empty cells."""
    tasks = parse_task_table((FIXTURES / "reordered.md").read_text("utf-8"))
    assert tasks == [
        Task(1, "Load the data", "sonnet", "low", prompt_id="abc"),
        Task(6, "Clean | check", "opus", "high", depends=(1,)),
        Task(12, "Docs", depends=(1, 6)),
    ]
    project = Project("p", Path("/p"), default_model="haiku", default_effort="max")
    assert (tasks[2].model_for(project), tasks[2].effort_for(project)) == ("haiku", "max")


@pytest.mark.parametrize(
    ("text", "alias"),
    [
        ("Opus", "opus"),
        ("sonnet 5.5", "sonnet"),
        ("Haiku-4.5", "haiku"),
        ("claude-opus-5-5", "opus"),
        ("Claude Sonnet 4", "sonnet"),
        ("gpt", None),
        ("opus or sonnet", None),
        ("--dangerously-skip-permissions", None),
    ],
)
def test_normalise_model(text, alias):
    assert normalise_model(text) == alias


HEAD = "## Task table\n| # | Task | Model | Effort | Depends |\n|---|---|---|---|---|\n"
ROW = "| 1 | a | Opus | low | - |\n"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("# Notes\n| # | Task |\n", "no heading"),
        ("```\n## Task table\n" + ROW + "```\n", "no heading"),
        ("## Task table\ntext\n## Other\n| a |\n", "no table"),
        ("## Task table\n| # | Task | Model |\n|-|-|-|\n", r"lacks column\(s\) Effort"),
        ("## Task table\n| # | Task | Model | Effort |\n| 1 | a | opus | low |\n", "separator"),
        (HEAD, "no rows"),
        (HEAD + "| 1 | a | Opus | low |\n", "line 4: 4 cells, the header has 5"),
        (HEAD + ROW + "| 01 | b | Opus | low | - |\n", "line 5: duplicate task 01"),
        (HEAD + "| 3a | a | Opus | low | - |\n", "invalid task number"),
        (HEAD + "| 1 |  | Opus | low | - |\n", "empty task title"),
        (HEAD + "| 1 | a | --dangerously-skip-permissions | low | - |\n", "unknown model"),
        (HEAD + "| 1 | a | Opus | huge | - |\n", "unknown effort"),
        (HEAD + "| 1 | a | Opus | low | 01-03 |\n", "invalid Depends"),
    ],
)
def test_malformed_tables(text, message):
    with pytest.raises(TaskTableError, match=message):
        parse_task_table(text)


def test_task_numbers_share_one_key():
    for written in ("01", "1", '"01"', "**01**", "`1`"):
        assert parse_task_table(HEAD + f"| {written} | a | Opus | low | |\n")[0].number == 1


def test_allowlist_ignored_only_for_untrusted_folders_with_rules(tmp_path, monkeypatch):
    import json

    folder = tmp_path / "proj"
    (folder / ".claude").mkdir(parents=True)
    project = Project(name="p", path=folder)
    config = tmp_path / ".claude.json"
    assert not allowlist_ignored(project, config)  # no settings.json
    (folder / ".claude" / "settings.json").write_text('{"permissions": {"allow": []}}')
    assert not allowlist_ignored(project, config)  # no rules
    (folder / ".claude" / "settings.json").write_text('{"permissions": {"allow": ["Bash(ls)"]}}')
    assert not allowlist_ignored(project, config)  # no Claude config: unknown, no warning
    config.write_text(json.dumps({"projects": {str(folder): {"hasTrustDialogAccepted": False}}}))
    assert allowlist_ignored(project, config)
    # Regression: no warning when allowed_tools (--allowedTools) already carries every rule.
    covered = Project(name="p", path=folder, allowed_tools=["Bash(ls)", "Bash(pwd)"])
    assert not allowlist_ignored(covered, config)
    partly = Project(name="p", path=folder, allowed_tools=["Bash(pwd)"])
    assert allowlist_ignored(partly, config)
    config.write_text(json.dumps({"projects": {}}))
    assert allowlist_ignored(project, config)
    config.write_text(json.dumps({"projects": {str(folder): {"hasTrustDialogAccepted": True}}}))
    assert not allowlist_ignored(project, config)
    config.write_text("not json")
    assert not allowlist_ignored(project, config)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    assert claude_config_file() == config


@pytest.mark.parametrize(
    ("cell", "title"),
    [
        ('Print "hello"', 'Print "hello"'),
        ("Fix the 'users'", "Fix the 'users'"),
        ('"Quoted whole title"', "Quoted whole title"),
        ("“Curly”", "Curly"),
    ],
)
def test_quotes_inside_a_title_are_kept(cell, title):
    """Regression: a title ending in a quoted word lost its closing quote."""
    text = f"## Task table\n| # | Task | Model | Effort |\n|---|---|---|---|\n| 1 | {cell} | | |\n"
    assert parse_task_table(text)[0].title == title
