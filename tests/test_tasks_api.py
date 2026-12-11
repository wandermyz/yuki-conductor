"""The /api/tasks and /api/taskboard endpoints."""

import time

import pytest
from fastapi.testclient import TestClient

from yuki_conductor import taskboard, web_server
from yuki_conductor.task_store import DONE, IN_PROGRESS, NEEDS_INPUT, READY_FOR_REVIEW, TODO
from yuki_conductor.taskboard import actions, routes, runner
from yuki_conductor.taskboard.transitions import claim, transition


class FakeProjects:
    def presets(self, name):
        return []

    def get_path(self, name):
        return {"proj": "/repo", "other": "/other"}.get(name)


@pytest.fixture
def client(monkeypatch):
    enabled = {"claude-code": object(), "pi": object()}
    monkeypatch.setattr(actions, "ProjectStore", FakeProjects)
    monkeypatch.setattr(actions, "HARNESSES", enabled)
    monkeypatch.setattr(routes, "HARNESSES", enabled)
    monkeypatch.setattr(actions, "default_harness", lambda: "claude-code")
    monkeypatch.setattr(taskboard, "active_harvester", None)
    return TestClient(web_server.create_api())


def _create(client, **kw):
    payload = {"title": "Do it", "project": "proj", **kw}
    r = client.post("/api/tasks", json=payload)
    assert r.status_code == 201, r.text
    return r.json()


def _status(task_id):
    return taskboard.store.get(task_id).status


def test_create_and_get(client, tmp_path):
    f = tmp_path / "spec.md"
    f.write_text("spec")
    task = _create(client, body="**md**", attachments=[str(f)], use_worktree=False)
    assert task["harness"] == "claude-code"
    assert task["status"] == TODO and task["status_label"] == "To Do"
    assert task["editable"] and task["harness_enabled"]
    got = client.get(f"/api/tasks/{task['id']}").json()
    assert got["body"] == "**md**"
    assert got["attachments"][0]["filename"] == "spec.md"
    assert got["comments"] == [] and got["children"] == [] and got["parent"] is None
    # The file is served because the task references it...
    assert client.get(got["attachments"][0]["url"]).text == "spec"
    # ...and nothing else is.
    assert client.get(f"/api/tasks/{task['id']}/file", params={"path": "/etc/hosts"}).status_code == 404


@pytest.mark.parametrize("field", ["wait_for_mcp", "skip_permissions"])
def test_task_launch_options_default_off_and_persist(client, field):
    default = _create(client)
    assert default[field] is False
    task = _create(client, **{field: True})
    assert task[field] is True
    assert getattr(taskboard.store.get(task["id"]), field) is True
    assert client.get(f"/api/tasks/{task['id']}").json()[field] is True
    edited = client.patch(f"/api/tasks/{task['id']}", json={field: False})
    assert edited.status_code == 200
    assert edited.json()[field] is False
    assert getattr(taskboard.store.get(task["id"]), field) is False
    assert client.patch(f"/api/tasks/{task['id']}", json={field: None}).status_code == 400
    # Picked up, it's no longer editable, but the run options still change:
    # each turn reads them when it starts.
    claim(task["id"])
    assert client.patch(f"/api/tasks/{task['id']}", json={"title": "x"}).status_code == 409
    r = client.patch(f"/api/tasks/{task['id']}", json={field: True})
    assert r.status_code == 200 and r.json()[field] is True
    assert getattr(taskboard.store.get(task["id"]), field) is True
    # Only on their own: mixed with a locked field, the whole edit is refused.
    mixed = client.patch(f"/api/tasks/{task['id']}", json={field: False, "title": "x"})
    assert mixed.status_code == 409
    assert getattr(taskboard.store.get(task["id"]), field) is True
    transition(task["id"], NEEDS_INPUT, reason="x")
    transition(task["id"], DONE, reason="x")
    r = client.patch(f"/api/tasks/{task['id']}", json={field: False})
    assert r.status_code == 200 and r.json()[field] is False


@pytest.mark.parametrize(
    "payload, detail",
    [
        ({"title": " ", "project": "proj", "body": " \n "}, "title or a description"),
        ({"title": "t", "project": "nope"}, "isn't registered"),
        ({"title": "t", "project": "proj", "harness": "dsh"}, "isn't enabled"),
        ({"title": "t", "project": "proj", "attachments": ["/no/such/file"]}, "Not a file"),
        ({"title": "t", "project": "proj", "parent_task_id": 999}, "not found"),
    ],
)
def test_create_validation(client, payload, detail):
    r = client.post("/api/tasks", json=payload)
    assert r.status_code in (400, 404)
    assert detail in r.json()["detail"]


def test_blank_title_comes_from_the_body(client):
    task = _create(client, title=" ", body="  Fix the\n  login   bug  ")
    assert task["title"] == "Fix the login bug"
    long = _create(client, title="", body="word " * 40)
    assert len(long["title"]) == actions.TITLE_FROM_BODY_MAX and long["title"].endswith("…")
    edited = client.patch(f"/api/tasks/{task['id']}", json={"title": "", "body": "New body"})
    assert edited.json()["title"] == "New body"
    assert client.patch(f"/api/tasks/{task['id']}", json={"title": " "}).json()["title"] == "New body"


def test_web_uploads_resolve_to_paths(client, monkeypatch, tmp_path):
    f = tmp_path / "shot.png"
    f.write_bytes(b"png")
    monkeypatch.setattr(routes, "resolve_file", lambda fid: f if fid == "abc" else None)
    task = _create(client, attachment_ids=["abc"])
    assert taskboard.store.get(task["id"]).attachments == [str(f)]
    assert client.post("/api/tasks", json={"title": "t", "project": "proj", "attachment_ids": ["zzz"]}).status_code == 400


def test_edit_adds_web_uploads(client, monkeypatch, tmp_path):
    spec, shot = tmp_path / "spec.md", tmp_path / "shot.png"
    spec.write_text("spec")
    shot.write_bytes(b"png")
    monkeypatch.setattr(routes, "resolve_file", lambda fid: shot if fid == "abc" else None)
    task = _create(client, attachments=[str(spec)])
    r = client.patch(f"/api/tasks/{task['id']}", json={"body": "![shot](/api/files/abc)", "attachment_ids": ["abc"]})
    assert r.status_code == 200, r.text
    assert taskboard.store.get(task["id"]).attachments == [str(spec), str(shot)]
    assert taskboard.store.get(task["id"]).body == "![shot](/api/files/abc)"


def test_list_counts_comments_and_hides_archive(client):
    a = _create(client, title="a")
    _create(client, title="b")
    client.post(f"/api/tasks/{a['id']}/comments", json={"body": "hi"})
    tasks = client.get("/api/tasks").json()
    assert [t["title"] for t in tasks] == ["a", "b"]
    assert tasks[0]["comment_count"] == 1


def test_list_leaves_out_the_description(client):
    task = _create(client, body="a long description")
    assert "body" not in client.get("/api/tasks").json()[0]
    assert client.get(f"/api/tasks/{task['id']}").json()["body"] == "a long description"


def test_edit_only_before_pickup(client):
    task = _create(client)
    r = client.patch(f"/api/tasks/{task['id']}", json={"title": "Renamed", "harness": "pi"})
    assert r.status_code == 200
    assert r.json()["title"] == "Renamed" and r.json()["harness"] == "pi"
    assert client.patch(f"/api/tasks/{task['id']}", json={"project": "nope"}).status_code == 400
    claim(task["id"])
    transition(task["id"], NEEDS_INPUT, reason="x")
    transition(task["id"], TODO, reason="x")  # To Do again, but it was picked up once
    assert client.patch(f"/api/tasks/{task['id']}", json={"title": "x"}).status_code == 409


@pytest.mark.parametrize(
    "setup, expected",
    [
        ([NEEDS_INPUT], TODO),
        ([IN_PROGRESS, READY_FOR_REVIEW], TODO),
        ([IN_PROGRESS], IN_PROGRESS),  # delivered when the turn ends
        ([], TODO),
    ],
)
def test_user_comment_requeue_rules(client, setup, expected):
    task = _create(client)
    for step in setup:
        if step == IN_PROGRESS:
            claim(task["id"])
        else:
            transition(task["id"], step, reason="setup")
    r = client.post(f"/api/tasks/{task['id']}/comments", json={"body": "more"})
    assert r.status_code == 201
    assert r.json()["delivered"] is False
    assert _status(task["id"]) == expected


def test_comment_on_done_task_does_not_reopen(client):
    task = _create(client)
    transition(task["id"], NEEDS_INPUT, reason="x")
    client.post(f"/api/tasks/{task['id']}/done")
    client.post(f"/api/tasks/{task['id']}/comments", json={"body": "thanks"})
    assert _status(task["id"]) == "done"


def test_agent_comment_never_requeues(client):
    task = _create(client)
    transition(task["id"], NEEDS_INPUT, reason="x")
    r = client.post(f"/api/tasks/{task['id']}/comments", json={"body": "note", "author": "agent"})
    assert r.json()["delivered"] is True
    assert _status(task["id"]) == NEEDS_INPUT


def test_comment_validation(client):
    task = _create(client)
    assert client.post(f"/api/tasks/{task['id']}/comments", json={"body": " "}).status_code == 400
    assert client.post(f"/api/tasks/{task['id']}/comments", json={"body": "x", "author": "system"}).status_code == 400
    assert client.post("/api/tasks/999/comments", json={"body": "x"}).status_code == 404


def test_comment_racing_the_end_of_a_turn_still_requeues(client, monkeypatch):
    """The turn moves the task to review while the comment is being stored."""
    task = _create(client)
    claim(task["id"])
    real_add = taskboard.store.add_comment

    def add_while_turn_ends(task_id, author, body, **kw):
        if author == "user":
            transition(task_id, READY_FOR_REVIEW, reason="turn finished")
        return real_add(task_id, author, body, **kw)

    monkeypatch.setattr(taskboard.store, "add_comment", add_while_turn_ends)
    client.post(f"/api/tasks/{task['id']}/comments", json={"body": "wait"})
    assert _status(task["id"]) == TODO


def test_delete_pending_comment(client):
    task = _create(client)
    tid = task["id"]
    first = client.post(f"/api/tasks/{tid}/comments", json={"body": "oops"}).json()
    reply = client.post(
        f"/api/tasks/{tid}/comments", json={"body": "more", "quote_comment_id": first["id"]}
    ).json()
    assert client.delete(f"/api/tasks/{tid}/comments/{first['id']}").status_code == 200
    comments = client.get(f"/api/tasks/{tid}").json()["comments"]
    assert [c["id"] for c in comments] == [reply["id"]]
    assert comments[0]["quote_comment_id"] is None
    assert taskboard.store.search("oops") == []
    # Gone already, on another task, or unknown task.
    assert client.delete(f"/api/tasks/{tid}/comments/{first['id']}").status_code == 409
    other = _create(client)
    assert client.delete(f"/api/tasks/{other['id']}/comments/{reply['id']}").status_code == 409
    assert client.delete(f"/api/tasks/999/comments/{reply['id']}").status_code == 404


def test_delivered_and_agent_comments_cannot_be_deleted(client):
    task = _create(client)
    tid = task["id"]
    sent = client.post(f"/api/tasks/{tid}/comments", json={"body": "sent"}).json()
    taskboard.store.mark_delivered([sent["id"]])
    agent = client.post(f"/api/tasks/{tid}/comments", json={"body": "hi", "author": "agent"}).json()
    for c in (sent, agent):
        assert client.delete(f"/api/tasks/{tid}/comments/{c['id']}").status_code == 409


def test_deleting_the_requeuing_comment_returns_to_needs_input(client):
    task = _create(client)
    tid = task["id"]
    claim(tid)
    transition(tid, READY_FOR_REVIEW, reason="turn finished")
    a = client.post(f"/api/tasks/{tid}/comments", json={"body": "a"}).json()
    b = client.post(f"/api/tasks/{tid}/comments", json={"body": "b"}).json()
    assert _status(tid) == TODO
    client.delete(f"/api/tasks/{tid}/comments/{a['id']}")
    assert _status(tid) == TODO  # b still pending
    client.delete(f"/api/tasks/{tid}/comments/{b['id']}")
    assert _status(tid) == NEEDS_INPUT


def test_deleting_a_comment_on_a_new_task_keeps_it_queued(client):
    task = _create(client)
    c = client.post(f"/api/tasks/{task['id']}/comments", json={"body": "x"}).json()
    client.delete(f"/api/tasks/{task['id']}/comments/{c['id']}")
    assert _status(task["id"]) == TODO


def test_quote_must_be_on_the_same_task(client):
    a, b = _create(client), _create(client)
    other = client.post(f"/api/tasks/{b['id']}/comments", json={"body": "x"}).json()
    r = client.post(f"/api/tasks/{a['id']}/comments", json={"body": "y", "quote_comment_id": other["id"]})
    assert r.status_code == 400


def test_edit_rejects_nulls(client):
    task = _create(client)
    for field in ("title", "use_worktree", "body"):
        assert client.patch(f"/api/tasks/{task['id']}", json={field: None}).status_code == 400


def test_quote_reply(client):
    task = _create(client)
    first = client.post(f"/api/tasks/{task['id']}/comments", json={"body": "q"}).json()
    reply = client.post(
        f"/api/tasks/{task['id']}/comments", json={"body": "> q\n\na", "quote_comment_id": first["id"]}
    ).json()
    assert reply["quote_comment_id"] == first["id"]


def test_ask_and_pr(client):
    task = _create(client)
    assert client.post(f"/api/tasks/{task['id']}/ask", json={"question": "Which DB?"}).status_code == 409
    claim(task["id"])
    assert client.post(f"/api/tasks/{task['id']}/ask", json={"question": "Which DB?"}).status_code == 201
    stored = taskboard.store.get(task["id"])
    assert stored.asked_input
    assert taskboard.store.comments(task["id"])[-1].author == "agent"
    r = client.post(f"/api/tasks/{task['id']}/pr", json={"url": "https://github.com/o/r/pull/9/"})
    assert r.json()["pr_url"] == "https://github.com/o/r/pull/9"
    assert r.json()["pr_state"] == "OPEN"
    assert client.post(f"/api/tasks/{task['id']}/pr", json={"url": "https://example.com"}).status_code == 400


def test_cancel_todo_and_in_progress(client, monkeypatch):
    queued = _create(client)
    assert client.post(f"/api/tasks/{queued['id']}/cancel").json()["status"] == NEEDS_INPUT

    running = _create(client)
    claim(running["id"])
    killed = []
    monkeypatch.setattr(runner, "cancel_process", lambda key: killed.append(key) or True)
    assert client.post(f"/api/tasks/{running['id']}/cancel").status_code == 200
    assert killed == [f"task:{running['id']}"]
    assert runner._cancel_pending(running["id"])
    runner.clear_cancel(running["id"])

    assert client.post(f"/api/tasks/{queued['id']}/cancel").status_code == 409


def test_mark_done(client):
    task = _create(client)
    assert client.post(f"/api/tasks/{task['id']}/done").status_code == 409
    transition(task["id"], NEEDS_INPUT, reason="x")
    done = client.post(f"/api/tasks/{task['id']}/done").json()
    assert done["status"] == "done" and done["done_at"]
    assert client.post(f"/api/tasks/{task['id']}/done").status_code == 409


def test_mark_done_while_running_waits_for_the_turn(client):
    task = _create(client)
    claim(task["id"])
    running = client.post(f"/api/tasks/{task['id']}/done").json()
    assert running["status"] == "in_progress"
    assert taskboard.store.get(task["id"]).done_requested


def test_list_thumbnail_is_the_latest_picture(client, tmp_path, monkeypatch):
    uploads = tmp_path / "uploads"
    (uploads / "abc").mkdir(parents=True)
    (uploads / "abc" / "pasted.png").write_text("x")
    monkeypatch.setattr("yuki_conductor.messaging.web_platform.WEB_UPLOADS_DIR", uploads)
    shot, later = tmp_path / "shot.png", tmp_path / "later.JPG"
    spec = tmp_path / "spec.md"
    for f in (shot, later, spec):
        f.write_text("x")
    _create(client, title="plain", attachments=[str(spec)])
    _create(client, title="pictured", body="see ![a](/api/files/abc) ![gone](/api/files/def)")
    _create(client, title="deleted", body="![gone](/api/files/def)")
    attached = _create(client, title="attached", attachments=[str(shot)])
    taskboard.store.add_comment(attached["id"], "agent", "done", attachments=[str(later)])
    taskboard.store.add_comment(attached["id"], "agent", "no picture here")
    moved = _create(client, title="moved", attachments=[str(shot)])
    taskboard.store.add_comment(
        moved["id"], "agent", "gone", attachments=[str(tmp_path / "missing.png")]
    )
    thumbs = {t["title"]: t["thumbnail_url"] for t in client.get("/api/tasks").json()}
    assert thumbs["plain"] is None
    # A picture whose file is gone is skipped for an older one, or none.
    assert thumbs["pictured"] == "/api/files/abc"
    assert thumbs["deleted"] is None
    assert thumbs["moved"].endswith("shot.png")
    # The comment's picture is newer than the description's, and is served.
    assert thumbs["attached"].endswith("later.JPG")
    assert client.get(thumbs["attached"]).text == "x"


def test_drafts_can_be_reordered(client):
    a, b = (_create(client, title=t, draft=True) for t in "ab")
    assert client.put("/api/tasks/order", json={"ids": [b["id"], a["id"]]}).status_code == 200
    assert [t.title for t in taskboard.store.list_status("draft")] == ["b", "a"]


def test_order_and_top(client):
    a, b, c = (_create(client, title=t) for t in "abc")
    assert client.put("/api/tasks/order", json={"ids": [c["id"], a["id"], b["id"]]}).status_code == 200
    assert [t.title for t in taskboard.store.list_status(TODO)] == ["c", "a", "b"]
    client.post(f"/api/tasks/{b['id']}/top")
    assert [t.title for t in taskboard.store.list_status(TODO)] == ["b", "c", "a"]
    claim(a["id"])
    assert client.put("/api/tasks/order", json={"ids": [a["id"], b["id"]]}).status_code == 400


def test_children_and_parent(client):
    parent = _create(client, title="parent")
    child = _create(client, title="child", parent_task_id=parent["id"])
    assert client.get(f"/api/tasks/{parent['id']}").json()["children"][0]["id"] == child["id"]
    assert client.get(f"/api/tasks/{child['id']}").json()["parent"]["title"] == "parent"


def test_board_state_and_pause(client, monkeypatch):
    from yuki_conductor import config

    monkeypatch.setattr(config, "TASKBOARD_CONCURRENCY", {})
    task = _create(client)
    claim(task["id"])
    state = client.get("/api/taskboard/state").json()
    assert state == {
        "paused": False,
        "running": {"claude-code": 1, "pi": 0},
        "limits": {"claude-code": 10, "pi": 1},
    }
    assert client.put("/api/taskboard/state", json={"paused": True}).json()["paused"] is True
    assert taskboard.board_state.paused()


def test_pr_refresh(client, monkeypatch):
    from yuki_conductor.taskboard import pr_watcher

    monkeypatch.setattr(pr_watcher, "refresh", lambda: True)
    r = client.post("/api/taskboard/pr-refresh")
    assert r.status_code == 202
    assert r.json() == {"started": True}


def test_steps_replay(client, monkeypatch):
    from yuki_conductor.taskboard import live

    task = _create(client)
    monkeypatch.setattr(live, "steps", lambda tid: [{"kind": "text", "label": "hi", "seq": 0}])
    assert client.get(f"/api/tasks/{task['id']}/steps").json()[0]["label"] == "hi"
    assert client.get("/api/tasks/999/steps").status_code == 404


def test_archive(client, monkeypatch):
    from yuki_conductor.taskboard import cleanup

    ran = []
    monkeypatch.setattr(cleanup, "run", lambda tid: ran.append(tid) or True)
    parent = _create(client, title="parent")
    task = _create(client, parent_task_id=parent["id"])
    claim(task["id"])
    r = client.post(f"/api/tasks/{task['id']}/archive")
    assert r.status_code == 409 and "Cancel" in r.json()["detail"]
    assert ran == []
    transition(task["id"], READY_FOR_REVIEW, reason="x")

    assert client.post(f"/api/tasks/{task['id']}/archive").status_code == 200
    assert ran == [task["id"]]
    assert taskboard.store.get(task["id"]).archived_at is not None  # still in the DB
    assert [t["title"] for t in client.get("/api/tasks?old=true").json()] == ["parent"]
    assert client.get(f"/api/tasks/{task['id']}").status_code == 404
    assert client.get(f"/api/tasks/{parent['id']}").json()["children"] == []
    assert client.post(f"/api/tasks/{task['id']}/comments", json={"body": "x"}).status_code == 404
    assert client.post(f"/api/tasks/{task['id']}/archive").status_code == 404


def test_archive_cancels_a_queued_task(client, monkeypatch):
    from yuki_conductor.taskboard import cleanup

    monkeypatch.setattr(cleanup, "run", lambda tid: True)
    task = _create(client)
    assert client.post(f"/api/tasks/{task['id']}/archive").status_code == 200
    stored = taskboard.store.get(task["id"])
    assert stored.status == NEEDS_INPUT and stored.archived_at is not None


def test_archive_fails_when_cleanup_fails(client, monkeypatch):
    from yuki_conductor.taskboard import cleanup

    def failed(tid):
        taskboard.store.update_fields(tid, cleanup_error="git broke")
        return False

    monkeypatch.setattr(cleanup, "run", failed)
    task = _create(client)
    transition(task["id"], NEEDS_INPUT, reason="x")
    r = client.post(f"/api/tasks/{task['id']}/archive")
    assert r.status_code == 500 and "git broke" in r.json()["detail"]
    assert taskboard.store.get(task["id"]).archived_at is None
    assert client.get(f"/api/tasks/{task['id']}").json()["cleanup_error"] == "git broke"


def test_archive_loses_to_a_requeue_during_cleanup(client, monkeypatch):
    from yuki_conductor.taskboard import cleanup

    task = _create(client)
    transition(task["id"], NEEDS_INPUT, reason="x")

    def requeued(tid):
        transition(tid, TODO, reason="new comment")
        return True

    monkeypatch.setattr(cleanup, "run", requeued)
    assert client.post(f"/api/tasks/{task['id']}/archive").status_code == 409
    assert taskboard.store.get(task["id"]).archived_at is None


def test_retry_cleanup(client, monkeypatch):
    from yuki_conductor.taskboard import cleanup

    task = _create(client)
    assert client.post(f"/api/tasks/{task['id']}/cleanup").status_code == 409
    transition(task["id"], NEEDS_INPUT, reason="x")
    transition(task["id"], "done", reason="x")
    monkeypatch.setattr(cleanup, "run", lambda tid: True)
    assert client.post(f"/api/tasks/{task['id']}/cleanup").status_code == 200
    def failed(tid):
        taskboard.store.update_fields(tid, cleanup_error="git broke")
        return False

    monkeypatch.setattr(cleanup, "run", failed)
    r = client.post(f"/api/tasks/{task['id']}/cleanup")
    assert r.status_code == 500 and "git broke" in r.json()["detail"]


def test_refresh_one_pr(client, monkeypatch):
    from yuki_conductor.taskboard import pr_watcher

    task = _create(client)
    assert client.post(f"/api/tasks/{task['id']}/pr-refresh").status_code == 409
    client.post(f"/api/tasks/{task['id']}/pr", json={"url": "https://github.com/o/r/pull/9"})
    monkeypatch.setattr(pr_watcher, "ProjectStore", FakeProjects)
    monkeypatch.setattr(pr_watcher, "pr_state", lambda url, cwd: "DRAFT")
    r = client.post(f"/api/tasks/{task['id']}/pr-refresh")
    assert r.status_code == 200 and r.json()["pr_state"] == "DRAFT"
    assert r.json()["status"] == TODO  # only Ready for Review is acted on

    def fail(url, cwd):
        raise pr_watcher.GhError("offline")

    monkeypatch.setattr(pr_watcher, "pr_state", fail)
    r = client.post(f"/api/tasks/{task['id']}/pr-refresh")
    assert r.status_code == 502 and "offline" in r.json()["detail"]


def test_task_model_roundtrip_and_edit(client):
    task = _create(client, model="opus")
    url = f"/api/tasks/{task['id']}"
    assert task["model"] == "opus"
    assert client.get(url).json()["model"] == "opus"
    assert client.patch(url, json={"model": "sonnet"}).json()["model"] == "sonnet"
    assert client.patch(url, json={"model": None}).json()["model"] is None
    client.patch(url, json={"model": "opus"})
    assert client.patch(url, json={"harness": "pi"}).json()["model"] is None


def test_draft_is_saved_but_not_picked_up_until_queued(client):
    from yuki_conductor.task_store import DRAFT
    from yuki_conductor.taskboard.harvester import Harvester

    task = _create(client, draft=True)
    assert task["status"] == DRAFT and task["status_label"] == "Draft"
    assert task["editable"]
    assert client.patch(f"/api/tasks/{task['id']}", json={"title": "Better"}).status_code == 200
    assert Harvester(run_turn=lambda _id: None).tick() == []
    assert _status(task["id"]) == DRAFT

    queued = client.post(f"/api/tasks/{task['id']}/queue").json()
    assert queued["status"] == TODO and queued["title"] == "Better"
    # Only a draft can be queued.
    assert client.post(f"/api/tasks/{task['id']}/queue").status_code == 409


def test_draft_can_be_archived(client):
    task = _create(client, draft=True)
    assert client.post(f"/api/tasks/{task['id']}/archive").status_code == 200
    assert client.get(f"/api/tasks/{task['id']}").status_code == 404


def test_dependencies(client):
    dep = _create(client, title="Build it")
    task = _create(client, title="Ship it", depends_on=[dep["id"], dep["id"]])
    assert task["depends_on"] == [dep["id"]]
    assert task["blocked_by"] == [dep["id"]]
    listed = {t["id"]: t for t in client.get("/api/tasks").json()}
    assert listed[task["id"]]["blocked_by"] == [dep["id"]]
    assert listed[dep["id"]]["blocked_by"] == []
    got = client.get(f"/api/tasks/{task['id']}").json()
    assert got["dependencies"] == [{"id": dep["id"], "title": "Build it", "status": TODO}]
    assert client.get(f"/api/tasks/{dep['id']}").json()["dependents"][0]["id"] == task["id"]

    claim(dep["id"])
    transition(dep["id"], "done", reason="test")
    assert client.get(f"/api/tasks/{task['id']}").json()["blocked_by"] == []


def test_dependency_validation(client):
    a = _create(client)
    assert client.post("/api/tasks", json={"title": "x", "project": "proj", "depends_on": [999]}).status_code == 400
    assert client.patch(f"/api/tasks/{a['id']}", json={"depends_on": [a["id"]]}).status_code == 400
    b = _create(client, depends_on=[a["id"]])
    c = _create(client, depends_on=[b["id"]])
    r = client.patch(f"/api/tasks/{a['id']}", json={"depends_on": [c["id"]]})
    assert r.status_code == 400 and "cycle" in r.json()["detail"]
    r = client.patch(f"/api/tasks/{c['id']}", json={"depends_on": [a["id"]]})
    assert r.status_code == 200 and r.json()["depends_on"] == [a["id"]]
    assert client.patch(f"/api/tasks/{c['id']}", json={"depends_on": None}).status_code == 400


PRESETS = {
    "proj": [
        {"name": "pay", "paths": ["services/pay", "libs/common"], "is_default": True},
        {"name": "web", "paths": ["apps/web"], "is_default": False},
    ],
    "other": [{"name": "docs", "paths": ["docs"], "is_default": False}],
}


@pytest.fixture
def sparse_client(client, monkeypatch):
    monkeypatch.setattr(FakeProjects, "presets", lambda self, name: PRESETS.get(name, []))
    return client


def _checkout(task):
    return task["sparse_preset"], task["sparse_paths"]


def test_create_picks_the_project_default_preset(sparse_client):
    assert _checkout(_create(sparse_client)) == ("pay", ["services/pay", "libs/common"])
    assert _checkout(_create(sparse_client, sparse_preset="web")) == ("web", ["apps/web"])
    assert _checkout(_create(sparse_client, sparse_preset=None)) == (None, [])
    assert _checkout(_create(sparse_client, project="other")) == (None, [])
    # Only a worktree can be sparse.
    assert _checkout(_create(sparse_client, use_worktree=False, sparse_preset="web")) == (None, [])
    r = sparse_client.post("/api/tasks", json={"title": "x", "project": "proj", "sparse_preset": "nope"})
    assert r.status_code == 400 and "no sparse preset 'nope'" in r.json()["detail"]


def test_preset_is_a_snapshot(sparse_client, monkeypatch):
    task = _create(sparse_client, sparse_preset="web")
    monkeypatch.setitem(PRESETS, "proj", [])
    assert _checkout(sparse_client.get(f"/api/tasks/{task['id']}").json()) == ("web", ["apps/web"])


def test_edit_changes_or_resets_the_preset(sparse_client):
    task = _create(sparse_client)
    edit = lambda **kw: sparse_client.patch(f"/api/tasks/{task['id']}", json=kw).json()  # noqa: E731
    assert _checkout(edit(sparse_preset="web")) == ("web", ["apps/web"])
    assert _checkout(edit(sparse_preset=None)) == (None, [])
    assert _checkout(edit(project="proj", title="same project")) == (None, [])
    assert _checkout(edit(project="other")) == (None, [])
    assert _checkout(edit(project="proj")) == ("pay", ["services/pay", "libs/common"])
    assert _checkout(edit(use_worktree=False)) == (None, [])
    assert _checkout(edit(use_worktree=True)) == ("pay", ["services/pay", "libs/common"])


def test_follow_up_inherits_the_parents_checkout(sparse_client):
    parent = _create(sparse_client, sparse_preset="web")
    child = _create(sparse_client, parent_task_id=parent["id"])
    assert _checkout(child) == ("web", ["apps/web"])
    assert _checkout(_create(sparse_client, parent_task_id=parent["id"], sparse_preset=None)) == (None, [])
    # In another project the parent's directories mean nothing.
    assert _checkout(_create(sparse_client, parent_task_id=parent["id"], project="other")) == (None, [])


def test_start_conversation_inherits_task_settings(client, monkeypatch, tmp_path):
    from yuki_conductor.conversation_store import ConversationStore

    monkeypatch.setattr(web_server, "conv_store", ConversationStore(db_path=tmp_path / "c.db"))
    monkeypatch.setattr(web_server, "HARNESSES", {"claude-code": object(), "pi": object()})
    task = _create(client, harness="pi", wait_for_mcp=True, skip_permissions=True)
    taskboard.store.update_fields(task["id"], model="fast")

    r = client.post(f"/api/tasks/{task['id']}/conversation")
    assert r.status_code == 201, r.text
    conv = r.json()
    assert conv["project"] == "proj" and conv["harness"] == "pi"
    assert conv["model"] == "fast"
    assert conv["wait_for_mcp"] is True and conv["skip_permissions"] is True
    assert conv["title"] is None  # the prefilled first message titles it
    assert client.get(f"/api/conversations/{conv['id']}").status_code == 200

    plain = _create(client)
    conv = client.post(f"/api/tasks/{plain['id']}/conversation").json()
    assert conv["harness"] == "claude-code" and conv["model"] is None
    assert conv["wait_for_mcp"] is False and conv["skip_permissions"] is False


def test_start_conversation_refuses_unknown_task_or_disabled_harness(client, monkeypatch):
    assert client.post("/api/tasks/999/conversation").status_code == 404
    task = _create(client, harness="pi")
    monkeypatch.setattr(web_server, "HARNESSES", {"claude-code": object()})
    r = client.post(f"/api/tasks/{task['id']}/conversation")
    assert r.status_code == 400 and "isn't enabled" in r.json()["detail"]


def test_recent_setups_are_the_last_five_distinct_combinations(client):
    for project, harness, model in [
        ("proj", "pi", None),
        ("other", "claude-code", "sonnet"),
        ("proj", "pi", None),
        ("proj", "claude-code", None),
        ("other", "claude-code", "opus"),
        ("proj", "claude-code", "opus"),
        ("other", "pi", None),
    ]:
        _create(client, project=project, harness=harness, model=model)
        time.sleep(0.002)  # strictly increasing created_at
    setups = client.get("/api/tasks/recent-setups").json()
    assert len(setups) == 5
    assert setups[0] == {"harness": "pi", "project": "other", "model": None}
    assert {"harness": "pi", "project": "proj", "model": None} in setups
    assert {"harness": "claude-code", "project": "other", "model": "sonnet"} not in setups
