"""The Waiting status: on dependencies (never picked up) or on a heartbeat."""

import pytest
from fastapi.testclient import TestClient

from yuki_conductor import heartbeat, taskboard, web_server
from yuki_conductor import heartbeat_store as hs
from yuki_conductor.harness.base import RunResult
from yuki_conductor.heartbeat_store import TASK
from yuki_conductor.task_store import (
    DONE,
    DRAFT,
    IN_PROGRESS,
    NEEDS_INPUT,
    READY_FOR_REVIEW,
    TODO,
    WAITING,
)
from yuki_conductor.taskboard import actions, routes, runner, transitions
from yuki_conductor.taskboard import harvester as harvester_mod
from yuki_conductor.taskboard.harvester import Harvester
from yuki_conductor.taskboard.transitions import (
    InvalidTransition,
    claim,
    settle_dependencies,
    transition,
)


class FakeProjects:
    def presets(self, name):
        return []

    def get_path(self, name):
        return "/repo"


@pytest.fixture
def client(monkeypatch):
    enabled = {"claude-code": object()}
    monkeypatch.setattr(actions, "ProjectStore", FakeProjects)
    monkeypatch.setattr(actions, "HARNESSES", enabled)
    monkeypatch.setattr(routes, "HARNESSES", enabled)
    monkeypatch.setattr(harvester_mod, "HARNESSES", enabled)
    monkeypatch.setattr(actions, "default_harness", lambda: "claude-code")
    monkeypatch.setattr(taskboard, "active_harvester", None)
    return TestClient(web_server.create_api())


def _create(client, **kw):
    r = client.post("/api/tasks", json={"title": "t", "project": "p", "use_worktree": False, **kw})
    assert r.status_code == 201, r.text
    return r.json()


def _status(task_id):
    return taskboard.store.get(task_id).status


def _moves(task_id):
    return [c.body for c in taskboard.store.comments(task_id) if c.author == "system"]


# -- state machine -------------------------------------------------------------


def test_waiting_moves():
    task = taskboard.store.create(title="t", project="p", harness="claude-code", use_worktree=False)
    assert transition(task.id, WAITING, reason="x").status == WAITING
    assert transition(task.id, TODO, reason="x").status == TODO
    transition(task.id, WAITING, reason="x")
    for to in (IN_PROGRESS, READY_FOR_REVIEW, DRAFT):
        with pytest.raises(InvalidTransition):
            transition(task.id, to, reason="x")
    assert transition(task.id, NEEDS_INPUT, reason="cancelled").status == NEEDS_INPUT
    with pytest.raises(InvalidTransition):
        transition(task.id, WAITING, reason="x")
    claim(transition(task.id, TODO, reason="x").id)
    assert transition(task.id, WAITING, reason="heartbeat").status == WAITING
    assert transition(task.id, DONE, reason="x").status == DONE


def test_only_a_heartbeat_waiting_task_is_heartbeat_claimable():
    dep = taskboard.store.create(title="d", project="p", harness="claude-code", use_worktree=False)
    task = taskboard.store.create(
        title="t", project="p", harness="claude-code", use_worktree=False, depends_on=[dep.id]
    )
    settle_dependencies()
    assert _status(task.id) == WAITING
    assert transitions.claim_heartbeat(task.id) is None
    assert taskboard.store.claim_heartbeat(task.id, WAITING) is False  # the store refuses too
    claim(dep.id)
    transition(dep.id, WAITING, reason="heartbeat")
    claimed = transitions.claim_heartbeat(dep.id)
    assert claimed.status == IN_PROGRESS and claimed.heartbeat_return_status == WAITING


# -- waiting on dependencies ----------------------------------------------------


def test_created_with_unfinished_dependencies_waits(client):
    dep = _create(client, title="dep")
    task = _create(client, depends_on=[dep["id"]])
    assert task["status"] == WAITING and task["status_label"] == "Waiting"
    assert task["blocked_by"] == [dep["id"]] and task["editable"]
    assert _moves(task["id"]) == [f"To Do → Waiting: waits for #{dep['id']}"]
    free = _create(client, depends_on=[])
    assert free["status"] == TODO


def test_queued_draft_with_unfinished_dependencies_waits(client):
    dep = _create(client)
    draft = _create(client, draft=True, depends_on=[dep["id"]])
    assert draft["status"] == DRAFT  # a draft never waits
    r = client.post(f"/api/tasks/{draft['id']}/queue")
    assert r.status_code == 200 and r.json()["status"] == WAITING


def test_editing_dependencies_moves_between_todo_and_waiting(client):
    dep = _create(client)
    task = _create(client)
    r = client.patch(f"/api/tasks/{task['id']}", json={"depends_on": [dep["id"]]})
    assert r.status_code == 200 and r.json()["status"] == WAITING
    r = client.patch(f"/api/tasks/{task['id']}", json={"title": "still editable"})
    assert r.status_code == 200 and r.json()["status"] == WAITING
    r = client.patch(f"/api/tasks/{task['id']}", json={"depends_on": []})
    assert r.json()["status"] == TODO


def test_dependency_done_frees_the_task_in_its_place(client):
    dep = _create(client)
    task = _create(client, depends_on=[dep["id"]])
    later = _create(client)
    assert _status(task["id"]) == WAITING
    claim(dep["id"])
    transition(dep["id"], DONE, reason="x")
    h = Harvester(run_turn=lambda task_id: None)
    taskboard.board_state.set_paused(True)
    h.tick()  # the sweep runs even while the board is paused
    assert _status(task["id"]) == TODO
    assert _moves(task["id"])[-1] == "Waiting → To Do: dependencies done"
    # It kept its place: ahead of the task created after it.
    assert [t.id for t in taskboard.store.list_status(TODO)] == [task["id"], later["id"]]


def test_dependency_ready_for_review_frees_the_task(client):
    """Work up for review is enough to build on: the chain doesn't wait for the merge."""
    dep = _create(client)
    task = _create(client, depends_on=[dep["id"]])
    assert _status(task["id"]) == WAITING
    h = Harvester(run_turn=lambda task_id: None)
    transitions.add_listener(h.on_transition)
    claim(dep["id"])
    transition(dep["id"], NEEDS_INPUT, reason="x")
    h.tick()
    assert _status(task["id"]) == WAITING  # Needs Input isn't review
    transition(dep["id"], TODO, reason="x")
    claim(dep["id"])
    h._wake.clear()
    transition(dep["id"], READY_FOR_REVIEW, reason="x")
    assert h._wake.is_set()  # the move wakes the harvester
    taskboard.board_state.set_paused(True)
    h.tick()
    assert _status(task["id"]) == TODO
    assert _moves(task["id"])[-1] == "Waiting → To Do: dependencies done"


def test_dependency_archived_frees_the_task(client):
    dep = _create(client, draft=True)
    task = _create(client, depends_on=[dep["id"]])
    assert _status(task["id"]) == WAITING
    assert client.post(f"/api/tasks/{dep['id']}/archive").status_code == 200
    assert _status(task["id"]) == TODO


def test_harvester_moves_a_blocked_todo_task_to_waiting(client):
    """Restart, or anything else that left a blocked task in To Do."""
    dep = _create(client, draft=True)
    task = taskboard.store.create(
        title="t", project="p", harness="claude-code", use_worktree=False, depends_on=[dep["id"]]
    )
    assert _status(task.id) == TODO
    assert Harvester(run_turn=lambda task_id: None).tick() == []
    assert _status(task.id) == WAITING


def test_comment_on_dependency_waiting_task_bounces_back_and_is_kept(client):
    dep = _create(client)
    task = _create(client, depends_on=[dep["id"]])
    r = client.post(f"/api/tasks/{task['id']}/comments", json={"body": "also do X"})
    assert r.status_code == 201
    assert _status(task["id"]) == WAITING
    assert _moves(task["id"])[-2:] == [
        "Waiting → To Do: new comment",
        f"To Do → Waiting: waits for #{dep['id']}",
    ]
    (pending,) = taskboard.store.undelivered(task["id"])
    assert pending.body == "also do X"
    # A second comment does the same once more, nothing more.
    client.post(f"/api/tasks/{task['id']}/comments", json={"body": "and Y"})
    assert _status(task["id"]) == WAITING
    assert len(taskboard.store.undelivered(task["id"])) == 2


def test_cancel_and_done_and_archive_from_waiting(client):
    dep = _create(client)
    a = _create(client, depends_on=[dep["id"]])
    r = client.post(f"/api/tasks/{a['id']}/cancel")
    assert r.status_code == 200 and _status(a["id"]) == NEEDS_INPUT
    settle_dependencies()
    assert _status(a["id"]) == NEEDS_INPUT  # the sweep never touches Needs Input
    b = _create(client, depends_on=[dep["id"]])
    assert client.post(f"/api/tasks/{b['id']}/done").status_code == 200
    assert _status(b["id"]) == DONE
    c = _create(client, depends_on=[dep["id"]])
    assert client.post(f"/api/tasks/{c['id']}/archive").status_code == 200
    assert taskboard.store.get(c["id"]).archived_at is not None


def test_recover_leaves_waiting_alone(client):
    dep = _create(client)
    task = _create(client, depends_on=[dep["id"]])
    Harvester(run_turn=lambda task_id: None).recover()
    assert _status(task["id"]) == WAITING


def test_list_status_cli_choices():
    from yuki_conductor.cli import main

    with pytest.raises(SystemExit):
        main(["task", "list", "--status", "bogus"])


# -- waiting on a heartbeat -------------------------------------------------------


class FakeHarness:
    name = "claude-code"
    missing_session_marker = None

    def session_exists(self, session_id, cwd):
        return True


@pytest.fixture
def board(monkeypatch, client):
    monkeypatch.setattr(runner, "get_harness", lambda name: FakeHarness())
    monkeypatch.setattr(runner, "ProjectStore", FakeProjects)
    script = []
    monkeypatch.setattr(runner, "run_agent", lambda harness, prompt, **kw: script.pop(0)())
    transitions.add_listener(heartbeat.on_task_transition)
    h = Harvester()

    def run(*steps):
        script.extend(steps)
        started = h.tick()
        h.join(5)
        return started

    return run


def _task_with_heartbeat_turn(board, *, paused=False):
    task = taskboard.store.create(title="t", project="p", harness="claude-code", use_worktree=False)

    def sets_heartbeat():
        heartbeat.set_heartbeat(TASK, str(task.id), "check CI", interval_s=60)
        if paused:
            hs.store.set_paused(TASK, str(task.id), True)
        return RunResult(text="Waiting on CI.", session_id="sess")

    seen = []
    transitions.add_listener(seen.append)
    board(sets_heartbeat)
    transitions.remove_listener(seen.append)
    return task, seen


def test_turn_with_active_heartbeat_waits_quietly(board):
    task, seen = _task_with_heartbeat_turn(board)
    assert _status(task.id) == WAITING
    assert seen[-1].to_status == WAITING and not seen[-1].notify
    assert _moves(task.id)[-1] == "In Progress → Waiting: waiting on its heartbeat"


def test_turn_with_paused_heartbeat_goes_to_review(board):
    task, _ = _task_with_heartbeat_turn(board, paused=True)
    assert _status(task.id) == READY_FOR_REVIEW


def test_turn_with_heartbeat_and_pr_goes_to_review(board):
    task = taskboard.store.create(title="t", project="p", harness="claude-code", use_worktree=False)

    def opens_pr():
        heartbeat.set_heartbeat(TASK, str(task.id), "check CI", interval_s=60)
        actions.set_pr(task.id, "https://github.com/o/r/pull/1")
        return RunResult(text="Opened.", session_id="sess")

    board(opens_pr)
    assert _status(task.id) == READY_FOR_REVIEW


def _set_heartbeat_column(task_id, column, value):
    hs.store._execute(
        f"UPDATE heartbeats SET {column} = ? WHERE target_kind = ? AND target_id = ?",
        (value, TASK, str(task_id)),
    )


def _make_due(task_id):
    _set_heartbeat_column(task_id, "next_due_at", 0)


def test_quiet_tick_returns_to_waiting_and_pr_tick_goes_to_review(board):
    task, _ = _task_with_heartbeat_turn(board)
    _make_due(task.id)
    before = len(taskboard.store.comments(task.id))
    assert board(lambda: RunResult(text="still running", session_id="sess")) == [task.id]
    assert _status(task.id) == WAITING
    assert len(taskboard.store.comments(task.id)) == before

    _make_due(task.id)
    seen = []
    transitions.add_listener(seen.append)

    def registers_pr():
        actions.set_pr(task.id, "https://github.com/o/r/pull/2")
        return RunResult(text="opened it", session_id="sess")  # no <notify>

    board(registers_pr)
    assert _status(task.id) == READY_FOR_REVIEW
    assert seen[-1].notify and seen[-1].reason == "heartbeat: PR opened"
    newest = hs.store.ticks(TASK, str(task.id))[0]  # newest first
    assert newest.outcome == hs.NOTIFIED


def test_comment_on_heartbeat_waiting_task_requeues(board, client):
    task, _ = _task_with_heartbeat_turn(board)
    client.post(f"/api/tasks/{task.id}/comments", json={"body": "any news?"})
    assert _status(task.id) == TODO  # it has run, so it doesn't wait on dependencies


def test_recover_returns_an_interrupted_tick_to_waiting(board):
    task, _ = _task_with_heartbeat_turn(board)
    transitions.claim_heartbeat(task.id)
    Harvester().recover()
    assert _status(task.id) == WAITING


@pytest.mark.parametrize("how", ["stop", "pause", "expire"])
def test_heartbeat_going_away_hands_a_waiting_task_back(board, how):
    task, _ = _task_with_heartbeat_turn(board)
    seen = []
    transitions.add_listener(seen.append)
    if how == "stop":
        heartbeat.stop(TASK, str(task.id))
    elif how == "pause":
        heartbeat.update(TASK, str(task.id), paused=True)
    else:
        _set_heartbeat_column(task.id, "expires_at", 0)
        heartbeat.expire()
    assert _status(task.id) == NEEDS_INPUT
    assert seen[-1].notify


def test_pr_watcher_ignores_waiting(board, monkeypatch):
    from yuki_conductor.taskboard import pr_watcher

    task, _ = _task_with_heartbeat_turn(board)
    taskboard.store.update_fields(task.id, pr_url="https://github.com/o/r/pull/3")
    calls = []
    monkeypatch.setattr(pr_watcher, "statuses", lambda urls: calls.append(list(urls)) or {})
    pr_watcher.poll()
    assert calls == []
    assert _status(task.id) == WAITING


def test_resolve_outcome_waiting_rules():
    task = taskboard.store.create(title="t", project="p", harness="claude-code", use_worktree=False)
    ok = RunResult(text="done", session_id="s")
    resolve = runner.resolve_outcome
    out = resolve(task, ok, cancelled=False, has_new_comments=False, heartbeat_active=True)
    assert (out.status, out.notify) == (WAITING, False)
    assert resolve(task, ok, cancelled=False, has_new_comments=False).status == READY_FOR_REVIEW
    with_pr = taskboard.store.update_fields(task.id, pr_url="https://github.com/o/r/pull/1")
    out = resolve(with_pr, ok, cancelled=False, has_new_comments=False, heartbeat_active=True)
    assert out.status == READY_FOR_REVIEW
    asked = taskboard.store.update_fields(task.id, pr_url=None, asked_input=True)
    out = resolve(asked, ok, cancelled=False, has_new_comments=False, heartbeat_active=True)
    assert out.status == NEEDS_INPUT
    tick = taskboard.store.update_fields(task.id, asked_input=False)
    tick.heartbeat_return_status = WAITING
    out = resolve(
        tick, ok, cancelled=False, has_new_comments=False, heartbeat_tick=True,
        heartbeat_active=True,
    )
    assert (out.status, out.quiet) == (WAITING, True)
    out = resolve(tick, ok, cancelled=False, has_new_comments=False, heartbeat_tick=True)
    assert (out.status, out.notify) == (NEEDS_INPUT, True)  # its heartbeat went away
    out = resolve(
        tick, ok, cancelled=False, has_new_comments=False, heartbeat_tick=True, new_pr=True
    )
    assert (out.status, out.notify) == (READY_FOR_REVIEW, True)


def test_heartbeat_stopped_during_a_quiet_tick_hands_the_task_back(board):
    task, _ = _task_with_heartbeat_turn(board)
    _make_due(task.id)

    def stops_it():
        heartbeat.stop(TASK, str(task.id))  # the task is In Progress: nothing moves yet
        return RunResult(text="nothing new", session_id="sess")

    board(stops_it)
    assert _status(task.id) == NEEDS_INPUT
    assert _moves(task.id)[-1] == "In Progress → Needs Input: heartbeat ended"
