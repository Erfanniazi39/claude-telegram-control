import asyncio
import json
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from ctc import runner
from ctc.runner import RunSpec, build_argv, child_env, format_argv_for_log, redact, run_task

FAKE = Path(__file__).with_name("fake_claude.py")


@pytest.fixture
def fake_bin(tmp_path: Path) -> str:
    wrapper = tmp_path / "claude"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" "$@"\n')
    wrapper.chmod(0o755)
    return str(wrapper)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    d = tmp_path / "proj"
    d.mkdir()
    return d


@pytest.fixture
def make_spec(fake_bin: str, project: Path):
    def make(**kw) -> RunSpec:
        base = dict(
            project_dir=project,
            prompt="run task 03",
            model="Sonnet",
            effort="medium",
            session_id=str(uuid.uuid4()),
            claude_bin=fake_bin,
            timeout_s=20,
            kill_grace_s=1,
        )
        base.update(kw)
        return RunSpec(**base)

    return make


@pytest.fixture
def scenario(monkeypatch, tmp_path: Path):
    log_file = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log_file))

    def set_(name: str) -> Path:
        monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", name)
        return log_file

    return set_


def calls(log_file: Path) -> list[dict]:
    return [json.loads(line) for line in log_file.read_text().splitlines()]


# --- results ------------------------------------------------------------------------------------


async def test_done(make_spec, scenario):
    log_file = scenario("done")
    spec = make_spec()
    events: list[dict] = []
    out = await run_task(spec, on_event=events.append)
    assert out.kind == "result"
    assert out.result and out.result.status == "DONE"
    assert out.result.commit == "abc1234"
    assert out.session_id == spec.session_id
    assert out.session_started and out.model == "claude-sonnet-5-5"
    assert out.exit_code == 0 and out.num_turns == 4 and out.cost_usd == 0.01
    assert out.last_tool == "Bash(uv run pytest)"
    assert len(out.rate_limits) == 1
    assert {e["type"] for e in events} >= {"system", "assistant", "rate_limit_event", "result"}
    argv = calls(log_file)[0]["argv"]
    assert argv[argv.index("--model") + 1] == "sonnet"
    assert argv[argv.index("--session-id") + 1] == spec.session_id
    assert "--resume" not in argv


async def test_review_with_questions(make_spec, scenario):
    scenario("review")
    out = await run_task(make_spec())
    assert out.kind == "result"
    assert out.result.status == "REVIEW"
    assert out.result.questions == ["Which port?", "Keep the old API?"]


async def test_review_without_questions_fails(make_spec, scenario):
    scenario("review_no_questions")
    out = await run_task(make_spec())
    assert out.kind == "task_failure"
    assert out.reason == "REVIEW without questions"


async def test_blocked_with_denials(make_spec, scenario):
    scenario("blocked")
    out = await run_task(make_spec())
    assert out.kind == "result" and out.result.status == "BLOCKED"
    assert out.permission_denials[0]["tool_input"]["command"] == "mkdir x"


async def test_result_text_json_fallback(make_spec, scenario):
    scenario("text_json")
    out = await run_task(make_spec())
    assert out.kind == "result" and out.result.status == "DONE"


@pytest.mark.parametrize("name", ["invalid", "invalid_schema"])
async def test_invalid_output_is_failure_not_crash(make_spec, scenario, name):
    scenario(name)
    out = await run_task(make_spec())
    assert out.kind == "task_failure"
    assert out.reason.startswith("no result")


async def test_no_result_line(make_spec, scenario):
    scenario("no_result")
    out = await run_task(make_spec())
    assert out.kind == "task_failure" and out.reason.startswith("no result")


async def test_long_stdout_line(make_spec, scenario):
    scenario("big_line")
    out = await run_task(make_spec())
    assert out.kind == "result"


async def test_summary_truncated_and_redacted(make_spec, monkeypatch, tmp_path):
    token = "123456789:" + "A" * 35
    so = {
        "status": "DONE",
        "summary": f"token {token} " + "x" * 500,
        "questions": [],
        "commit": None,
        "tests": None,
    }
    f = tmp_path / "s.json"
    f.write_text(json.dumps({"scenario": "custom", "result": so}))
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO_FILE", str(f))
    out = await run_task(make_spec())
    assert out.kind == "result"
    assert len(out.result.summary) <= 300
    assert token not in out.result.summary and "<redacted>" in out.result.summary


# --- errors -------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["transient", "overloaded"])
async def test_transient(make_spec, scenario, name):
    scenario(name)
    out = await run_task(make_spec())
    assert out.kind == "transient"
    assert out.exit_code == 1


async def test_usage_limit_reset_from_event(make_spec, scenario):
    scenario("usage_limit")
    out = await run_task(make_spec())
    assert out.kind == "usage_limit"
    assert out.reset_at == 1796112000
    assert "session limit" in out.reason


async def test_usage_limit_reset_from_text(make_spec, scenario):
    scenario("usage_limit_text")
    out = await run_task(make_spec())
    assert out.kind == "usage_limit"
    when = datetime.fromtimestamp(out.reset_at, ZoneInfo("Europe/Berlin"))
    assert (when.hour, when.minute) == (23, 30)
    assert 0 < out.reset_at - time.time() <= 24 * 3600


async def test_usage_limit_real_result_line(make_spec, scenario):
    scenario("usage_limit_real")
    out = await run_task(make_spec())
    assert out.kind == "usage_limit"
    assert out.reason == "You've hit your 5-hour limit · resets 3:10pm (Asia/Tehran)"
    when = datetime.fromtimestamp(out.reset_at, ZoneInfo("Asia/Tehran"))
    assert (when.hour, when.minute) == (15, 10)


async def test_usage_limit_unknown_reset_is_none(make_spec, scenario):
    scenario("usage_limit_unknown")
    out = await run_task(make_spec())
    assert (out.kind, out.reset_at) == ("usage_limit", None)


async def test_auth_error_holds(make_spec, scenario):
    scenario("auth")
    out = await run_task(make_spec())
    assert out.kind == "config_error" and out.hold
    assert "claude /login" in out.reason


async def test_unknown_model(make_spec, scenario):
    scenario("unknown_model")
    out = await run_task(make_spec(model="nope"))
    assert out.kind == "config_error" and not out.hold
    assert out.reason == "unknown model nope"


async def test_max_turns(make_spec, scenario):
    scenario("max_turns")
    out = await run_task(make_spec(max_turns=3))
    assert out.kind == "task_failure" and out.reason == "hit max turns 3"


async def test_bad_flag_is_config_error(make_spec, scenario):
    scenario("bad_flag")
    out = await run_task(make_spec())
    assert out.kind == "config_error"
    assert "unknown option" in out.reason


async def test_killed_by_foreign_signal_is_transient(make_spec, scenario):
    scenario("killed")
    out = await run_task(make_spec())
    assert out.kind == "transient"
    assert out.session_started


async def test_missing_binary(make_spec, scenario):
    scenario("done")
    out = await run_task(make_spec(claude_bin="/nonexistent/claude"))
    assert out.kind == "config_error" and out.hold


async def test_resume_without_conversation_relaunches(make_spec, scenario):
    log_file = scenario("no_conversation")
    spec = make_spec(resume=True, prompt="CTC: continue", original_prompt="run task 03")
    out = await run_task(spec)
    assert out.kind == "result"
    first, second = (c["argv"] for c in calls(log_file))
    assert "--resume" in first and first[first.index("-p") + 1] == "CTC: continue"
    assert "--session-id" in second and second[second.index("-p") + 1] == "run task 03"


@pytest.mark.parametrize(
    "kw, msg",
    [
        ({"effort": "bogus"}, "invalid effort"),
        ({"session_id": "not-a-uuid"}, "invalid session id"),
        ({"project_dir": Path("/nonexistent/dir")}, "project folder not found"),
    ],
)
async def test_spec_validation(make_spec, scenario, kw, msg):
    log_file = scenario("done")
    out = await run_task(make_spec(**kw))
    assert out.kind == "config_error" and msg in out.reason
    assert not log_file.exists()  # never launched


# --- timeout and cancellation -------------------------------------------------------------------


async def test_timeout_kills_group(make_spec, scenario):
    scenario("hang")
    t0 = time.monotonic()
    out = await run_task(make_spec(timeout_s=1))
    assert out.kind == "timeout"
    assert out.last_tool == "Bash(python3 long_job.py)"
    assert time.monotonic() - t0 < 6


async def test_timeout_sigkill_after_grace(make_spec, scenario):
    scenario("hang_ignore_term")
    t0 = time.monotonic()
    out = await run_task(make_spec(timeout_s=1, kill_grace_s=0.5))
    assert out.kind == "timeout"
    assert out.exit_code == -9
    assert time.monotonic() - t0 < 6


async def test_cancel_event(make_spec, scenario):
    scenario("hang")
    cancel = asyncio.Event()
    task = asyncio.create_task(run_task(make_spec(), cancel=cancel))
    await asyncio.sleep(0.5)
    cancel.set()
    out = await asyncio.wait_for(task, 5)
    assert out.kind == "cancelled"


async def test_task_cancellation_kills_process(make_spec, scenario, monkeypatch):
    scenario("hang")
    pids: list[int] = []
    real = asyncio.create_subprocess_exec

    async def spy(*a, **kw):
        proc = await real(*a, **kw)
        pids.append(proc.pid)
        return proc

    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", spy)
    task = asyncio.create_task(run_task(make_spec()))
    await asyncio.sleep(0.5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    import os

    with pytest.raises(ProcessLookupError):
        os.killpg(pids[0], 0)


# --- helpers ------------------------------------------------------------------------------------


async def test_child_env_strips_secrets(make_spec, scenario, monkeypatch):
    log_file = scenario("done")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("ALLOWED_USER_ID", "42")
    monkeypatch.setenv("CTC_DATA_DIR", "/x")
    await run_task(make_spec())
    keys = calls(log_file)[0]["env_keys"]
    assert not {"TELEGRAM_BOT_TOKEN", "ALLOWED_USER_ID", "CTC_DATA_DIR"} & set(keys)
    assert "PATH" in keys


def test_child_env_pure():
    env = child_env({"PATH": "/bin", "CTC_X": "1", "TELEGRAM_BOT_TOKEN": "t", "HOME": "/h"})
    assert env == {"PATH": "/bin", "HOME": "/h"}


def test_build_argv_flags(make_spec):
    spec = make_spec(allowed_tools=["Bash(git *)", "mcp__proactive"], extra_args=["--x"])
    argv = build_argv(spec, prompt="p", resume=True)
    assert argv[1:3] == ["-p", "p"]
    assert argv[argv.index("--effort") + 1] == "medium"
    assert argv[argv.index("--output-format") + 1] == "stream-json" and "--verbose" in argv
    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"
    assert argv[argv.index("--permission-prompts") + 1] == "none"
    assert argv[argv.index("--max-turns") + 1] == "300"
    i = argv.index("--allowedTools")
    assert argv[i + 1 : i + 3] == ["Bash(git *)", "mcp__proactive"]
    assert argv[argv.index("--resume") + 1] == spec.session_id
    assert json.loads(argv[argv.index("--json-schema") + 1]) == runner.RESULT_SCHEMA
    assert argv[-1] == "--x"


def test_log_line_truncates_prompt(make_spec):
    argv = build_argv(make_spec(), prompt="x" * 500, resume=False)
    line = format_argv_for_log(argv)
    assert "x" * 100 not in line
    assert "<RESULT_SCHEMA>" in line and "<RUN_RULES" in line
    assert len(line) < 600


def test_redact():
    assert "<redacted>" in redact("bot 123456789:" + "A" * 35)
    assert redact("TELEGRAM_BOT_TOKEN=abc123") == "TELEGRAM_BOT_TOKEN=<redacted>"
    assert "sk-ant-" not in redact("key sk-ant-oat01-abcdefghijklmnop")
    assert redact("plain text") == "plain text"


def test_parse_reset_text():
    now = datetime(2026, 11, 29, 16, 0, tzinfo=ZoneInfo("UTC"))
    ts = runner.parse_reset_text("limit · resets 3pm", now)
    assert datetime.fromtimestamp(ts, ZoneInfo("UTC")) == datetime(
        2026, 11, 30, 15, 0, tzinfo=ZoneInfo("UTC")
    )
    ts = runner.parse_reset_text("resets 5:30pm", now)
    assert datetime.fromtimestamp(ts, ZoneInfo("UTC")).hour == 17
    assert runner.parse_reset_text("no time here", now) is None


async def test_on_spawn_gets_the_process_group_id(make_spec, scenario):
    scenario("done")
    pids: list[int] = []
    out = await run_task(make_spec(), on_spawn=pids.append)
    assert out.kind == "result" and len(pids) == 1 and pids[0] > 1


def test_argv_with_permission_tool_and_deny_rules(make_spec):
    tool = runner.PermissionTool(
        mcp_config='{"mcpServers":{"ctc":{"env":{"T":"tok"}}}}', tool="mcp__ctc__approve"
    )
    spec = make_spec()
    spec.permission_tool = tool
    spec.disallowed_tools = ["Read(**/.env)", "Bash(git push --force*)"]
    argv = build_argv(spec, prompt="hi", resume=False)
    assert "--permission-prompts" not in argv
    assert argv[argv.index("--mcp-config") + 1] == tool.mcp_config
    assert argv[argv.index("--permission-prompt-tool") + 1] == "mcp__ctc__approve"
    i = argv.index("--disallowedTools")
    assert argv[i + 1 : i + 3] == spec.disallowed_tools and argv[i + 3] == "--session-id"
    line = format_argv_for_log(argv)
    assert "tok" not in line and "<MCP_CONFIG>" in line
    assert "--disallowedTools <2 deny rules> --session-id" in line


def test_default_spec_carries_the_hard_deny_rules(make_spec):
    argv = build_argv(make_spec(), prompt="hi", resume=False)
    rules = argv[argv.index("--disallowedTools") + 1 :]
    assert "Read(~/.ssh/**)" in rules and "Read(**/.env)" in rules


# --- token usage (task 15) ----------------------------------------------------------------------


def tokens(outcome):
    return [getattr(outcome, name) for name in runner.TOKEN_FIELDS]


async def test_usage_is_read_from_the_result(make_spec, scenario):
    scenario("done")
    assert tokens(await run_task(make_spec())) == [1_000, 2_000, 3_000, 94_000]


async def test_usage_of_several_result_lines_is_added_up(make_spec, scenario):
    scenario("two_results")
    assert tokens(await run_task(make_spec())) == [2_000, 4_000, 6_000, 188_000]


async def test_missing_usage_is_none(make_spec, scenario):
    scenario("no_usage")
    outcome = await run_task(make_spec())
    assert outcome.kind == "result" and tokens(outcome) == [None] * 4
