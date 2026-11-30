"""Prompts for a task turn.

Three shapes: the first turn (the whole task), a follow-up (only what the
agent hasn't seen), and a fresh session standing in for one that's gone (the
whole task plus its timeline, since none of it is in the new session). A
heartbeat tick replaces the follow-up with the heartbeat's prompt.
"""

import re
from datetime import datetime

from yuki_conductor.messaging.web_platform import resolve_file
from yuki_conductor.task_store import Task, TaskComment
from yuki_conductor.taskboard.sparse import ALWAYS_SPARSE

# A file pasted in the web UI is referenced inline as `![name](/api/files/<id>)`
# so the preview can show it; the agent needs the path on disk instead.
_UPLOAD_URL = re.compile(r"/api/files/([0-9a-f]+)")


def _attachment_tags(paths: list[str]) -> str:
    return "".join(f"<attachment>{p}</attachment>\n" for p in paths)


def _local_paths(text: str) -> str:
    def sub(m: re.Match) -> str:
        path = resolve_file(m.group(1))
        return str(path) if path else m.group(0)

    return _UPLOAD_URL.sub(sub, text)


def render_comment(comment: TaskComment) -> str:
    when = datetime.fromtimestamp(comment.created_at).strftime("%Y-%m-%d %H:%M")
    who = comment.author
    if comment.author == "github":
        who = f"github · {comment.external_author or 'unknown'}"
    header = f"--- comment #{comment.id} · {who} · {when} ---"
    lines = [header]
    if comment.external_url:
        lines.append(f"({comment.external_url})")
    if comment.quote_comment_id is not None:
        lines.append(f"(replying to comment #{comment.quote_comment_id})")
    lines.append(_attachment_tags(comment.attachments) + _local_paths(comment.body))
    return "\n".join(lines)


def sparse_note(paths: list[str]) -> str:
    """Without this an agent that can't find a file would conclude it doesn't exist."""
    listed = ", ".join(f"`{p}`" for p in paths)
    always = ", ".join(f"`{p}/`" for p in ALWAYS_SPARSE)
    return (
        f"This worktree is a **sparse checkout** (cone mode) containing only: {listed} "
        f"(plus files at the repo root and {always}). Other directories exist in the repo "
        "but aren't on disk. If you need one, run `git sparse-checkout add <dir>` and "
        "say so in your reply."
    )


def _task_header(task: Task, cwd: str) -> str:
    where = f"Project: {task.project}, working directory: {cwd}"
    if task.branch:
        where += f" (a git worktree on branch `{task.branch}`)"
    if task.sparse_paths:
        where += "\n\n" + sparse_note(task.sparse_paths)
    if task.depends_on:
        ids = ", ".join(f"#{i}" for i in task.depends_on)
        where += (
            f"\n\nThis task depends on {ids}, which had to be done before it could start; "
            "`yuki-conductor task show <id>` reads one."
        )
    return (
        f"# Task #{task.id}: {task.title}\n\n"
        f"{where}\n\n"
        f"{_attachment_tags(task.attachments)}{_local_paths(task.body)}".rstrip()
    )


def first_turn(task: Task, comments: list[TaskComment], cwd: str) -> str:
    """The whole task, plus anything the user added before pickup."""
    parts = [_task_header(task, cwd)]
    extra = [c for c in comments if c.author != "system"]
    if extra:
        parts.append("## Comments so far\n\n" + "\n\n".join(render_comment(c) for c in extra))
    return "\n\n".join(parts)


# The system comment `transitions` leaves when a Done task is reopened.
REOPENED = "Done → To Do: reopened"


def was_reopened(comments: list[TaskComment]) -> bool:
    """Whether the task was reopened since the agent last spoke."""
    for c in reversed(comments):
        if c.author == "agent":
            return False
        if c.author == "system" and c.body.startswith(REOPENED):
            return True
    return False


def follow_up(comments: list[TaskComment], *, reopened: bool = False, cwd: str = "") -> str:
    """Only the comments that arrived since the agent's last turn.

    With none (a turn interrupted by a daemon restart, or a task re-queued
    without a comment), the agent is told to carry on instead. A reopened
    task says so first: its old worktree is gone and it runs in a new one.
    """
    shown = [c for c in comments if c.author != "system"]
    if reopened:
        preface = (
            "The user reopened this task after it was marked Done. Your previous "
            f"worktree and branch were removed; you're now working in {cwd}, a fresh "
            "checkout of the default branch, so anything merged is already there. "
            "Run `yuki-conductor task show` if you need to re-read the timeline."
        )
        if not shown:
            return preface
        body = "\n\n".join(render_comment(c) for c in shown)
        return f"{preface}\n\nNew comments since your last turn:\n\n{body}"
    if not shown:
        return (
            "Continue working on your task. There are no new comments: your "
            "previous turn was interrupted, or the task was put back in the queue. "
            "Run `yuki-conductor task show` if you need to re-read it."
        )
    body = "\n\n".join(render_comment(c) for c in shown)
    return f"New comments on your task since your last turn:\n\n{body}"


def heartbeat(tick_prompt: str, comments: list[TaskComment]) -> str:
    """A heartbeat tick on a resumed session: the tick's prompt, plus any
    comments the agent hasn't seen."""
    shown = [c for c in comments if c.author != "system"]
    if not shown:
        return tick_prompt
    body = "\n\n".join(render_comment(c) for c in shown)
    return f"{tick_prompt}\n\nNew comments on your task since your last turn:\n\n{body}"


def full_context(task: Task, comments: list[TaskComment], cwd: str) -> str:
    """For a fresh session replacing one that's gone: everything, system
    comments included, since they record what happened when."""
    timeline = "\n\n".join(render_comment(c) for c in comments)
    preface = (
        "You worked on this task before, but that session is gone. Here is the "
        "task and its full timeline; continue from where it stands, starting "
        "with the most recent comments."
    )
    return f"{preface}\n\n{_task_header(task, cwd)}\n\n## Timeline\n\n{timeline}"
