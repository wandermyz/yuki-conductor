"""Run one agent turn as a subprocess, whatever the harness.

Owns everything that doesn't depend on the CLI being driven: the cancel
registry, the idle watchdog, draining stderr, and turning launch failures,
timeouts and cancels into a `RunResult`. Each harness only builds the command
line and parses stdout.
"""

import logging
import os
import subprocess
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext

from yuki_conductor.config import CLAUDE_TIMEOUT, CLAUDE_WORKING_DIR, project_dir
from yuki_conductor.harness.base import (
    Harness,
    RunRequest,
    RunResult,
    StreamEvent,
    StreamParser,
)
from yuki_conductor.model_config import ModelConfigError

logger = logging.getLogger(__name__)

# How often the idle watchdog checks the last-output timestamp.
_WATCHDOG_POLL_SECONDS = 5.0

# Registry of running agent subprocesses, keyed by conversation_key.
_active_processes: dict[str, subprocess.Popen] = {}
_cancelled: set[str] = set()
_active_lock = threading.Lock()


# Agent runs in flight, by kind ("chat", "task", "automation"). Unlike the
# cancel registry this counts every run, keyed or not, from launch to result.
_running: Counter[str] = Counter()


@contextmanager
def _track_run(kind: str) -> Iterator[None]:
    with _active_lock:
        _running[kind] += 1
    try:
        yield
    finally:
        with _active_lock:
            _running[kind] -= 1
            if not _running[kind]:
                del _running[kind]


def running_runs() -> dict[str, int]:
    """How many agent runs are in flight, by kind. Kinds with none are omitted."""
    with _active_lock:
        return dict(_running)


def register_process(key: str, proc: subprocess.Popen) -> None:
    with _active_lock:
        _active_processes[key] = proc
        _cancelled.discard(key)


def unregister_process(key: str) -> None:
    with _active_lock:
        _active_processes.pop(key, None)


def was_cancelled(key: str) -> bool:
    with _active_lock:
        return key in _cancelled


def clear_cancelled(key: str) -> None:
    with _active_lock:
        _cancelled.discard(key)


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill a process and all its descendants (needed on Windows)."""
    import sys

    pid = proc.pid
    if sys.platform == "win32":
        # taskkill /T kills the whole process tree
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
            )
        except OSError:
            pass
    else:
        # On Unix, kill the process group if we have one, else just the process
        import signal

        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except (OSError, ProcessLookupError):
            try:
                proc.kill()
            except OSError:
                pass


def cancel_process(key: str) -> bool:
    """Kill the running agent process for *key*. Returns True if a process was found."""
    with _active_lock:
        proc = _active_processes.pop(key, None)
        if proc is not None:
            _cancelled.add(key)
    if proc is None:
        return False
    _kill_tree(proc)
    return True


def _cleanup_temp_files(paths: list[str]) -> None:
    for path in paths:
        try:
            os.unlink(path)
        except OSError:
            logger.debug("Could not remove temp file %s", path, exc_info=True)


def run_agent(
    harness: Harness,
    prompt: str,
    session_id: str | None = None,
    timeout: int | None = None,
    model: str | None = None,
    conversation_key: str | None = None,
    cwd: str | None = None,
    push_conversation_id: str | None = None,
    on_event: Callable[[StreamEvent], None] | None = None,
    task_id: int | None = None,
    kind: str = "chat",
    wait_for_mcp: bool = False,
    skip_permissions: bool = False,
) -> RunResult:
    """Run one turn of `harness` and return its result.

    The harness's CLI streams one record per intermediate step on stdout. Each
    is normalized into a `StreamEvent` and handed to `on_event` as it arrives;
    only the final result is returned.

    Args:
        prompt: The prompt text to send.
        session_id: Optional session ID to resume.
        timeout: Idle timeout in seconds — the run is killed only after this
            long with no output on stdout or stderr, so a long but active run
            is never cut off. Defaults to CLAUDE_TIMEOUT.
        model: Harness-native model id, or None for the harness's default.
        conversation_key: Registers the process so `cancel_process` can stop it.
        cwd: Working directory for the run. Defaults to CLAUDE_WORKING_DIR.
        push_conversation_id: Conversation this run belongs to, if `/api/push`
            can route to it. Named in the system prompt so the run can push
            messages back into it via `yuki-conductor send`, and set as
            `YUKI_CONVERSATION_ID`, which `yuki-conductor heartbeat` defaults to.
        on_event: Called from the reader thread for every intermediate step.
            Exceptions raised by the callback are logged and swallowed so a
            broken UI subscriber can't kill the run.
        task_id: Taskboard task this turn works on. Adds the taskboard section
            to the system prompt and `YUKI_TASK_ID` to the env, which the
            `yuki-conductor task` commands default to.
        wait_for_mcp: Wait up to 30 seconds for MCP tools at startup.
        skip_permissions: Bypass approval checks instead of automatic review.
        kind: What the run is for — "chat", "task", "automation" or
            "heartbeat" — as reported by `running_runs()`.
    """
    with _track_run(kind):
        try:
            return _run_agent(
                harness, prompt, session_id, timeout, model, conversation_key, cwd,
                push_conversation_id, on_event, task_id, wait_for_mcp, skip_permissions,
            )
        except ModelConfigError as exc:
            return RunResult(text=str(exc), session_id=session_id, is_error=True)


def _run_agent(
    harness: Harness,
    prompt: str,
    session_id: str | None,
    timeout: int | None,
    model: str | None,
    conversation_key: str | None,
    cwd: str | None,
    push_conversation_id: str | None,
    on_event: Callable[[StreamEvent], None] | None,
    task_id: int | None,
    wait_for_mcp: bool,
    skip_permissions: bool,
) -> RunResult:
    effective_cwd = cwd or CLAUDE_WORKING_DIR
    launch = harness.launch(RunRequest(
        prompt=prompt,
        session_id=session_id,
        model=model,
        cwd=effective_cwd,
        conversation_key=push_conversation_id,
        task_id=task_id,
        wait_for_mcp=wait_for_mcp,
        skip_permissions=skip_permissions,
    ))

    def redact(value):
        if isinstance(value, str):
            for secret in launch.secret_values:
                value = value.replace(secret, "[redacted]")
            return value
        if isinstance(value, dict):
            return {redact(k): redact(v) for k, v in value.items()}
        if isinstance(value, list):
            return [redact(v) for v in value]
        return value

    def safe_event(event):
        if on_event:
            on_event(StreamEvent(event.kind, redact(event.label), redact(event.detail)))

    # Let injected skills locate the yuki-conductor project (e.g. to run its CLI).
    env = {**launch.env, "YUKI_CONDUCTOR_PROJECT": str(project_dir())}
    # Task creation inherits this run's selection, including a configured default.
    env["YUKI_CONDUCTOR_HARNESS"] = harness.name
    env["YUKI_CONDUCTOR_MODEL"] = launch.model_alias or model or harness.default_model() or ""
    # Only a task turn has a task: an inherited id would make `send` and
    # `task comment` write to a task this run isn't working on.
    env.pop("YUKI_TASK_ID", None)
    if task_id is not None:
        env["YUKI_TASK_ID"] = str(task_id)
    # Likewise the conversation, which `heartbeat` defaults to.
    env.pop("YUKI_CONVERSATION_ID", None)
    if push_conversation_id is not None:
        env["YUKI_CONVERSATION_ID"] = push_conversation_id
    effective_timeout = timeout if timeout is not None else CLAUDE_TIMEOUT

    try:
        with (
            open(launch.stdin_file, encoding="utf-8")
            if launch.stdin_file else nullcontext(subprocess.DEVNULL)
        ) as stdin:
            proc = subprocess.Popen(
                launch.argv,
                # Input is always finite: a prompt file or DEVNULL, never the
                # daemon's inherited stdin.
                stdin=stdin,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                cwd=effective_cwd,
                # Own process group, so `_kill_tree`'s killpg hits the agent and its
                # children only. Inherited, the group is the daemon's: a cancel or
                # idle timeout would SIGTERM the daemon itself. POSIX only; ignored
                # on Windows, which kills the tree with taskkill.
                start_new_session=True,
            )
    except OSError as exc:
        _cleanup_temp_files(launch.temp_files)
        # Windows reports an over-long command line as WinError 206, which arrives
        # as FileNotFoundError and would otherwise read as a missing CLI.
        if getattr(exc, "winerror", None) == 206:
            text = (
                f"{harness.label} could not be started: the command line exceeded the "
                "Windows 32767-character limit. The synthesized skills listing for "
                "this project is likely very large."
            )
        elif isinstance(exc, FileNotFoundError):
            text = (
                f"{harness.bin} CLI not found. Ensure it is installed and on PATH "
                "(or set its *_BIN variable)."
            )
        else:
            text = f"Failed to start {harness.bin}: {exc}"
        return RunResult(text=redact(text), session_id=None, is_error=True)

    if conversation_key:
        register_process(conversation_key, proc)

    parser = harness.new_parser()
    try:
        raw_stdout, stderr, timed_out = _consume_stream(
            proc, effective_timeout, parser, safe_event if on_event else None
        )
    finally:
        _cleanup_temp_files(launch.temp_files)
        if conversation_key:
            unregister_process(conversation_key)

    # The session the run actually opened. A first turn stopped, timed out or
    # failed midway never writes its final record, but its session holds the
    # work so far; dropping it would make the next turn start from nothing.
    session_id = parser.session_id or session_id

    if timed_out:
        return RunResult(
            text=(
                f"{harness.label} produced no output for {effective_timeout}s and was "
                "stopped. Increase CLAUDE_TIMEOUT to wait longer."
            ),
            session_id=session_id,
            is_error=True,
        )

    if proc.returncode != 0:
        if conversation_key and was_cancelled(conversation_key):
            clear_cancelled(conversation_key)
            return RunResult(
                text="(stopped by user)",
                session_id=session_id,
                is_error=False,
                cancelled=True,
            )
        error_text = (
            parser.failure() or stderr.strip() or raw_stdout.strip()
            or f"{harness.bin} exited with code {proc.returncode}"
        )
        return RunResult(
            text=redact(error_text),
            session_id=session_id,
            is_error=True,
            session_missing=_reports_missing_session(harness, session_id, error_text),
        )

    result = parser.finish(raw_stdout, session_id)
    result.text = redact(result.text)
    if result.is_error and _reports_missing_session(harness, session_id, result.text):
        result.session_missing = True
    return result


def _reports_missing_session(harness: Harness, session_id: str | None, text: str) -> bool:
    marker = harness.missing_session_marker
    return bool(session_id and marker and marker in text)


def _consume_stream(
    proc: subprocess.Popen,
    timeout: int,
    parser: StreamParser,
    on_event: Callable[[StreamEvent], None] | None,
) -> tuple[str, str, bool]:
    """Read stdout line by line into `parser` until `proc` exits.

    stderr is drained on a helper thread so a chatty CLI can't deadlock on a
    full pipe while we're blocked reading stdout. Because that read blocks
    indefinitely on a hung CLI, a watchdog thread kills the process tree once
    `timeout` seconds pass *with no output at all*, which closes the pipe and
    unblocks us. The deadline is idle-based rather than wall-clock: a long run
    that keeps streaming steps is never cut off, so the timeout only fires on a
    genuinely silent process.

    Returns `(raw_stdout, stderr, timed_out)`.
    """
    stderr_chunks: list[str] = []
    last_activity = time.monotonic()
    activity_lock = threading.Lock()

    def touch() -> None:
        nonlocal last_activity
        with activity_lock:
            last_activity = time.monotonic()

    def drain_stderr() -> None:
        if proc.stderr is None:
            return
        for line in proc.stderr:
            stderr_chunks.append(line)
            touch()

    stderr_thread = threading.Thread(target=drain_stderr, name="agent-stderr", daemon=True)
    stderr_thread.start()

    timed_out = threading.Event()
    finished = threading.Event()

    def watch() -> None:
        # Poll rather than arm a one-shot timer: every line of output pushes the
        # deadline out, so the fire time isn't known in advance.
        poll = min(timeout, _WATCHDOG_POLL_SECONDS)
        while not finished.wait(poll):
            with activity_lock:
                idle = time.monotonic() - last_activity
            if idle >= timeout:
                timed_out.set()
                _kill_tree(proc)
                return

    watchdog = threading.Thread(target=watch, name="agent-watchdog", daemon=True)
    watchdog.start()

    raw_lines: list[str] = []
    try:
        if proc.stdout is not None:
            for line in proc.stdout:
                raw_lines.append(line)
                touch()
                events = parser.feed(line)
                if on_event is not None:
                    for event in events:
                        try:
                            on_event(event)
                        except Exception:
                            logger.debug("Stream event callback failed", exc_info=True)
        proc.wait()
    finally:
        finished.set()
        watchdog.join(timeout=5)

    stderr_thread.join(timeout=5)
    return "".join(raw_lines), "".join(stderr_chunks), timed_out.is_set()
