"""Sparse checkout presets: named sets of directories a worktree task can be
limited to (cone mode), saved per project in `ProjectStore`.

A task stores a snapshot of the preset it was saved with (`sparse_preset`,
`sparse_paths`); `worktree._create` builds the checkout from the snapshot.
"""

import subprocess

# Always checked out in a sparse worktree, on top of the preset: project
# skills, Codex skills and CI config. Files at the repo root come with cone
# mode anyway.
ALWAYS_SPARSE = (".claude", ".agents", ".github")


class PresetError(ValueError):
    pass


def normalize_path(raw: str) -> str:
    """A repo-relative directory as cone mode wants it: forward slashes, no
    leading or trailing slash, no `.` or `..` parts."""
    parts = [p for p in raw.strip().replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts:
        raise PresetError(f"Not a directory: {raw!r}")
    if ".." in parts or ":" in parts[0]:
        raise PresetError(f"Must be a directory inside the repo: {raw!r}")
    return "/".join(parts)


def normalize_paths(raw: list[str]) -> list[str]:
    """Normalized, deduplicated, and without any path that another one listed
    already contains (cone mode includes everything under a directory)."""
    paths = list(dict.fromkeys(normalize_path(p) for p in raw))
    return [
        p for p in paths if not any(o != p and p.startswith(o + "/") for o in paths)
    ]


def validate(presets: list[dict]) -> list[dict]:
    """A project's full preset list, cleaned up, or PresetError."""
    out: list[dict] = []
    names: set[str] = set()
    defaults = 0
    for preset in presets:
        name = str(preset.get("name", "")).strip()
        if not name:
            raise PresetError("A preset needs a name")
        if name in names:
            raise PresetError(f"Two presets are named {name!r}")
        names.add(name)
        paths = normalize_paths(list(preset.get("paths") or []))
        if not paths:
            raise PresetError(f"Preset {name!r} lists no directories")
        is_default = bool(preset.get("is_default"))
        defaults += is_default
        out.append({"name": name, "paths": paths, "is_default": is_default})
    if defaults > 1:
        raise PresetError("Only one preset can be the default")
    return out


def find(presets: list[dict], name: str) -> dict | None:
    return next((p for p in presets if p["name"] == name), None)


def default(presets: list[dict]) -> dict | None:
    return next((p for p in presets if p["is_default"]), None)


def list_dirs(repo: str, prefix: str = "") -> list[str]:
    """The directories directly under `prefix` on `origin/<default>`, as
    repo-relative paths. Reads the default branch rather than the working
    tree, which may itself be sparse or behind. Empty when `prefix` isn't a
    directory there (or the repo has no such branch)."""
    from yuki_conductor.taskboard.worktree import default_branch

    prefix = normalize_path(prefix) if prefix.strip("/ ") else ""
    tree = f"origin/{default_branch(repo)}:{prefix}"
    proc = subprocess.run(
        ["git", "-C", repo, "ls-tree", "-d", "--name-only", tree],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if proc.returncode != 0:
        return []
    base = f"{prefix}/" if prefix else ""
    return [base + line for line in proc.stdout.splitlines() if line]
