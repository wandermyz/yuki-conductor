"""What a user or agent can do to the board.

The HTTP routes (`taskboard.routes`) and through them the `yuki-conductor
task` CLI are thin wrappers over these functions. Errors are raised as
`BoardError` with the HTTP status they map to.
"""

import re

from yuki_conductor import heartbeat, taskboard
from yuki_conductor.harness import HARNESSES, default_harness
from yuki_conductor.heartbeat_store import TASK
from yuki_conductor.model_config import ModelConfigError, load_harness_models
from yuki_conductor.store import ProjectStore
from yuki_conductor.task_store import (
    DONE,
    DRAFT,
    IN_PROGRESS,
    NEEDS_INPUT,
    READY_FOR_REVIEW,
    TODO,
    WAITING,
    Task,
    TaskComment,
)
from yuki_conductor.taskboard import live, notify, runner, sparse
from yuki_conductor.taskboard.transitions import (
    InvalidTransition,
    settle_dependencies,
    transition,
)

PR_URL_RE = re.compile(r"^https://github\.com/[\w.-]+/[\w.-]+/pull/\d+/?$")

# Who may post through the API. GitHub and system comments are written by
# the board itself.
API_AUTHORS = ("user", "agent")

# Fields `edit` accepts in any status: read at the start of every turn.
RUN_OPTIONS = frozenset({"wait_for_mcp", "skip_permissions"})


class BoardError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def get(task_id: int) -> Task:
    """The task, unless it's unknown or archived (both 404)."""
    task = taskboard.store.get(task_id)
    if task is None or task.archived_at is not None:
        raise BoardError(404, f"Task #{task_id} not found")
    return task


def _check_project(name: str) -> None:
    if ProjectStore().get_path(name) is None:
        raise BoardError(400, f"Project {name!r} isn't registered (see the Projects tab)")


def _check_harness(name: str) -> None:
    if name not in HARNESSES:
        raise BoardError(400, f"Harness {name!r} isn't enabled on this machine")


TITLE_FROM_BODY_MAX = 80


def _check_title(title: str, body: str) -> str:
    """The title, or — when it's blank — the body on one line, cut to length."""
    if title := title.strip():
        return title
    title = " ".join(body.split())
    if not title:
        raise BoardError(400, "A task needs a title or a description")
    if len(title) > TITLE_FROM_BODY_MAX:
        title = title[: TITLE_FROM_BODY_MAX - 1].rstrip() + "…"
    return title


def _check_model(harness: str, model: str | None) -> None:
    if model is not None:
        try:
            load_harness_models(harness).resolve(model)
        except ModelConfigError as exc:
            raise BoardError(400, str(exc)) from None


def _check_dependencies(task_id: int | None, ids: list[int]) -> list[int]:
    """The dependency ids, deduplicated and in order, once each is known to
    exist and none leads back to `task_id`, which would wait forever."""
    ids = list(dict.fromkeys(ids))
    for dep_id in ids:
        if dep_id == task_id:
            raise BoardError(400, "A task can't depend on itself")
        try:
            get(dep_id)
        except BoardError:
            raise BoardError(400, f"Dependency #{dep_id} not found") from None
    if task_id is not None:
        # A new task has no id yet, so nothing can depend on it.
        seen: set[int] = set()
        stack = list(ids)
        while stack:
            current = stack.pop()
            if current == task_id:
                raise BoardError(400, f"That would make #{task_id} wait on itself (a cycle)")
            if current in seen:
                continue
            seen.add(current)
            dep = taskboard.store.get(current)
            if dep is not None:
                stack.extend(dep.depends_on)
    return ids


# `create`'s `sparse_preset` when the caller didn't pick one: a follow-up
# takes its parent's checkout, anything else the project's default preset.
PROJECT_DEFAULT = object()


def _sparse(project: str, name: str | None | object, use_worktree: bool) -> dict:
    """The `sparse_preset` / `sparse_paths` snapshot for a preset name, or
    PROJECT_DEFAULT. Only a worktree task can be sparse; None is a full checkout."""
    presets = ProjectStore().presets(project)
    if name is PROJECT_DEFAULT:
        preset = sparse.default(presets)
    elif name is None:
        preset = None
    else:
        preset = sparse.find(presets, name)
        if preset is None:
            raise BoardError(400, f"Project {project!r} has no sparse preset {name!r}")
    if not use_worktree or preset is None:
        return {"sparse_preset": None, "sparse_paths": []}
    return {"sparse_preset": preset["name"], "sparse_paths": preset["paths"]}


def create(
    *,
    title: str,
    project: str,
    harness: str | None = None,
    model: str | None = None,
    use_worktree: bool = True,
    wait_for_mcp: bool = False,
    skip_permissions: bool = False,
    body: str = "",
    attachments: list[str] | None = None,
    parent_task_id: int | None = None,
    draft: bool = False,
    depends_on: list[int] | None = None,
    sparse_preset: str | None | object = PROJECT_DEFAULT,
) -> Task:
    """`draft`: save it without queueing it; `queue` sends it to To Do later.
    `depends_on`: tasks that must be Ready for Review or Done before this one is
    picked up; while
    any isn't, it waits in Waiting.
    `sparse_preset`: a preset name of the project, None for a full checkout."""
    harness = harness or default_harness()
    title = _check_title(title, body)
    _check_project(project)
    _check_harness(harness)
    _check_model(harness, model)
    parent = get(parent_task_id) if parent_task_id is not None else None
    depends_on = _check_dependencies(None, depends_on or [])
    if (
        sparse_preset is PROJECT_DEFAULT
        and parent is not None
        and parent.project == project
        and parent.use_worktree
    ):
        checkout = {"sparse_preset": parent.sparse_preset, "sparse_paths": parent.sparse_paths}
        if not use_worktree:
            checkout = {"sparse_preset": None, "sparse_paths": []}
    else:
        checkout = _sparse(project, sparse_preset, use_worktree)
    task = taskboard.store.create(
        title=title,
        project=project,
        harness=harness,
        model=model,
        use_worktree=use_worktree,
        wait_for_mcp=wait_for_mcp,
        skip_permissions=skip_permissions,
        body=body,
        attachments=attachments,
        parent_task_id=parent_task_id,
        draft=draft,
        depends_on=depends_on,
        **checkout,
    )
    settle_dependencies()
    _changed(task.id)
    return get(task.id)


def queue(task_id: int) -> Task:
    """Send a draft to the end of the To Do queue, where it can be picked up,
    or to Waiting while its dependencies hold it back."""
    if get(task_id).status != DRAFT:
        raise BoardError(409, "Only a draft can be queued")
    try:
        transition(task_id, TODO, reason="queued")
    except InvalidTransition as exc:
        raise BoardError(409, str(exc)) from exc
    settle_dependencies()
    return get(task_id)


def edit(task_id: int, **fields) -> Task:
    """Change a task nobody has picked up yet.

    The run options (`RUN_OPTIONS`) are the exception: each turn reads them
    when it starts, so they can change in any status and apply from the next
    turn on.
    """
    task = get(task_id)
    if fields and fields.keys() <= RUN_OPTIONS:
        taskboard.store.update_fields(task_id, **fields)
        _changed(task_id)
        return get(task_id)
    if not task.editable:
        raise BoardError(
            409, "Only a draft, To Do or Waiting task that was never picked up can be edited"
        )
    if "title" in fields:
        fields["title"] = _check_title(fields["title"], fields.get("body", task.body))
    if "project" in fields:
        _check_project(fields["project"])
    if "harness" in fields:
        _check_harness(fields["harness"])
    if fields.get("harness", task.harness) != task.harness and "model" not in fields:
        fields["model"] = None
    if "model" in fields:
        _check_model(fields.get("harness", task.harness), fields["model"])
    if "depends_on" in fields:
        fields["depends_on"] = _check_dependencies(task_id, fields["depends_on"])
    # The preset can change until the worktree exists, which is as long as
    # the task is editable at all. Moving it to another project (or turning
    # the worktree on) without naming one picks that project's default.
    project = fields.get("project", task.project)
    use_worktree = fields.get("use_worktree", task.use_worktree)
    if "sparse_preset" in fields:
        fields.update(_sparse(project, fields.pop("sparse_preset"), use_worktree))
    elif project != task.project or (use_worktree and not task.use_worktree):
        fields.update(_sparse(project, PROJECT_DEFAULT, use_worktree))
    elif not use_worktree and task.sparse_preset:
        fields.update(sparse_preset=None, sparse_paths=[])
    if fields and not taskboard.store.edit_if_untouched(task_id, **fields):
        raise BoardError(409, "The task was picked up before the edit could be saved")
    if "depends_on" in fields:
        settle_dependencies()
    _changed(task_id)
    return get(task_id)


def add_comment(
    task_id: int,
    body: str,
    *,
    author: str = "user",
    quote_comment_id: int | None = None,
    attachments: list[str] | None = None,
    notify_user: bool = False,
) -> TaskComment:
    """Post a comment. A user comment sends a waiting task back to the queue.

    Waiting, Needs Input and Ready for Review go straight back to To Do; one
    its dependencies still hold back then returns to Waiting, with the comment
    kept for its first turn. In Progress
    keeps it for when the turn ends; To Do (or a draft) delivers it at pickup. Done tasks
    stay done. `notify_user` also pings the user with it, as a push does.
    """
    if author not in API_AUTHORS:
        raise BoardError(400, f"Unknown author {author!r}")
    if not body.strip() and not attachments:
        raise BoardError(400, "Empty comment")
    get(task_id)
    if quote_comment_id is not None and not any(
        c.id == quote_comment_id for c in taskboard.store.comments(task_id)
    ):
        raise BoardError(400, f"Comment #{quote_comment_id} isn't on task #{task_id}")
    comment = taskboard.store.add_comment(
        task_id, author, body, quote_comment_id=quote_comment_id, attachments=attachments
    )
    # Read the status only after the insert: a turn ending concurrently
    # re-checks for comments after its own move, so between the two of us
    # one always sees the other and the comment is never stranded.
    task = get(task_id)
    if author == "user" and task.status in (WAITING, NEEDS_INPUT, READY_FOR_REVIEW):
        try:
            transition(task_id, TODO, reason="new comment")
        except InvalidTransition:
            pass  # it moved on meanwhile; the comment is still undelivered
        settle_dependencies()
    _changed(task_id)
    if notify_user:
        notify.on_comment(task, comment)
    return comment


def delete_comment(task_id: int, comment_id: int) -> None:
    """Take back a user comment the agent hasn't been sent yet.

    If that comment was what sent the task back to To Do and no other
    pending comment remains, the task returns to waiting for the user in
    Needs Input rather than running a turn with nothing new.
    """
    get(task_id)
    if not taskboard.store.delete_pending_comment(task_id, comment_id):
        raise BoardError(409, "Only your own comments that are still pending can be deleted")
    task = get(task_id)
    if task.status == TODO and _requeued_by_comment(task_id):
        try:
            transition(task_id, NEEDS_INPUT, reason="pending comment deleted")
        except InvalidTransition:
            pass  # picked up meanwhile
    _changed(task_id)


def _requeued_by_comment(task_id: int) -> bool:
    """The task entered To Do because of a comment, and none is pending now."""
    comments = taskboard.store.comments(task_id)
    if any(not c.delivered for c in comments):
        return False
    moves = [c for c in comments if c.author == "system" and " → " in c.body]
    return bool(moves) and moves[-1].body.endswith("→ To Do: new comment")


def ask(task_id: int, question: str) -> TaskComment:
    """The agent needs the user: post the question; the turn's end moves the
    task to Needs Input."""
    if not question.strip():
        raise BoardError(400, "Empty question")
    if get(task_id).status != IN_PROGRESS:
        raise BoardError(409, "Only a running task can ask; comment instead")
    comment = taskboard.store.add_comment(task_id, "agent", question)
    taskboard.store.update_fields(task_id, asked_input=True)
    _changed(task_id)
    return comment


def set_pr(task_id: int, url: str) -> Task:
    url = url.strip()
    if not PR_URL_RE.match(url):
        raise BoardError(400, f"Not a GitHub pull request URL: {url!r}")
    get(task_id)
    task = taskboard.store.update_fields(task_id, pr_url=url.rstrip("/"), pr_state="OPEN")
    _changed(task_id)
    return task


def refresh_pr(task_id: int) -> Task:
    """Ask GitHub for the task's PR state now (the PR's refresh button)."""
    from yuki_conductor.taskboard import pr_watcher

    task = get(task_id)
    if not task.pr_url:
        raise BoardError(409, "This task has no pull request")
    try:
        pr_watcher.refresh_one(task)
    except pr_watcher.GhError as exc:
        raise BoardError(502, f"Couldn't check the PR: {exc}") from exc
    return get(task_id)


def cancel(task_id: int) -> Task:
    """Take a task off the queue or out of Waiting, or stop its running turn.
    Either way it ends up in Needs Input, waiting for the user's next comment."""
    task = get(task_id)
    if task.status in (TODO, WAITING):
        try:
            return transition(task_id, NEEDS_INPUT, reason="cancelled")
        except InvalidTransition:
            task = get(task_id)  # picked up meanwhile: stop the turn instead
    if task.status == IN_PROGRESS:
        # If the turn hasn't reached its agent run yet, the runner sees the
        # request before starting it.
        runner.request_cancel(task_id)
        return task
    raise BoardError(409, "Only a To Do, Waiting or In Progress task can be cancelled")


def mark_done(task_id: int) -> Task:
    """Finish a task. A running one (its agent ran `task done`) is only
    flagged: the turn's end moves it to Done, unless something else, like a
    new comment, sends it elsewhere first."""
    task = get(task_id)
    if task.status == IN_PROGRESS:
        task = taskboard.store.update_fields(task_id, done_requested=True)
        _changed(task_id)
        return task
    if task.status not in (WAITING, NEEDS_INPUT, READY_FOR_REVIEW):
        raise BoardError(
            409,
            "Only an In Progress, Waiting, Needs Input or Ready for Review task can be marked done",
        )
    try:
        return transition(task_id, DONE, reason="marked done")
    except InvalidTransition as exc:
        raise BoardError(409, str(exc)) from exc


def reopen(task_id: int) -> Task:
    """Send a Done task back to the queue.

    Its worktree is removed first (Done cleanup may still be running), so the
    next turn starts in a new one from the default branch. The session is
    kept: the runner resumes it, or starts fresh with the whole timeline if
    it's gone. A merged or closed PR is forgotten, so the PR watcher doesn't
    mark the task Done again; a still-open one stays registered.
    """
    from yuki_conductor.taskboard import cleanup

    task = get(task_id)
    if task.status != DONE:
        raise BoardError(409, "Only a Done task can be reopened")
    if not cleanup.run(task_id):
        raise BoardError(500, f"Couldn't clean up the old worktree: {get(task_id).cleanup_error}")
    task = get(task_id)  # cleanup refreshed pr_state
    fields = dict(
        worktree_path=None, cleanup_error=None, asked_input=False, done_requested=False
    )
    if task.pr_state not in ("OPEN", "DRAFT"):
        # A finished PR would mark the task Done again at the next poll.
        fields.update(branch=None, pr_url=None, pr_state=None, pr_checked_at=None)
        if task.pr_url:
            taskboard.store.add_comment(task_id, "system", f"Previous pull request: {task.pr_url}")
    taskboard.store.update_fields(task_id, **fields)
    try:
        return transition(task_id, TODO, reason="reopened")
    except InvalidTransition as exc:
        raise BoardError(409, str(exc)) from exc


def retry_cleanup(task_id: int) -> Task:
    from yuki_conductor.taskboard import cleanup

    if get(task_id).status != DONE:
        raise BoardError(409, "Only a Done task is cleaned up")
    if not cleanup.run(task_id):
        raise BoardError(500, get(task_id).cleanup_error or "Cleanup failed")
    return get(task_id)


def archive(task_id: int) -> None:
    """Remove the task's worktree and branches, then hide it from the board.

    A running task must be cancelled first; a queued one is cancelled here.
    A Waiting one is archived as it is.
    If the cleanup fails the task isn't archived, and the error is shown on
    it like a Done task's.
    """
    from yuki_conductor.taskboard import cleanup

    task = get(task_id)
    if task.status == TODO:
        try:
            task = transition(task_id, NEEDS_INPUT, reason="cancelled to archive")
        except InvalidTransition:
            task = get(task_id)  # picked up meanwhile
    if task.status == IN_PROGRESS:
        raise BoardError(409, "Cancel the running task before archiving it")
    if not cleanup.run(task_id):
        raise BoardError(
            500, f"Cleanup failed, so the task wasn't archived: {get(task_id).cleanup_error}"
        )
    if not taskboard.store.archive(task_id, expected=task.status):
        raise BoardError(409, "The task changed while it was being archived; try again")
    taskboard.store.add_comment(task_id, "system", "Archived")
    heartbeat.target_gone(TASK, str(task_id))
    settle_dependencies()  # an archived dependency holds nothing back
    _changed(task_id)


def reorder(ids: list[int]) -> None:
    try:
        taskboard.store.reorder(ids)
    except ValueError as exc:
        raise BoardError(400, str(exc)) from exc
    for task_id in ids:
        live.task_changed(task_id)


def move_to_top(task_id: int) -> Task:
    if get(task_id).status != TODO:
        raise BoardError(409, "Only To Do tasks can be reordered")
    taskboard.store.move_to_top(task_id)
    _changed(task_id)
    return get(task_id)


def board_status() -> dict:
    harvester = taskboard.active_harvester
    running = harvester.running() if harvester else taskboard.store.running_counts()
    from yuki_conductor import config

    return {
        "paused": taskboard.board_state.paused(),
        "running": {h: running.get(h, 0) for h in HARNESSES},
        "limits": {h: config.taskboard_limit(h) for h in HARNESSES},
    }


def set_paused(paused: bool) -> dict:
    taskboard.set_paused(paused)
    return board_status()


def attachment_paths(task_id: int) -> set[str]:
    """Every file the task or its comments reference: what may be served."""
    task = get(task_id)
    paths = set(task.attachments)
    for comment in taskboard.store.comments(task_id):
        paths.update(comment.attachments)
    return paths


def _changed(task_id: int) -> None:
    live.task_changed(task_id)
