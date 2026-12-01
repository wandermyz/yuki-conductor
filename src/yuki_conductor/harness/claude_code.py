"""Claude Code harness: `claude -p --output-format stream-json`.

The CLI emits one JSON object per line. Only a subset is useful for showing
progress, and the raw shape is far too verbose to push at a browser or a Slack
status line. `parse_stream_line` turns a raw line into zero or more
`StreamEvent`s; the terminal `result` record becomes the `RunResult`.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from yuki_conductor.config import CLAUDE_BIN
from yuki_conductor.harness.base import (
    SUMMARY_LIMIT,
    Launch,
    RunRequest,
    RunResult,
    StreamEvent,
    prompt_tokens,
    tool_label,
    tool_summary,
    truncate,
)
from yuki_conductor.harness.models import ConfiguredModels
from yuki_conductor.skills import skill_plugin_dirs, system_prompt

# ---------------------------------------------------------------------------
# stream-json parsing
# ---------------------------------------------------------------------------

# The prompt-side counts Claude Code reports for one model call.
_CLAUDE_PROMPT_KEYS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


def _result_summary(content) -> str:
    """Flatten a tool_result content field (str, or list of blocks) to text."""
    if isinstance(content, str):
        return truncate(content, SUMMARY_LIMIT)
    if isinstance(content, list):
        parts = [
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        ]
        return truncate(" ".join(parts), SUMMARY_LIMIT)
    return ""


def _assistant_events(message: dict) -> list[StreamEvent]:
    events: list[StreamEvent] = []
    for block in message.get("content") or []:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            text = (block.get("text") or "").strip()
            if text:
                events.append(
                    StreamEvent(
                        kind="text",
                        label=truncate(text, SUMMARY_LIMIT),
                        detail={"text": text},
                    )
                )
        elif btype == "thinking":
            text = (block.get("thinking") or "").strip()
            if text:
                events.append(
                    StreamEvent(
                        kind="thinking",
                        label=truncate(text, SUMMARY_LIMIT),
                        detail={"text": text},
                    )
                )
        elif btype == "tool_use":
            name = block.get("name") or "tool"
            summary = tool_summary(block.get("input") or {})
            events.append(
                StreamEvent(
                    kind="tool_use",
                    label=tool_label(name, summary),
                    detail={
                        "tool_use_id": block.get("id") or "",
                        "name": name,
                        "summary": summary,
                    },
                )
            )
    return events


def _user_events(message: dict) -> list[StreamEvent]:
    """Tool results come back as `user` messages containing tool_result blocks."""
    events: list[StreamEvent] = []
    for block in message.get("content") or []:
        if not isinstance(block, dict) or block.get("type") != "tool_result":
            continue
        is_error = bool(block.get("is_error"))
        summary = _result_summary(block.get("content"))
        events.append(
            StreamEvent(
                kind="tool_result",
                label=("error: " + summary) if is_error else summary,
                detail={
                    "tool_use_id": block.get("tool_use_id") or "",
                    "is_error": is_error,
                    "summary": summary,
                },
            )
        )
    return events


def parse_stream_line(line: str) -> tuple[list[StreamEvent], dict | None, dict | None]:
    """Parse one NDJSON line.

    Returns `(events, final, assistant)`:
      * `final` is the raw `result` payload when this line is the terminal
        result record, else None;
      * `assistant` is a top-level assistant message — its `usage` says how
        much context that call carried, its `model` which model carried it.

    Unparseable or uninteresting lines yield `([], None, None)` rather than
    raising — a stray non-JSON line on stdout must not abort a run.
    """
    line = line.strip()
    if not line:
        return [], None, None
    try:
        data = json.loads(line)
    except json.JSONDecodeError:
        return [], None, None
    if not isinstance(data, dict):
        return [], None, None

    msg_type = data.get("type")
    if msg_type == "result":
        return [], data, None
    if msg_type == "system" and data.get("subtype") == "init":
        model = data.get("model") or ""
        return [
            StreamEvent(
                kind="init",
                label=f"Starting{f' ({model})' if model else ''}…",
                detail={"model": model, "session_id": data.get("session_id") or ""},
            )
        ], None, None
    if msg_type == "assistant":
        message = data.get("message") or {}
        # A subagent's calls have their own, much smaller context; only the
        # main conversation's last call says how full this conversation is.
        return _assistant_events(message), None, None if data.get("parent_tool_use_id") else message
    if msg_type == "user":
        return _user_events(data.get("message") or {}), None, None
    return [], None, None


def _model_context_window(model_usage, model: str | None) -> int | None:
    """Read the window from the result record's per-model usage.

    `modelUsage` is keyed by the model that answered; match the last
    assistant message's model, and fall back to the widest window reported.
    """
    if not isinstance(model_usage, dict):
        return None
    windows = {
        name: entry["contextWindow"]
        for name, entry in model_usage.items()
        if isinstance(entry, dict) and isinstance(entry.get("contextWindow"), int)
    }
    if not windows:
        return None
    if model and model in windows:
        return windows[model]
    return max(windows.values())


def _resolved_model(model_usage, model: str | None) -> str | None:
    """The canonical model id behind the alias that answered.

    `modelUsage` is keyed by the requested model (`claude-opus-5-5[1m]`) and
    carries `canonicalModel` (`claude-opus-5-5`); fall back to the key itself,
    minus a `[...]` suffix, when an older CLI doesn't report it.
    """
    if not isinstance(model_usage, dict) or not model_usage:
        return None
    key = model if model in model_usage else next(iter(model_usage))
    entry = model_usage.get(key)
    canonical = entry.get("canonicalModel") if isinstance(entry, dict) else None
    return canonical if isinstance(canonical, str) and canonical else key.split("[", 1)[0]


def build_result(
    final: dict | None,
    raw_stdout: str,
    fallback_session_id: str | None,
    last_assistant: dict | None = None,
) -> RunResult:
    """Turn the terminal `result` record into a RunResult."""
    if final is None:
        # No result record — the CLI printed something we don't understand.
        text = raw_stdout.strip()
        return RunResult(text=text or "(empty response)", session_id=fallback_session_id)

    result_text = final.get("result") or ""
    new_session_id = final.get("session_id") or fallback_session_id

    usage = final.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    input_tokens = final.get("input_tokens") or usage.get("input_tokens")
    output_tokens = final.get("output_tokens") or usage.get("output_tokens")
    cost_usd = final.get("total_cost_usd") or final.get("cost_usd") or usage.get("cost_usd")

    # The result record adds up every model call of the turn, so for the size
    # of the conversation itself use the last call's usage. Only a single-turn
    # run can fall back to the aggregate.
    last_usage = (last_assistant or {}).get("usage")
    context_tokens = prompt_tokens(
        last_usage if isinstance(last_usage, dict) else {}, _CLAUDE_PROMPT_KEYS
    )
    if context_tokens is None and final.get("num_turns") == 1:
        context_tokens = prompt_tokens(usage, _CLAUDE_PROMPT_KEYS)

    return RunResult(
        text=result_text or "(empty response)",
        session_id=new_session_id,
        is_error=bool(final.get("is_error")),
        input_tokens=int(input_tokens) if input_tokens is not None else None,
        output_tokens=int(output_tokens) if output_tokens is not None else None,
        cost_usd=float(cost_usd) if cost_usd is not None else None,
        context_tokens=context_tokens,
        context_window=_model_context_window(
            final.get("modelUsage"), (last_assistant or {}).get("model")
        ),
        model=_resolved_model(final.get("modelUsage"), (last_assistant or {}).get("model")),
    )


class ClaudeStreamParser:
    def __init__(self) -> None:
        self._final: dict | None = None
        self._last_assistant: dict | None = None
        self.session_id: str | None = None

    def feed(self, line: str) -> list[StreamEvent]:
        events, final, assistant = parse_stream_line(line)
        for event in events:
            if event.kind == "init" and event.detail.get("session_id"):
                self.session_id = event.detail["session_id"]
        if final is not None:
            self._final = final
        if assistant is not None:
            self._last_assistant = assistant
        return events

    def finish(self, raw_stdout: str, fallback_session_id: str | None) -> RunResult:
        return build_result(
            self._final, raw_stdout, self.session_id or fallback_session_id,
            self._last_assistant,
        )

    def failure(self) -> str | None:
        return None


# ---------------------------------------------------------------------------
# launch
# ---------------------------------------------------------------------------


def _ps_quote(arg: str) -> str:
    """Wrap an argument for PowerShell single-quoted context."""
    return "'" + arg.replace("'", "''") + "'"


def _git_bash() -> str:
    """Locate Git Bash.

    `shutil.which("bash")` is not enough: on Windows it often resolves to
    C:\\Windows\\System32\\bash.exe, the WSL launcher, which cannot execute a
    Windows-path script and fails with "No such file or directory".
    """
    candidates = [
        os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Git", "bin", "bash.exe"),
        os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Git", "usr", "bin", "bash.exe"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Git", "bin", "bash.exe"),
    ]
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    found = shutil.which("bash")
    if found and "system32" not in found.lower():
        return found
    return "bash"


def write_temp_prompt(text: str) -> str:
    """Write `text` to a temp file for a `--append-system-prompt`-style flag."""
    fd, path = tempfile.mkstemp(prefix="yuki-sysprompt-", suffix=".md", text=True)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    return path


class ClaudeCodeHarness(ConfiguredModels):
    name = "claude-code"
    label = "Claude Code"
    bin = CLAUDE_BIN
    missing_session_marker = "No conversation found with session ID"

    def launch(self, req: RunRequest) -> Launch:
        selection = self.resolve_model(req.model)
        key = selection.connection.api_key()
        token = selection.connection.oauth_token()
        env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
        # Explicit settings outrank user/project env and apiKeyHelper settings.
        # The helper reads the key from the child env; no secret goes in argv
        # or the temporary settings file.
        route_env = {name: "" for name in (
            "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL",
            "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR",
            "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR", "CLAUDE_CODE_USE_BEDROCK",
            "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
        )}
        if req.wait_for_mcp:
            # Bound the startup join, not individual tool calls. Connections
            # that miss the deadline can continue in the background.
            route_env.update({
                "MCP_CONNECTION_NONBLOCKING": "0",
                "MCP_CONNECT_TIMEOUT_MS": "30000",
                "MCP_TIMEOUT": "30000",
            })
        settings = {"env": route_env, "apiKeyHelper": ""}
        for name in route_env:
            env.pop(name, None)
        env.pop("YUKI_MODEL_API_KEY", None)
        if key is not None:
            env["YUKI_MODEL_API_KEY"] = key
            route_env["ANTHROPIC_BASE_URL"] = selection.connection.base_url
            # Through a gateway, auto mode's server-side review is refused (the
            # proxy rejects its beta) and Claude Code then denies every action
            # needing a verdict instead of falling back. Ask for the local
            # classifier up front; its requests go through the same endpoint.
            route_env["CLAUDE_CODE_AUTO_MODE_SERVER"] = "0"
            helper = [sys.executable, "-c", "import os; print(os.environ['YUKI_MODEL_API_KEY'])"]
            settings["apiKeyHelper"] = (
                subprocess.list2cmdline(helper) if os.name == "nt" else shlex.join(helper)
            )
        else:
            settings["forceLoginMethod"] = "claudeai"
            if token is not None:
                # Keep the token out of argv and settings files. An empty
                # settings override would hide the token in the child env.
                route_env.pop("CLAUDE_CODE_OAUTH_TOKEN")
                env["CLAUDE_CODE_OAUTH_TOKEN"] = token
        plugin_dirs = skill_plugin_dirs()
        # The synthesized skills listing runs to tens of KB in skill-heavy
        # projects. Passing it inline blows Windows' 32767-char command-line
        # limit, so it goes through a temp file instead.
        prompt_file = write_temp_prompt(
            system_prompt(
                plugin_dirs,
                cwd=req.cwd,
                conversation_key=req.conversation_key,
                task_id=req.task_id,
            )
        )
        try:
            settings_file = write_temp_prompt(json.dumps(settings))
        except OSError:
            Path(prompt_file).unlink(missing_ok=True)
            raise
        args = [
            "--settings", settings_file,
            "-p",
            "--permission-mode", "bypassPermissions" if req.skip_permissions else "auto",
            # No SDK host is attached to answer the remaining human-only prompts.
            "--permission-prompts", "none",
            "--output-format", "stream-json",
            "--verbose",
            # Without this, a headless run loads no settings at all, so neither
            # user-scope skills (~/.claude/skills) nor project-scope ones
            # (<cwd>/.claude/skills) are reachable.
            "--setting-sources", "user,project,local",
            "--append-system-prompt-file", prompt_file,
        ]
        for plugin_dir in plugin_dirs:
            args.extend(["--plugin-dir", plugin_dir])
        args.extend(["--model", selection.model])
        if req.session_id:
            args.extend(["-r", req.session_id])
        args.append(req.prompt)

        if self.bin.endswith(".ps1"):
            argv = ["powershell", "-Command", f"& '{self.bin}' {' '.join(_ps_quote(a) for a in args)}"]
        elif self.bin.endswith(".sh"):
            argv = [_git_bash(), self.bin, *args]
        else:
            argv = [self.bin, *args]

        return Launch(argv=argv, env=env, temp_files=[prompt_file, settings_file],
                      secret_values=[secret for secret in (key, token) if secret],
                      model_alias=selection.id)

    def new_parser(self) -> ClaudeStreamParser:
        return ClaudeStreamParser()

    def session_exists(self, session_id: str, cwd: str) -> bool:
        """Claude Code keeps each session as `<config>/projects/<cwd>/<id>.jsonl`,
        the cwd with every non-alphanumeric character turned into `-`."""
        config = Path(os.environ.get("CLAUDE_CONFIG_DIR", "~/.claude")).expanduser()
        project = re.sub(r"[^A-Za-z0-9]", "-", str(Path(cwd).resolve()))
        return (config / "projects" / project / f"{session_id}.jsonl").is_file()
