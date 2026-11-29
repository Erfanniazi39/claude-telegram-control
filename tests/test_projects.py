import pytest

from ctc.projects import ProjectsError, find_project, load_projects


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
    assert (project.model, project.effort, project.permission_mode) == (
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
        "model: '--dangerously-skip-permissions'",
        "effort: huge",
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
