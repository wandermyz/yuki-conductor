"""The one place a task's status changes.

`transition()` (and `claim()` for pickup) writes the new status, leaves a
system comment on the timeline, and then tells every registered listener.
Side effects that belong to later stages — the web broadcast, notifications,
waking the harvester, worktree cleanup — subscribe through `add_listener`
rather than being called from here, so this module stays free of web and git
imports.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass

from yuki_conductor import taskboard
from yuki_conductor.task_store import (
    DONE,
    DRAFT,
    IN_PROGRESS,
    NEEDS_INPUT,
    READY_FOR_REVIEW,
    STATUS_LABELS,
    TODO,
    WAITING,
    Task,
)

logger = logging.getLogger(__name__)

# The state machine from the PRD. To Do → In Progress isn't here: only
# `claim()` does that, atomically; nor is Waiting → In Progress, which only a
# heartbeat tick does (`claim_heartbeat()`).
ALLOWED: dict[str, frozenset[str]] = {
    DRAFT: frozenset({TODO}),  # queued
    TODO: frozenset({NEEDS_INPUT, WAITING}),
    # Waiting: on its dependencies (never picked up yet) or on its heartbeat.
    WAITING: frozenset({TODO, NEEDS_INPUT, DONE}),
    IN_PROGRESS: frozenset({TODO, WAITING, NEEDS_INPUT, READY_FOR_REVIEW, DONE}),
    NEEDS_INPUT: frozenset({TODO, DONE}),
    READY_FOR_REVIEW: frozenset({TODO, DONE}),
    DONE: frozenset({TODO}),  # reopened
}


class InvalidTransition(Exception):
    pass


@dataclass
class TransitionEvent:
    task: Task  # as it is after the change
    from_status: str
    to_status: str
    reason: str
    notify: bool  # whether the user should be pinged about it


Listener = Callable[[TransitionEvent], None]

_listeners: list[Listener] = []


def add_listener(listener: Listener) -> None:
    _listeners.append(listener)


def remove_listener(listener: Listener) -> None:
    if listener in _listeners:
        _listeners.remove(listener)


def transition(
    task_id: int,
    to: str,
    *,
    reason: str,
    notify: bool = False,
    top: bool = False,
    keep_place: bool = False,
    quiet: bool = False,
) -> Task:
    """Move a task to `to`, record why, and tell the listeners.

    A task entering To Do goes to the end of the queue, or the top when `top`
    is set (restart recovery), or keeps its `sort_order` when `keep_place` is
    (a task its dependencies stop holding back). A `quiet` move (a heartbeat tick that found
    nothing) leaves no system comment. Raises `InvalidTransition` for a move the state
    machine doesn't allow — including when the task moved on between the
    read and the write — and `KeyError` for an unknown task.
    """
    task = taskboard.store.get(task_id)
    if task is None:
        raise KeyError(task_id)
    if to not in ALLOWED.get(task.status, frozenset()):
        raise InvalidTransition(
            f"Task #{task_id}: {STATUS_LABELS[task.status]} → "
            f"{STATUS_LABELS.get(to, to)} isn't allowed"
        )
    position = None
    if to == TODO and not keep_place:
        position = "top" if top else "end"
    if not taskboard.store.set_status(task_id, to, expected=task.status, position=position):
        raise InvalidTransition(
            f"Task #{task_id} left {STATUS_LABELS[task.status]} before it could move to "
            f"{STATUS_LABELS[to]}"
        )
    return _record(task_id, task.status, to, reason, notify, comment=not quiet)


def claim(task_id: int, *, reason: str = "picked up") -> Task | None:
    """Pick up a To Do task. Returns None if it was no longer To Do."""
    if not taskboard.store.claim(task_id):
        return None
    return _record(task_id, TODO, IN_PROGRESS, reason, notify=False)


# Where a task may be when a heartbeat tick claims it: waiting on something.
# A task in Waiting because of its dependencies never is (`heartbeat_claimable`).
HEARTBEAT_CLAIMABLE = frozenset({WAITING, NEEDS_INPUT, READY_FOR_REVIEW})


def heartbeat_claimable(task: Task) -> bool:
    return task.status in HEARTBEAT_CLAIMABLE and not task.waits_on_dependencies


def claim_heartbeat(task_id: int) -> Task | None:
    """Pick up a waiting task for a heartbeat tick, quietly: no comment, no
    notification. Returns None if it isn't Waiting on its heartbeat, Needs
    Input or Ready for Review."""
    task = taskboard.store.get(task_id)
    if task is None or not heartbeat_claimable(task):
        return None
    if not taskboard.store.claim_heartbeat(task_id, task.status):
        return None
    return _record(task_id, task.status, IN_PROGRESS, "heartbeat", notify=False, comment=False)


def settle_dependencies() -> list[int]:
    """Put every never-picked-up task where its dependencies say: To Do while
    nothing holds it back, Waiting while something does. Returns the ids moved.

    Called after anything that can change that (create, queue, edit, a
    comment) and on every harvester tick, which also catches a dependency
    going Done or being archived, and a restart. A task freed from Waiting
    keeps its place in the queue. Only ever touches To Do and never-started
    Waiting tasks, so a heartbeat's Waiting is left alone.
    """
    moved = []
    blocked = taskboard.store.blocked_by()
    for task in taskboard.store.list_status(TODO):
        if task.id in blocked:  # only ever lists never-started tasks
            waits = ", ".join(f"#{i}" for i in blocked[task.id])
            if _try(task.id, WAITING, reason=f"waits for {waits}"):
                moved.append(task.id)
    for task in taskboard.store.list_status(WAITING):
        if task.waits_on_dependencies and task.id not in blocked:
            if _try(task.id, TODO, reason="dependencies done", keep_place=True):
                moved.append(task.id)
    return moved


def _try(task_id: int, to: str, **kwargs) -> bool:
    try:
        transition(task_id, to, **kwargs)
    except InvalidTransition:
        return False  # it moved on meanwhile (picked up, cancelled)
    return True


def _record(
    task_id: int, from_status: str, to: str, reason: str, notify: bool, comment: bool = True
) -> Task:
    if comment:
        taskboard.store.add_comment(
            task_id,
            "system",
            f"{STATUS_LABELS[from_status]} → {STATUS_LABELS[to]}: {reason}",
        )
    task = taskboard.store.get(task_id)
    event = TransitionEvent(
        task=task, from_status=from_status, to_status=to, reason=reason, notify=notify
    )
    for listener in list(_listeners):
        try:
            listener(event)
        except Exception:
            logger.warning("Taskboard transition listener failed", exc_info=True)
    return task
