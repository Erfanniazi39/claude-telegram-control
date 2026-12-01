"""A fake `claude` CLI for runner tests.

Selected with CLAUDE_BIN (through a small wrapper script, see tests/test_runner.py). Behaviour:

- FAKE_CLAUDE_SCENARIO: which scenario to play (see SCENARIOS below). Default "done".
- FAKE_CLAUDE_SCENARIO_FILE: JSON file {"scenario": ..., "result": {...}}, overrides it.
- FAKE_CLAUDE_SCENARIO_MAP: JSON {"<text in the prompt>": "<scenario>"}; the first key found in the
  -p prompt wins (e.g. {"task 02": "review"}), so one chain can mix outcomes.
- FAKE_CLAUDE_GATE: file path for the "gate" scenario: it runs until the file exists, then DONE.
- FAKE_CLAUDE_LOG: file; each call appends {"argv": [...], "env_keys": [...]}.
- FAKE_CLAUDE_PERMISSION: JSON {"tool_name": ..., "input": {...}} for the "permission" scenario,
  which acts as an MCP client like the real CLI: it starts the server from --mcp-config, calls the
  --permission-prompt-tool and finishes DONE (allowed), BLOCKED (denied) or aborted (interrupt).
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time

USAGE = {
    "input_tokens": 1_000,
    "output_tokens": 2_000,
    "cache_creation_input_tokens": 3_000,
    "cache_read_input_tokens": 94_000,
}


def emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def arg(argv: list[str], flag: str) -> str | None:
    return argv[argv.index(flag) + 1] if flag in argv else None


def session_of(argv: list[str]) -> str:
    fallback = "00000000-0000-4000-8000-000000000000"
    return arg(argv, "--session-id") or arg(argv, "--resume") or fallback


def init(argv: list[str]) -> None:
    emit(
        {
            "type": "system",
            "subtype": "init",
            "session_id": session_of(argv),
            "model": f"claude-{arg(argv, '--model')}-5-5",
            "permissionMode": arg(argv, "--permission-mode"),
            "cwd": os.getcwd(),
        }
    )


def rate_limit(
    status: str = "allowed",
    resets_at: int = 1796112000,
    window: str = "five_hour",
    utilization: float | None = None,
) -> None:
    if utilization is None:
        utilization = 1.0 if status == "rejected" else 0.2
    emit(
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": status,
                "resetsAt": resets_at,
                "rateLimitType": window,
                "utilization": utilization,
            },
        }
    )


def tool_use(name: str, inp: dict) -> None:
    emit(
        {
            "type": "assistant",
            "message": {
                "content": [{"type": "tool_use", "id": "toolu_1", "name": name, "input": inp}]
            },
        }
    )


def result(argv: list[str], **kw) -> None:
    base = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": "",
        "session_id": session_of(argv),
        "num_turns": 4,
        "terminal_reason": "completed",
        "api_error_status": None,
        "duration_ms": 1234,
        "total_cost_usd": 0.01,
        "permission_denials": [],
        "usage": USAGE,
    }
    base.update(kw)
    emit(base)


def structured(argv: list[str], so: dict, **kw) -> None:
    result(argv, result=json.dumps(so), structured_output=so, **kw)


def ok(status: str, questions: list[str] | None = None, summary: str = "All good.") -> dict:
    return {
        "status": status,
        "summary": summary,
        "questions": questions or [],
        "commit": "abc1234" if status == "DONE" else None,
        "tests": "3 passed, 0 failed",
    }


def ask_permission(argv: list[str], tool_name: str, tool_input: dict) -> dict:
    """What the real CLI does for a call its rules don't decide (verified contract)."""
    tool = arg(argv, "--permission-prompt-tool")
    if tool is None:  # --permission-prompts none: denied without asking
        return {"behavior": "deny", "message": "denied automatically"}
    _, server_name, tool_short = tool.split("__", 2)
    spec = json.loads(arg(argv, "--mcp-config") or "{}")["mcpServers"][server_name]
    proc = subprocess.Popen(
        [spec["command"], *spec.get("args", [])],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env={**os.environ, **spec.get("env", {})},
    )

    def rpc(msg: dict) -> None:
        proc.stdin.write((json.dumps({"jsonrpc": "2.0", **msg}) + "\n").encode())
        proc.stdin.flush()

    def response(msg_id: int) -> dict:
        while line := proc.stdout.readline():
            msg = json.loads(line)
            if msg.get("id") == msg_id:
                return msg
        raise RuntimeError("permission server closed")

    rpc({"id": 0, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}})
    response(0)
    rpc({"method": "notifications/initialized"})
    args = {"tool_name": tool_name, "input": tool_input, "tool_use_id": "toolu_perm"}
    meta = {"progressToken": 1}
    rpc(
        {
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_short, "arguments": args, "_meta": meta},
        }
    )
    reply = response(1)
    proc.stdin.close()
    proc.wait(10)
    return json.loads(reply["result"]["content"][0]["text"])


def main() -> int:
    argv = sys.argv[1:]
    scenario = os.environ.get("FAKE_CLAUDE_SCENARIO", "done")
    custom: dict | None = None
    if path := os.environ.get("FAKE_CLAUDE_SCENARIO_FILE"):
        with open(path) as f:
            data = json.load(f)
        scenario = data.get("scenario", scenario)
        custom = data.get("result")
    if mapping := os.environ.get("FAKE_CLAUDE_SCENARIO_MAP"):
        prompt = arg(argv, "-p") or ""
        scenario = next((s for key, s in json.loads(mapping).items() if key in prompt), scenario)
    if path := os.environ.get("FAKE_CLAUDE_LOG"):
        with open(path, "a") as f:
            f.write(json.dumps({"argv": argv, "env_keys": sorted(os.environ)}) + "\n")

    if scenario == "no_conversation" and "--resume" in argv:
        sys.stderr.write(f"No conversation found with session ID: {session_of(argv)}\n")
        return 1
    if scenario == "bad_flag":
        sys.stderr.write("error: unknown option '--bogus'\n")
        return 1
    if scenario == "killed":
        init(argv)
        os.kill(os.getpid(), signal.SIGKILL)

    init(argv)
    rate_limit("rejected" if scenario == "usage_limit" else "allowed")

    if scenario == "usage_warning":
        rate_limit("allowed_warning", 1796200000, "seven_day", 0.8)

    if scenario in ("done", "no_conversation", "usage_warning"):
        tool_use("Bash", {"command": "uv run pytest"})
        structured(argv, ok("DONE"))
    elif scenario == "two_results":  # a background subagent: one result line per part
        structured(argv, ok("DONE"))
        rate_limit(utilization=0.26)
        structured(argv, ok("DONE"))
    elif scenario == "no_usage":
        structured(argv, ok("DONE"), usage=None)
    elif scenario == "custom":
        structured(argv, custom or ok("DONE"))
    elif scenario == "review":
        structured(argv, ok("REVIEW", ["Which port?", "Keep the old API?"], "Need input."))
    elif scenario == "review_no_questions":
        structured(argv, ok("REVIEW"))
    elif scenario == "blocked":
        denial = {"tool_name": "Bash", "tool_use_id": "t1", "tool_input": {"command": "mkdir x"}}
        structured(argv, ok("BLOCKED", summary="Need Bash(mkdir x)."), permission_denials=[denial])
    elif scenario == "text_json":  # no structured_output, but result text is the JSON
        result(argv, result=json.dumps(ok("DONE")))
    elif scenario == "invalid":
        result(argv, result="I finished, I think. Bye!")
    elif scenario == "invalid_schema":
        result(argv, structured_output={"status": "MAYBE", "summary": "x"})
    elif scenario == "transient":
        result(
            argv,
            is_error=True,
            result="API Error: Connection refused (ECONNREFUSED)",
            terminal_reason="api_error",
            num_turns=1,
        )
        return 1
    elif scenario == "overloaded":
        result(
            argv,
            is_error=True,
            result="API Error: Overloaded",
            terminal_reason="api_error",
            api_error_status=529,
        )
        return 1
    elif scenario == "usage_limit":
        result(
            argv,
            is_error=True,
            result="You've hit your session limit · resets 3pm",
            terminal_reason="api_error",
            api_error_status=429,
        )
        return 1
    elif scenario == "usage_limit_text":  # no rejected event: reset time from the text
        result(
            argv,
            is_error=True,
            result="Usage limit reached · resets 11:30pm (Europe/Berlin)",
            terminal_reason="api_error",
            api_error_status=429,
        )
        return 1
    elif scenario == "usage_limit_real":  # the result line of a real hit (2026-11-29), no event
        result(
            argv,
            is_error=True,
            result="You've hit your 5-hour limit · resets 3:10pm (Asia/Tehran)",
            terminal_reason="api_error",
            api_error_status=429,
            api_error_type="rate_limit_error",
            api_error="usage_limit_reached",
            total_cost_usd=0,
            num_turns=1,
        )
        return 1
    elif scenario == "usage_limit_unknown":  # no rejected event and no reset time in the text
        result(
            argv,
            is_error=True,
            result="Usage limit reached",
            terminal_reason="api_error",
            api_error_status=429,
        )
        return 1
    elif scenario == "auth":
        result(
            argv,
            is_error=True,
            result="Invalid API key · Please run /login",
            terminal_reason="api_error",
            api_error_status=401,
        )
        return 1
    elif scenario == "unknown_model":
        result(
            argv,
            is_error=True,
            result="There's an issue with the selected model",
            terminal_reason="api_error",
            api_error_status=404,
        )
        return 1
    elif scenario == "max_turns":
        result(
            argv,
            subtype="error_max_turns",
            is_error=True,
            terminal_reason="max_turns",
            errors=["Reached maximum number of turns (3)"],
        )
        return 1
    elif scenario == "no_result":
        return 0
    elif scenario == "permission":
        request = json.loads(
            os.environ.get("FAKE_CLAUDE_PERMISSION")
            or '{"tool_name": "Bash", "input": {"command": "docker compose up"}}'
        )
        tool_use(request["tool_name"], request["input"])
        decision = ask_permission(argv, request["tool_name"], request["input"])
        denial = {
            "tool_name": request["tool_name"],
            "tool_use_id": "toolu_perm",
            "tool_input": request["input"],
        }
        if decision["behavior"] == "allow":
            assert decision["updatedInput"] == request["input"]
            structured(argv, ok("DONE", summary="Allowed and ran it."))
        elif decision.get("interrupt"):
            result(
                argv,
                subtype="error_during_execution",
                is_error=True,
                result=None,
                terminal_reason="aborted_tools",
                permission_denials=[denial],
            )
            return 1
        else:
            summary = "Denied: " + decision["message"][:120]
            structured(argv, ok("BLOCKED", summary=summary), permission_denials=[denial])
    elif scenario == "big_line":
        tool_use("Write", {"file_path": "x.txt", "content": "y" * 300_000})
        structured(argv, ok("DONE"))
    elif scenario == "gate":
        tool_use("Bash", {"command": "sleep until the gate opens"})
        gate = os.environ["FAKE_CLAUDE_GATE"]
        while not os.path.exists(gate):
            time.sleep(0.02)
        structured(argv, ok("DONE"))
    elif scenario in ("hang", "hang_ignore_term"):
        if scenario == "hang_ignore_term":
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        tool_use("Bash", {"command": "python3 long_job.py"})
        while True:
            time.sleep(0.1)
    else:
        sys.stderr.write(f"fake_claude: unknown scenario {scenario}\n")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
