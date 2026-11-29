"""The hard deny list, the --disallowedTools rules and the phone view (task 10)."""

from pathlib import Path

import pytest

from ctc.permissions import (
    PERMISSION_TOOL,
    deny_rules,
    hard_deny,
    protected_paths,
    request_view,
    tool_label,
)

HOME = Path("/home/owner")
PROJECT = HOME / "code" / "proj"
DATA = HOME / ".local" / "share" / "ctc"
PROTECTED = protected_paths(DATA, HOME / ".config" / "ctc" / ".env", home=HOME)


def check(tool: str, inp: dict) -> str | None:
    return hard_deny(tool, inp, PROJECT, PROTECTED, home=HOME)


def bash(command: str) -> str | None:
    return check("Bash", {"command": command})


def test_protected_paths_include_ssh_config_data_and_env_file():
    assert PROTECTED == [HOME / ".ssh", HOME / ".config" / "ctc", DATA]  # .env is inside config
    other = protected_paths(Path("/srv/ctc"), Path("/etc/ctc.env"), home=HOME)
    assert other == [
        HOME / ".ssh",
        HOME / ".config" / "ctc",
        Path("/srv/ctc"),
        Path("/etc/ctc.env"),
    ]


def test_deny_rules_use_home_relative_and_absolute_forms():
    rules = deny_rules(protected_paths(Path("/srv/ctc"), HOME / "x.env", home=HOME), home=HOME)
    assert "Read(~/.ssh/**)" in rules and "Edit(~/.ssh/**)" in rules
    assert "Read(~/.config/ctc/**)" in rules
    assert "Read(///srv/ctc/**)" not in rules and "Read(//srv/ctc/**)" in rules
    assert "Read(**/.env)" in rules and "Read(**/.env.*)" in rules
    assert "Bash(git push --force*)" in rules and "Bash(git push * -f*)" in rules
    assert all(not r.startswith("-") for r in rules)  # they follow a variadic flag in argv


@pytest.mark.parametrize(
    "command",
    [
        "git push --force",
        "git push -f origin main",
        "git push origin main --force",
        "git push origin main --force-with-lease",
        "git push -uf origin main",
        "git push origin +main",
        "git push origin +HEAD:main",
        "cd sub && git push --force",
        "git -C ../other push --force",
        "GIT_TRACE=1 git push -f",
        "sudo git push --force",
        "/usr/bin/git push --force",
        "uv run pytest; git push --force",
    ],
)
def test_force_push_is_always_denied(command):
    assert bash(command) == "force-push is never allowed"


@pytest.mark.parametrize(
    "command",
    ["git push", "git push origin main", "git push -u origin feature-fix", "git fetch --force"],
)
def test_normal_push_is_not_hard_denied(command):
    assert bash(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf /",
        "rm -rf ~",
        "rm -rf ~/code/other",
        "rm -rf $HOME/x",
        "rm -fr ../other",
        "rm -r --force /tmp/x",
        "rm --recursive /var/lib/x",
        "rm -rf $TARGET",
        "rm -rf .",
        "cd .. && rm -rf proj2",
        "cd /tmp && rm -rf build",
        "cd $SOMEWHERE && rm -rf build",
    ],
)
def test_recursive_delete_outside_the_project_is_denied(command):
    reason = bash(command)
    assert reason is not None and "delete" in reason


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf build",
        "rm -rf ./node_modules dist",
        "rm -rf ~/code/proj/build",
        f"rm -rf {PROJECT}/build",
        "cd frontend && rm -rf node_modules",
        "rm old.txt ../notes.txt",  # not recursive: the normal rules decide
    ],
)
def test_recursive_delete_inside_the_project_is_not_hard_denied(command):
    assert bash(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "cat ~/.ssh/id_ed25519",
        "cp $HOME/.ssh/id_rsa /tmp/k",
        "ls /home/owner/.ssh",
        "cat ~/.config/ctc/.env",
        "sqlite3 ~/.local/share/ctc/ctc.db .dump",
        "cat .env",
        "source ./.env && make",
        "grep KEY backend/.env.local",
        "docker run --env-file=.env image",
        "cd backend && cat ../.env",
    ],
)
def test_reading_secrets_via_bash_is_denied(command):
    assert bash(command) is not None


@pytest.mark.parametrize(
    ("tool", "inp"),
    [
        ("Read", {"file_path": "/home/owner/.ssh/id_rsa"}),
        ("Read", {"file_path": "~/.ssh/config"}),
        ("Read", {"file_path": ".env"}),
        ("Read", {"file_path": "/home/owner/code/proj/api/.env.production"}),
        ("Edit", {"file_path": "/home/owner/.config/ctc/projects.yaml"}),
        ("Write", {"file_path": "/home/owner/.ssh/authorized_keys", "content": "x"}),
        ("Grep", {"pattern": "token", "path": "/home/owner/.config/ctc"}),
        ("Glob", {"pattern": "/home/owner/.ssh/*"}),
        ("Read", {"file_path": "../../.ssh/id_rsa"}),
    ],
)
def test_file_tools_on_protected_paths_are_denied(tool, inp):
    assert check(tool, inp) is not None


def test_symlink_into_a_protected_folder_is_denied(tmp_path):
    secret = tmp_path / "secret"
    secret.mkdir()
    link = tmp_path / "proj" / "innocent"
    link.parent.mkdir()
    link.symlink_to(secret)
    reason = hard_deny("Read", {"file_path": "innocent/key"}, link.parent, [secret], home=HOME)
    assert reason is not None


@pytest.mark.parametrize(
    ("tool", "inp"),
    [
        ("Read", {"file_path": "/home/owner/code/proj/README.md"}),
        ("Read", {"file_path": "/home/owner/.bashrc"}),
        ("WebFetch", {"url": "https://example.com/.env"}),
        ("Glob", {"pattern": "**/*.py"}),
        ("Bash", {"command": "docker compose up"}),
        ("Bash", {"command": "cat .envrc"}),
        ("mcp__proactive__task_get", {"task_id": "x"}),
    ],
)
def test_ordinary_requests_may_ask_the_owner(tool, inp):
    assert check(tool, inp) is None


def test_the_permission_tool_itself_is_denied():
    assert check(PERMISSION_TOOL, {"tool_name": "Bash", "input": {}}) is not None


def test_malformed_input_does_not_crash():
    assert check("Bash", {"command": 'echo "unbalanced'}) is None
    assert check("Bash", {}) is None
    assert check("Read", "not a dict") is None  # type: ignore[arg-type]


# --- the view on the phone ----------------------------------------------------------------------


def test_view_of_a_bash_call_shows_command_and_reason():
    view = request_view("Bash", {"command": "docker compose up", "description": "Start the db"})
    assert view == "Bash\ndocker compose up\nWhy: Start the db"


def test_view_truncates_long_input_and_says_how_long():
    view = request_view("Bash", {"command": "x" * 5000})
    assert len(view) < 800 and "(5000 chars in all)" in view


def test_view_neutralises_invisible_and_control_characters():
    tricky = "echo safe‮;rm -rf build​\x1b[31m"
    view = request_view("Bash", {"command": tricky})
    assert "‮" not in view and "​" not in view and "\x1b" not in view
    assert view.count("�") == 3


def test_view_of_other_tools():
    assert request_view("Read", {"file_path": "/tmp/x"}) == "Read\n/tmp/x"
    view = request_view("Write", {"file_path": "a.txt", "content": "y" * 1000})
    assert view.startswith("Write\na.txt\n") and len(view) < 400
    assert request_view("mcp__x__y", {"q": 1}) == 'mcp__x__y\n{"q": 1}'


def test_tool_label_is_one_short_line():
    assert tool_label("Bash", {"command": "docker compose up"}) == "Bash(docker compose up)"
    assert tool_label("Bash", {"command": "a\nb   c"}) == "Bash(a b c)"
    assert len(tool_label("Bash", {"command": "x" * 500})) < 70
    assert tool_label("Task", {}) == "Task"
