"""Sparse preset validation and the default branch's directory listing."""

import subprocess

import pytest

from yuki_conductor.taskboard import sparse
from yuki_conductor.taskboard.sparse import PresetError


def test_normalize_paths():
    assert sparse.normalize_paths(["/services/pay/", r"services\pay", "./libs//common", "libs"]) == [
        "services/pay",
        "libs",
    ]
    for bad in ["", "/", "../x", "a/../b", "C:/x"]:
        with pytest.raises(PresetError):
            sparse.normalize_path(bad)


def test_validate():
    assert sparse.validate([{"name": " pay ", "paths": ["a/", "a/b"], "is_default": True}]) == [
        {"name": "pay", "paths": ["a"], "is_default": True}
    ]
    for presets, message in [
        ([{"name": "", "paths": ["a"]}], "needs a name"),
        ([{"name": "x", "paths": []}], "no directories"),
        ([{"name": "x", "paths": ["a"]}, {"name": "x", "paths": ["b"]}], "Two presets"),
        ([{"name": "x", "paths": ["a"], "is_default": True}, {"name": "y", "paths": ["b"], "is_default": True}],
         "Only one"),
    ]:
        with pytest.raises(PresetError, match=message):
            sparse.validate(presets)


def test_list_dirs_reads_the_default_branch(tmp_path):
    def git(cwd, *args):
        subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)

    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-b", "trunk", str(origin)], check=True, capture_output=True)
    repo = tmp_path / "repo"
    subprocess.run(["git", "clone", str(origin), str(repo)], check=True, capture_output=True)
    for rel in ("services/pay/a", "services/ledger/a", "libs/a"):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("x")
    git(repo, "add", "-A")
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", "x")
    git(repo, "push", "origin", "HEAD:trunk")
    git(repo, "fetch", "origin")
    (repo / "local-only").mkdir()
    assert sparse.list_dirs(str(repo)) == ["libs", "services"]
    assert sparse.list_dirs(str(repo), "services/") == ["services/ledger", "services/pay"]
    assert sparse.list_dirs(str(repo), "nope") == []
