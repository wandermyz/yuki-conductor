"""Prompts for a task turn.

Three shapes: the first turn (the whole task), a follow-up (only what the
agent hasn't seen), and a fresh session standing in for one that's gone (the
whole task plus its timeline, since none of it is in the new session). A
heartbeat tick replaces the follow-up with the heartbeat's prompt.
"""

import re
from datetime import datetime

from yuki_conductor import taskboard
from yuki_conductor.messaging.web_platform import resolve_file
from yuki_conductor.task_store import DONE, STATUS_LABELS, Task, TaskComment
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


def _dependency_line(dep: Task | None, dep_id: int) -> str:
    if dep is None or dep.archived_at is not None:
        return f"- #{dep_id}: archived, no longer counts"
    line = f"- #{dep.id} {dep.title}: {STATUS_LABELS[dep.status]}"
    if dep.pr_url:
        line += f", PR {dep.pr_url}" + (" (merged)" if dep.pr_state == "MERGED" else "")
    if dep.branch:
        line += f", branch `{dep.branch}`"
    return line


def dependencies_note(ids: list[int]) -> str:
    """The tasks this one depends on: each one's state, PR and branch. One
    that's still in review isn't merged, so its changes aren't in this
    checkout, and the agent has to know that to build on it."""
    deps = {i: taskboard.store.get(i) for i in ids}
    lines = "\n".join(_dependency_line(deps[i], i) for i in ids)
    note = (
        "This task depends on the tasks below, and was held back until each was Ready "
        "for Review or Done: it builds on their work. `yuki-conductor task show <id>` "
        f"reads one, with its description and timeline.\n\n{lines}"
    )
    unmerged = [
        d for d in deps.values()
        if d and d.archived_at is None and d.status != DONE and d.pr_state != "MERGED"
    ]
    if unmerged:
        note += (
            "\n\nNot everything above is merged yet, so those changes are **not** in your "
            "checkout and may still change in review. If your work needs them, bring them "
            "in from the dependency's branch (`git fetch origin <branch>`, then merge or "
            "rebase onto `origin/<branch>`), and say in your reply and in any PR you open "
            "that it builds on that PR and must be merged after it. If you don't need "
            "them, keep your change independent of theirs."
        )
    return note


def _task_header(task: Task, cwd: str) -> str:
    where = f"Project: {task.project}, working directory: {cwd}"
    if task.branch:
        where += f" (a git worktree on branch `{task.branch}`)"
    if task.sparse_paths:
        where += "\n\n" + sparse_note(task.sparse_paths)
    if task.depends_on:
        where += "\n\n" + dependencies_note(task.depends_on)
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
