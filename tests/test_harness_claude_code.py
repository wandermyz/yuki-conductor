"""Tests for running Claude Code through run_agent."""

import json
import os
import signal
import subprocess
import sys
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from yuki_conductor.harness.claude_code import ClaudeCodeHarness
from yuki_conductor.harness.process import run_agent, running_runs

CLAUDE = ClaudeCodeHarness()


def _stream(*records: dict) -> str:
    """Build NDJSON stdout as the CLI's stream-json format emits it."""
    return "".join(json.dumps(r) + "\n" for r in records)


def _result_record(result="ok", session_id="s", **extra) -> dict:
    return {"type": "result", "subtype": "success", "result": result,
            "session_id": session_id, **extra}


def _mock_popen(stdout="", stderr="", returncode=0):
    """Create a mock Popen whose stdout/stderr iterate like line-buffered pipes."""
    mock = MagicMock(spec=subprocess.Popen)
    mock.stdout = iter(stdout.splitlines(keepends=True))
    mock.stderr = iter(stderr.splitlines(keepends=True))
    mock.communicate.return_value = (stdout, stderr)
    mock.wait.return_value = returncode
    mock.returncode = returncode
    mock.pid = 99999
    return mock


def test_basic_call():
    output = _stream(_result_record("Hello!", "sess_123"))
    mock_proc = _mock_popen(stdout=output)
    with patch("subprocess.Popen", return_value=mock_proc) as mock_cls:
        result = run_agent(CLAUDE, "hi")

    assert result.text == "Hello!"
    assert result.session_id == "sess_123"
    assert not result.is_error

    cmd = mock_cls.call_args[0][0]
    cmd_str = " ".join(cmd) if isinstance(cmd, list) else cmd
    assert "claude" in cmd_str
    assert "-p" in cmd_str
    assert "--permission-mode auto" in cmd_str
    assert "--dangerously-skip-permissions" not in cmd_str
    assert "--output-format" in cmd_str
    assert "stream-json" in cmd_str
    assert "--verbose" in cmd_str
    assert "hi" in cmd_str


def test_runs_in_flight_are_counted_by_kind():
    seen = {}
    mock_proc = _mock_popen(stdout=_stream(_result_record()))

    def popen(*args, **kwargs):
        seen.update(running_runs())
        return mock_proc

    with patch("subprocess.Popen", side_effect=popen):
        run_agent(CLAUDE, "hi", kind="task")

    assert seen == {"task": 1}
    assert running_runs() == {}


def test_failed_launch_is_not_left_counted():
    with patch("subprocess.Popen", side_effect=FileNotFoundError):
        run_agent(CLAUDE, "hi")
    assert running_runs() == {}


def test_intermediate_steps_are_streamed_to_callback():
    """Tool calls arrive as events before the final result is returned."""
    output = _stream(
        {"type": "system", "subtype": "init", "model": "opus", "session_id": "s1"},
        {"type": "assistant", "message": {"content": [
            {"type": "text", "text": "Let me look."},
            {"type": "tool_use", "id": "t1", "name": "Read",
             "input": {"file_path": "/tmp/a.py"}},
        ]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "file body"},
        ]}},
        _result_record("done", "s1"),
    )
    seen = []
    mock_proc = _mock_popen(stdout=output)
    with patch("subprocess.Popen", return_value=mock_proc):
        result = run_agent(CLAUDE, "go", on_event=seen.append)

    assert result.text == "done"
    assert [e.kind for e in seen] == ["init", "text", "tool_use", "tool_result"]
    assert seen[2].label == "Read(/tmp/a.py)"
    assert seen[3].detail["tool_use_id"] == "t1"


def test_callback_exception_does_not_abort_run():
    output = _stream(
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}},
        ]}},
        _result_record("finished", "s1"),
    )

    def boom(_event):
        raise RuntimeError("subscriber died")

    mock_proc = _mock_popen(stdout=output)
    with patch("subprocess.Popen", return_value=mock_proc):
        result = run_agent(CLAUDE, "go", on_event=boom)

    assert result.text == "finished"
    assert not result.is_error


def test_usage_and_cost_from_result_record():
    output = _stream(
        _result_record(
            "ok", "s1",
            total_cost_usd=0.42,
            usage={"input_tokens": 120, "output_tokens": 35},
        )
    )
    mock_proc = _mock_popen(stdout=output)
    with patch("subprocess.Popen", return_value=mock_proc):
        result = run_agent(CLAUDE, "hi")

    assert result.input_tokens == 120
    assert result.output_tokens == 35
    assert result.cost_usd == 0.42


def test_default_model_flag_when_unset():
    """Resolve the default alias explicitly, including on resumed turns."""
    mock_proc = _mock_popen(stdout=_stream(_result_record()))
    with patch("subprocess.Popen", return_value=mock_proc) as mock_cls:
        run_agent(CLAUDE, "hi", model=None)

    cmd = mock_cls.call_args[0][0]
    assert cmd[cmd.index("--model") + 1] == "sonnet"


def test_model_flag_when_pinned():
    mock_proc = _mock_popen(stdout=_stream(_result_record()))
    with patch("subprocess.Popen", return_value=mock_proc) as mock_cls:
        run_agent(CLAUDE, "hi", model="opus")
    cmd = mock_cls.call_args[0][0]
    assert cmd[cmd.index("--model") + 1] == "opus"


def test_model_picker_offers_configured_aliases():
    assert CLAUDE.default_model() == "sonnet"
    assert [(m.id, m.label) for m in CLAUDE.models()] == [
        ("sonnet", "sonnet"), ("opus", "opus"),
    ]


def test_resume_session():
    output = _stream(_result_record("Resumed!", "sess_456"))
    mock_proc = _mock_popen(stdout=output)
    with patch("subprocess.Popen", return_value=mock_proc) as mock_cls:
        result = run_agent(CLAUDE, "continue", session_id="sess_456")

    cmd = mock_cls.call_args[0][0]
    cmd_str = " ".join(cmd) if isinstance(cmd, list) else cmd
    assert "-r" in cmd_str
    assert "sess_456" in cmd_str
    assert result.text == "Resumed!"


def test_timeout():
    """A silent CLI is killed by the idle watchdog and reported as a timeout."""
    killed = threading.Event()

    def hanging_stdout():
        # Emulate a pipe that yields nothing until the process is killed.
        killed.wait(5)
        return
        yield  # pragma: no cover — makes this a generator

    mock_proc = _mock_popen()
    mock_proc.stdout = hanging_stdout()

    with patch("subprocess.Popen", return_value=mock_proc), \
         patch("yuki_conductor.harness.process._kill_tree", side_effect=lambda p: killed.set()) as kill:
        result = run_agent(CLAUDE, "slow prompt", timeout=0.05)

    assert result.is_error
    assert "no output" in result.text
    kill.assert_called_once()


def test_slow_but_chatty_run_is_not_killed():
    """The deadline is idle-based: steady output past the timeout must survive."""
    records = [
        {"type": "assistant", "message": {"content": [{"type": "text", "text": f"step {i}"}]}}
        for i in range(6)
    ]
    lines = _stream(*records, _result_record("Done!", "sess_slow")).splitlines(keepends=True)

    def trickling_stdout():
        for line in lines:
            time.sleep(0.05)
            yield line

    mock_proc = _mock_popen()
    mock_proc.stdout = trickling_stdout()

    with patch("subprocess.Popen", return_value=mock_proc), \
         patch("yuki_conductor.harness.process._kill_tree") as kill:
        # Total runtime (~0.35s) far exceeds the timeout; no single gap does.
        result = run_agent(CLAUDE, "slow prompt", timeout=0.2)

    assert not result.is_error
    assert result.text == "Done!"
    kill.assert_not_called()


def test_cli_not_found():
    with patch("subprocess.Popen", side_effect=FileNotFoundError):
        result = run_agent(CLAUDE, "hello")

    assert result.is_error
    assert "not found" in result.text


def test_nonzero_exit():
    mock_proc = _mock_popen(returncode=1, stderr="Some error")
    with patch("subprocess.Popen", return_value=mock_proc):
        result = run_agent(CLAUDE, "bad prompt")

    assert result.is_error
    assert "Some error" in result.text


def test_no_truncation():
    """The runner returns the full text; length limits belong to each platform."""
    long_text = "x" * 5000
    mock_proc = _mock_popen(stdout=_stream(_result_record(long_text, "s1")))
    with patch("subprocess.Popen", return_value=mock_proc):
        result = run_agent(CLAUDE, "big")

    assert result.text == long_text


def test_unset_claudecode_env():
    """Verify CLAUDECODE is removed from subprocess env."""
    import os

    original = os.environ.get("CLAUDECODE")
    os.environ["CLAUDECODE"] = "test_value"
    try:
        mock_proc = _mock_popen(stdout=_stream(_result_record()))
        with patch("subprocess.Popen", return_value=mock_proc) as mock_cls:
            run_agent(CLAUDE, "test")

        env = mock_cls.call_args[1]["env"]
        assert "CLAUDECODE" not in env
    finally:
        if original is None:
            os.environ.pop("CLAUDECODE", None)
        else:
            os.environ["CLAUDECODE"] = original


def test_non_json_output():
    """Garbage on stdout with no result record still surfaces as the reply."""
    mock_proc = _mock_popen(stdout="plain text response\n")
    with patch("subprocess.Popen", return_value=mock_proc):
        result = run_agent(CLAUDE, "test")

    assert result.text == "plain text response"
    assert not result.is_error


def test_cancel_returns_stopped_message():
    """A cancelled process returns a non-error stopped message."""
    from yuki_conductor.harness.process import cancel_process

    mock_proc = _mock_popen(returncode=1)
    with patch("subprocess.Popen", return_value=mock_proc), \
         patch("yuki_conductor.harness.process._kill_tree"):
        original_wait = mock_proc.wait

        def wait_with_cancel(*a, **kw):
            # Simulate: while waiting, someone calls cancel_process
            cancel_process("conv_cancel_test")
            return original_wait(*a, **kw)

        mock_proc.wait = wait_with_cancel
        result = run_agent(CLAUDE, "test", conversation_key="conv_cancel_test")

    assert not result.is_error
    assert "stopped" in result.text


@pytest.mark.skipif(sys.platform == "win32", reason="process groups are POSIX")
def test_cancel_kills_only_the_agent_process_group():
    """Cancelling a real agent must not signal the daemon's own process group.

    `_kill_tree` uses killpg; if the agent inherited our group, the SIGTERM
    would land on this test process (in production: the daemon) as well.
    """
    from yuki_conductor.harness.base import Launch
    from yuki_conductor.harness.process import cancel_process

    sleeper = MagicMock(wraps=CLAUDE)
    sleeper.launch.return_value = Launch(argv=["sleep", "30"], env=dict(os.environ))
    sleeper.new_parser.return_value = CLAUDE.new_parser()
    sleeper.label, sleeper.bin = CLAUDE.label, "sleep"

    got_sigterm = threading.Event()
    previous = signal.signal(signal.SIGTERM, lambda *_: got_sigterm.set())
    try:
        threading.Timer(0.5, cancel_process, args=("conv_pgid_test",)).start()
        result = run_agent(sleeper, "test", conversation_key="conv_pgid_test")
        time.sleep(0.2)
    finally:
        signal.signal(signal.SIGTERM, previous)

    assert result.text == "(stopped by user)"
    assert not got_sigterm.is_set()


def test_context_is_the_last_call_of_the_turn():
    """Two model calls: the window is what the second one carried."""
    output = _stream(
        {"type": "system", "subtype": "init", "model": "claude-opus-5", "session_id": "s1"},
        {"type": "assistant", "parent_tool_use_id": None, "message": {
            "model": "claude-opus-5",
            "usage": {"input_tokens": 4, "cache_creation_input_tokens": 30000,
                      "cache_read_input_tokens": 0, "output_tokens": 120},
            "content": [{"type": "tool_use", "id": "t1", "name": "Read",
                         "input": {"file_path": "a.py"}}]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "body"}]}},
        {"type": "assistant", "parent_tool_use_id": None, "message": {
            "model": "claude-opus-5",
            "usage": {"input_tokens": 6, "cache_creation_input_tokens": 0,
                      "cache_read_input_tokens": 30100, "output_tokens": 20},
            "content": [{"type": "text", "text": "done"}]}},
        _result_record(
            "done", "s1", num_turns=2,
            usage={"input_tokens": 10, "cache_creation_input_tokens": 30000,
                   "cache_read_input_tokens": 30100, "output_tokens": 140},
            modelUsage={"claude-opus-5": {"contextWindow": 200000, "maxOutputTokens": 128000}},
        ),
    )
    with patch("subprocess.Popen", return_value=_mock_popen(stdout=output)):
        result = run_agent(CLAUDE, "go")

    assert result.context_tokens == 6 + 30100
    assert result.context_window == 200000


def test_task_id_reaches_env_and_prompt():
    output = _stream(_result_record("ok", "s1"))
    mock_proc = _mock_popen(stdout=output)
    prompts = []

    def capture(*args, **kwargs):
        cmd = args[0]
        path = cmd[cmd.index("--append-system-prompt-file") + 1]
        prompts.append(open(path, encoding="utf-8").read())
        return mock_proc

    with patch("subprocess.Popen", side_effect=capture) as mock_cls:
        run_agent(CLAUDE, "go", task_id=12)

    assert mock_cls.call_args.kwargs["env"]["YUKI_TASK_ID"] == "12"
    assert "## Taskboard" in prompts[0]
    assert "task #12" in prompts[0]


def test_no_task_env_outside_the_taskboard():
    mock_proc = _mock_popen(stdout=_stream(_result_record()))
    with patch("subprocess.Popen", return_value=mock_proc) as mock_cls:
        run_agent(CLAUDE, "go")
    assert "YUKI_TASK_ID" not in mock_cls.call_args.kwargs["env"]


@pytest.mark.parametrize("model", [None, "opus"])
def test_run_selection_replaces_inherited_env(monkeypatch, model):
    monkeypatch.setenv("YUKI_CONDUCTOR_HARNESS", "codex")
    monkeypatch.setenv("YUKI_CONDUCTOR_MODEL", "stale-model")
    mock_proc = _mock_popen(stdout=_stream(_result_record()))
    with patch("subprocess.Popen", return_value=mock_proc) as mock_cls:
        run_agent(CLAUDE, "go", model=model)
    env = mock_cls.call_args.kwargs["env"]
    assert env["YUKI_CONDUCTOR_HARNESS"] == "claude-code"
    assert env["YUKI_CONDUCTOR_MODEL"] == (model or CLAUDE.default_model() or "")


def test_missing_session_is_flagged():
    mock_proc = _mock_popen(
        returncode=1, stderr="No conversation found with session ID: abc"
    )
    with patch("subprocess.Popen", return_value=mock_proc):
        result = run_agent(CLAUDE, "go", session_id="abc")
    assert result.is_error
    assert result.session_missing


def test_other_errors_are_not_missing_sessions():
    mock_proc = _mock_popen(returncode=1, stderr="Some error")
    with patch("subprocess.Popen", return_value=mock_proc):
        result = run_agent(CLAUDE, "go", session_id="abc")
    assert not result.session_missing


def test_session_exists(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    cwd = tmp_path / "my.repo" / ".claude" / "worktrees" / "task-1"
    cwd.mkdir(parents=True)
    encoded = "".join(c if c.isalnum() else "-" for c in str(cwd.resolve()))
    session_dir = tmp_path / "claude" / "projects" / encoded
    session_dir.mkdir(parents=True)
    (session_dir / "sess-1.jsonl").write_text("{}\n")

    assert CLAUDE.session_exists("sess-1", str(cwd))
    assert not CLAUDE.session_exists("sess-2", str(cwd))
    assert not CLAUDE.session_exists("sess-1", str(tmp_path))


def test_cancelled_run_is_flagged():
    from yuki_conductor.harness import process

    mock_proc = _mock_popen(returncode=-15)
    with (
        patch("subprocess.Popen", return_value=mock_proc),
        patch.object(process, "was_cancelled", return_value=True),
    ):
        result = run_agent(CLAUDE, "go", conversation_key="task:1")
    assert result.cancelled and not result.is_error


def test_cancelled_first_turn_keeps_its_session():
    """A first turn stopped midway never writes its result record; the session
    the init record named still holds its work, so the next turn resumes it."""
    from yuki_conductor.harness import process

    output = _stream(
        {"type": "system", "subtype": "init", "model": "claude-opus-5", "session_id": "new-s"},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "working"}]}},
    )
    mock_proc = _mock_popen(stdout=output, returncode=-15)
    with (
        patch("subprocess.Popen", return_value=mock_proc),
        patch.object(process, "was_cancelled", return_value=True),
    ):
        result = run_agent(CLAUDE, "go", conversation_key="conv")
    assert result.cancelled
    assert result.session_id == "new-s"


def test_failed_first_turn_keeps_its_session():
    output = _stream(
        {"type": "system", "subtype": "init", "model": "claude-opus-5", "session_id": "new-s"},
    )
    with patch("subprocess.Popen", return_value=_mock_popen(stdout=output, returncode=1)):
        result = run_agent(CLAUDE, "go")
    assert result.is_error
    assert result.session_id == "new-s"


def test_result_names_the_canonical_model():
    """modelUsage is keyed by what was asked for; canonicalModel is what answered."""
    output = _stream(_result_record("ok", "s1", modelUsage={
        "claude-opus-5-5[1m]": {"contextWindow": 1000000, "canonicalModel": "claude-opus-5-5"},
    }))
    with patch("subprocess.Popen", return_value=_mock_popen(stdout=output)):
        result = run_agent(CLAUDE, "go")
    assert result.model == "claude-opus-5-5"
    assert result.context_window == 1000000


def test_model_falls_back_to_the_usage_key_without_its_suffix():
    output = _stream(_result_record("ok", "s1", modelUsage={
        "claude-sonnet-5-5[1m]": {"contextWindow": 1000000},
    }))
    with patch("subprocess.Popen", return_value=_mock_popen(stdout=output)):
        assert run_agent(CLAUDE, "go").model == "claude-sonnet-5-5"


def test_picker_labels_the_default_without_its_suffix():
    from yuki_conductor.harness.claude_code import ClaudeCodeHarness

    assert ClaudeCodeHarness().default_label() == "sonnet"


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("session_id", [None, "existing"])
def test_wait_for_mcp_reaches_cli_settings(enabled, session_id):
    from pathlib import Path

    settings = {}
    proc = _mock_popen(stdout=_stream(_result_record()))

    def capture(argv, **kwargs):
        settings.update(json.loads(Path(argv[argv.index("--settings") + 1]).read_text()))
        return proc

    with patch("subprocess.Popen", side_effect=capture):
        run_agent(CLAUDE, "hi", wait_for_mcp=enabled, session_id=session_id)
    env = settings["env"]
    if enabled:
        assert env["MCP_CONNECTION_NONBLOCKING"] == "0"
        assert env["MCP_CONNECT_TIMEOUT_MS"] == "30000"
        assert env["MCP_TIMEOUT"] == "30000"
    else:
        assert "MCP_CONNECTION_NONBLOCKING" not in env
        assert "MCP_CONNECT_TIMEOUT_MS" not in env
        assert "MCP_TIMEOUT" not in env


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("session_id", [None, "sess-1"])
def test_permission_mode_is_explicit_for_new_and_resumed_turns(enabled, session_id):
    mock_proc = _mock_popen(stdout=_stream(_result_record()))
    with patch("subprocess.Popen", return_value=mock_proc) as mock_cls:
        run_agent(CLAUDE, "hi", skip_permissions=enabled, session_id=session_id)
    argv = mock_cls.call_args[0][0]
    assert argv[argv.index("--permission-mode") + 1] == (
        "bypassPermissions" if enabled else "auto"
    )
    assert argv[argv.index("--permission-prompts") + 1] == "none"
