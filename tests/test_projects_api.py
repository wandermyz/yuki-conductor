"""Tests for the /api/projects endpoints."""

from fastapi.testclient import TestClient

from yuki_conductor import web_server


def test_default_reports_the_working_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(web_server, "CLAUDE_WORKING_DIR", str(tmp_path))
    client = TestClient(web_server.create_api())
    assert client.get("/api/projects/default").json() == {"path": str(tmp_path)}


def test_patch_sets_instructions(monkeypatch, tmp_path):
    from yuki_conductor.store import ProjectStore

    monkeypatch.setattr(web_server, "project_store", ProjectStore(tmp_path / "p.db"))
    client = TestClient(web_server.create_api())
    client.post("/api/projects", json={"name": "demo", "path": str(tmp_path)})
    r = client.patch("/api/projects/demo", json={"instructions": "Use pnpm."})
    assert r.status_code == 200
    assert client.get("/api/projects").json() == [
        {"name": "demo", "path": str(tmp_path), "instructions": "Use pnpm.", "presets": []}
    ]
    assert client.patch("/api/projects/nope", json={"instructions": ""}).status_code == 404


def test_put_presets_validates_and_lists(monkeypatch, tmp_path):
    from yuki_conductor.store import ProjectStore

    monkeypatch.setattr(web_server, "project_store", ProjectStore(tmp_path / "p.db"))
    client = TestClient(web_server.create_api())
    client.post("/api/projects", json={"name": "demo", "path": str(tmp_path)})
    r = client.put(
        "/api/projects/demo/presets",
        json={"presets": [{"name": "pay", "paths": ["services/pay/", "services/pay/api"], "is_default": True}]},
    )
    assert r.status_code == 200
    expected = [{"name": "pay", "paths": ["services/pay"], "is_default": True}]
    assert r.json()["presets"] == expected
    assert client.get("/api/projects").json()[0]["presets"] == expected
    bad = client.put("/api/projects/demo/presets", json={"presets": [{"name": "x", "paths": ["../up"]}]})
    assert bad.status_code == 400
    assert client.put("/api/projects/nope/presets", json={"presets": []}).status_code == 404
    assert client.get("/api/projects/nope/dirs").status_code == 404
    assert client.get("/api/projects/demo/dirs").json()["dirs"] == []  # not a repo
