"""Thread-safe SQLite stores for sessions and model preferences."""

import json
import os
import sqlite3
import threading
import time
from pathlib import Path

from yuki_conductor.config import DB_FILE


class _SqliteKVStore:
    """Generic key-value store backed by a SQLite table."""

    def __init__(self, table: str, db_path: Path | None = None):
        self._table = table
        self._db_path = db_path or DB_FILE
        self._lock = threading.Lock()
        self._init_table()

    def _connect(self) -> sqlite3.Connection:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        return sqlite3.connect(str(self._db_path))

    def _init_table(self) -> None:
        with self._lock:
            con = self._connect()
            try:
                con.execute(
                    f"CREATE TABLE IF NOT EXISTS {self._table} "
                    "(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
                )
                con.commit()
            finally:
                con.close()

    def get(self, key: str) -> str | None:
        with self._lock:
            con = self._connect()
            try:
                row = con.execute(
                    f"SELECT value FROM {self._table} WHERE key = ?", (key,)
                ).fetchone()
                return row[0] if row else None
            finally:
                con.close()

    def set(self, key: str, value: str) -> None:
        with self._lock:
            con = self._connect()
            try:
                con.execute(
                    f"INSERT OR REPLACE INTO {self._table} (key, value) VALUES (?, ?)",
                    (key, value),
                )
                con.commit()
            finally:
                con.close()

    def clear(self, key: str) -> bool:
        """Remove ``key``. Returns True if a row was actually deleted."""
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute(
                    f"DELETE FROM {self._table} WHERE key = ?", (key,)
                )
                con.commit()
                return cur.rowcount > 0
            finally:
                con.close()


class SessionStore:
    """Maps Slack thread_ts -> (session_id, channel_id, title).

    Extended from the original KV store to include channel_id for
    constructing Slack thread URLs and title for display.
    Auto-migrates the old schema.
    """

    MAX_TITLE_LEN = 100

    def __init__(self, db_path: Path | None = None):
        self._db_path = db_path or DB_FILE
        self._lock = threading.Lock()
        self._init_table()

    def _connect(self) -> sqlite3.Connection:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        return sqlite3.connect(str(self._db_path))

    def _init_table(self) -> None:
        with self._lock:
            con = self._connect()
            try:
                con.execute(
                    "CREATE TABLE IF NOT EXISTS sessions "
                    "(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
                )
                # Auto-migrate: add columns if missing
                cols = {
                    row[1]
                    for row in con.execute("PRAGMA table_info(sessions)").fetchall()
                }
                if "channel_id" not in cols:
                    con.execute(
                        "ALTER TABLE sessions ADD COLUMN channel_id TEXT"
                    )
                if "title" not in cols:
                    con.execute(
                        "ALTER TABLE sessions ADD COLUMN title TEXT"
                    )
                if "session_type" not in cols:
                    con.execute(
                        "ALTER TABLE sessions ADD COLUMN session_type TEXT DEFAULT 'slack'"
                    )
                if "project" not in cols:
                    con.execute(
                        "ALTER TABLE sessions ADD COLUMN project TEXT"
                    )
                if "harness" not in cols:
                    con.execute(
                        "ALTER TABLE sessions ADD COLUMN harness TEXT NOT NULL "
                        "DEFAULT 'claude-code'"
                    )
                con.commit()
            finally:
                con.close()

    def get(self, key: str) -> str | None:
        """Return session_id for a thread_ts, or None."""
        with self._lock:
            con = self._connect()
            try:
                row = con.execute(
                    "SELECT value FROM sessions WHERE key = ?", (key,)
                ).fetchone()
                return row[0] if row else None
            finally:
                con.close()

    def get_channel(self, key: str) -> str | None:
        """Return the channel_id stored for a session, or None if unknown."""
        with self._lock:
            con = self._connect()
            try:
                row = con.execute(
                    "SELECT channel_id FROM sessions WHERE key = ?", (key,)
                ).fetchone()
                return row[0] if row and row[0] else None
            finally:
                con.close()

    def get_harness(self, key: str) -> str | None:
        """Return the harness a session was created with, or None if unknown."""
        with self._lock:
            con = self._connect()
            try:
                row = con.execute(
                    "SELECT harness FROM sessions WHERE key = ?", (key,)
                ).fetchone()
                return row[0] if row and row[0] else None
            finally:
                con.close()

    def get_session_type(self, key: str) -> str | None:
        """Return the session_type stored for a key, or None if unknown."""
        with self._lock:
            con = self._connect()
            try:
                row = con.execute(
                    "SELECT session_type FROM sessions WHERE key = ?", (key,)
                ).fetchone()
                return row[0] if row and row[0] else None
            finally:
                con.close()

    _SENTINEL = object()

    def set(self, key: str, value: str, channel_id: str | None = None,
            title: str | None = _SENTINEL, session_type: str = "slack",
            project: str | None = _SENTINEL, harness: str = "claude-code") -> None:
        """Store session_id (and optionally channel_id/title) for a thread_ts.

        When updating an existing row, title and project are preserved if not
        explicitly passed (avoids wiping them on thread-reply updates). The
        harness of an existing row is never changed: a session id only works
        with the harness that created it.
        """
        with self._lock:
            con = self._connect()
            try:
                existing = con.execute(
                    "SELECT title, session_type, project, harness FROM sessions WHERE key = ?",
                    (key,),
                ).fetchone()
                if existing:
                    harness = existing[3]
                if title is self._SENTINEL:
                    title = existing[0] if existing else None
                if title and len(title) > self.MAX_TITLE_LEN:
                    title = title[:self.MAX_TITLE_LEN - 1] + "\u2026"
                if project is self._SENTINEL:
                    project = existing[2] if existing else None
                con.execute(
                    "INSERT OR REPLACE INTO sessions "
                    "(key, value, channel_id, title, session_type, project, harness) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (key, value, channel_id, title, session_type, project, harness),
                )
                con.commit()
            finally:
                con.close()

    def set_title(self, key: str, title: str) -> bool:
        """Update just the title for an existing session. Returns True if found."""
        if len(title) > self.MAX_TITLE_LEN:
            title = title[:self.MAX_TITLE_LEN - 1] + "\u2026"
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute(
                    "UPDATE sessions SET title = ? WHERE key = ?",
                    (title, key),
                )
                con.commit()
                return cur.rowcount > 0
            finally:
                con.close()

    def list_all(self) -> list[dict]:
        """Return all sessions as dicts."""
        with self._lock:
            con = self._connect()
            try:
                rows = con.execute(
                    "SELECT key, value, channel_id, title, session_type, project "
                    "FROM sessions ORDER BY key DESC"
                ).fetchall()
                return [
                    {
                        "thread_ts": row[0],
                        "session_id": row[1],
                        "channel_id": row[2],
                        "title": row[3],
                        "session_type": row[4] or "slack",
                        "project": row[5],
                    }
                    for row in rows
                ]
            finally:
                con.close()

    def create_zellij_session(self, zellij_session_name: str, title: str,
                              project: str) -> str:
        """Create a Zellij session entry. Returns the key."""
        key = f"zellij:{zellij_session_name}"
        self.set(key, zellij_session_name, session_type="zellij",
                 project=project, title=title)
        return key

    def delete_session(self, key: str) -> bool:
        """Delete a session by key. Returns True if found."""
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute("DELETE FROM sessions WHERE key = ?", (key,))
                con.commit()
                return cur.rowcount > 0
            finally:
                con.close()

    def stats(self) -> dict:
        """Return usage statistics from the sessions table."""
        now = time.time()
        day7 = now - 7 * 86400
        day30 = now - 30 * 86400

        with self._lock:
            con = self._connect()
            try:
                total = con.execute(
                    "SELECT COUNT(*) FROM sessions"
                ).fetchone()[0]
                # thread_ts is a Slack timestamp (epoch.seq), so we can compare directly
                last_7 = con.execute(
                    "SELECT COUNT(*) FROM sessions WHERE CAST(key AS REAL) >= ?",
                    (day7,),
                ).fetchone()[0]
                last_30 = con.execute(
                    "SELECT COUNT(*) FROM sessions WHERE CAST(key AS REAL) >= ?",
                    (day30,),
                ).fetchone()[0]
                # Per-channel breakdown (last 30 days)
                per_channel = con.execute(
                    "SELECT channel_id, COUNT(*) FROM sessions "
                    "WHERE CAST(key AS REAL) >= ? AND channel_id IS NOT NULL "
                    "GROUP BY channel_id ORDER BY COUNT(*) DESC",
                    (day30,),
                ).fetchall()
                return {
                    "total": total,
                    "last_7_days": last_7,
                    "last_30_days": last_30,
                    "per_channel_30d": per_channel,
                }
            finally:
                con.close()


class CronRunStore:
    """Run history for cron tasks: one row per firing, keyed by task name.

    Rows are inserted when a run starts (so an in-flight run is visible in the
    UI) and updated when it finishes. History is capped per task by
    ``MAX_RUNS_PER_TASK``; older rows are pruned on every insert.
    """

    MAX_RUNS_PER_TASK = 30

    def __init__(self, db_path: Path | None = None):
        self._db_path = db_path or DB_FILE
        self._lock = threading.Lock()
        self._init_table()

    def _connect(self) -> sqlite3.Connection:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        return sqlite3.connect(str(self._db_path))

    def _init_table(self) -> None:
        with self._lock:
            con = self._connect()
            try:
                con.execute(
                    "CREATE TABLE IF NOT EXISTS cron_runs ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "task_name TEXT NOT NULL, "
                    "trigger TEXT NOT NULL DEFAULT 'schedule', "
                    "status TEXT NOT NULL, "
                    "started_at REAL NOT NULL, "
                    "finished_at REAL, "
                    "response TEXT, "
                    "error TEXT, "
                    "notified INTEGER NOT NULL DEFAULT 0, "
                    "session_id TEXT, "
                    "conversation_id TEXT)"
                )
                con.execute(
                    "CREATE INDEX IF NOT EXISTS idx_cron_runs_task "
                    "ON cron_runs (task_name, started_at DESC)"
                )
                con.commit()
            finally:
                con.close()

    def start_run(self, task_name: str, trigger: str = "schedule") -> int:
        """Record a run that has just begun. Returns its row id."""
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute(
                    "INSERT INTO cron_runs (task_name, trigger, status, started_at) "
                    "VALUES (?, ?, 'running', ?)",
                    (task_name, trigger, time.time()),
                )
                run_id = cur.lastrowid
                # Prune anything past the retention window for this task.
                con.execute(
                    "DELETE FROM cron_runs WHERE task_name = ? AND id NOT IN "
                    "(SELECT id FROM cron_runs WHERE task_name = ? "
                    " ORDER BY started_at DESC, id DESC LIMIT ?)",
                    (task_name, task_name, self.MAX_RUNS_PER_TASK),
                )
                con.commit()
                return run_id
            finally:
                con.close()

    def finish_run(
        self,
        run_id: int,
        status: str,
        response: str | None = None,
        error: str | None = None,
        notified: bool = False,
        session_id: str | None = None,
        conversation_id: str | None = None,
    ) -> None:
        """Mark a run finished. ``status`` is 'success' or 'error'."""
        with self._lock:
            con = self._connect()
            try:
                con.execute(
                    "UPDATE cron_runs SET status = ?, finished_at = ?, response = ?, "
                    "error = ?, notified = ?, session_id = ?, conversation_id = ? "
                    "WHERE id = ?",
                    (
                        status,
                        time.time(),
                        response,
                        error,
                        1 if notified else 0,
                        session_id,
                        conversation_id,
                        run_id,
                    ),
                )
                con.commit()
            finally:
                con.close()

    def list_runs(self, task_name: str, limit: int = MAX_RUNS_PER_TASK) -> list[dict]:
        """Most recent runs for a task, newest first."""
        with self._lock:
            con = self._connect()
            try:
                rows = con.execute(
                    "SELECT id, task_name, trigger, status, started_at, finished_at, "
                    "response, error, notified, session_id, conversation_id "
                    "FROM cron_runs WHERE task_name = ? "
                    "ORDER BY started_at DESC, id DESC LIMIT ?",
                    (task_name, limit),
                ).fetchall()
                return [
                    {
                        "id": r[0],
                        "task_name": r[1],
                        "trigger": r[2],
                        "status": r[3],
                        "started_at": r[4],
                        "finished_at": r[5],
                        "response": r[6],
                        "error": r[7],
                        "notified": bool(r[8]),
                        "session_id": r[9],
                        "conversation_id": r[10],
                    }
                    for r in rows
                ]
            finally:
                con.close()

    def last_run(self, task_name: str) -> dict | None:
        runs = self.list_runs(task_name, limit=1)
        return runs[0] if runs else None

    def failure_streak(self, task_name: str, exclude_id: int | None = None) -> int:
        """Consecutive failed runs, newest first, ignoring runs still in flight
        and ``exclude_id``.

        Bounded by the retention window, so a streak never reads past
        ``MAX_RUNS_PER_TASK``.
        """
        streak = 0
        for run in self.list_runs(task_name):
            if run["status"] == "running" or run["id"] == exclude_id:
                continue
            if run["status"] != "error":
                break
            streak += 1
        return streak

    def is_running(self, task_name: str) -> bool:
        return any(r["status"] == "running" for r in self.list_runs(task_name, limit=5))

    def task_names(self) -> list[str]:
        """Every task name that has run history, most recently run first."""
        with self._lock:
            con = self._connect()
            try:
                rows = con.execute(
                    "SELECT task_name FROM cron_runs "
                    "GROUP BY task_name ORDER BY MAX(started_at) DESC"
                ).fetchall()
                return [r[0] for r in rows]
            finally:
                con.close()


class ModelStore(_SqliteKVStore):
    """Maps a Slack channel or automation thread + harness -> model alias ID.

    Keyed `<channel>:<harness>`, since a model id only means something to
    the harness that runs it: pinning `astra` on Codex leaves the channel's
    Claude pin alone.
    """

    def __init__(self, db_path: Path | None = None):
        super().__init__("models", db_path)

    @staticmethod
    def key(channel: str, harness: str) -> str:
        return f"{channel}:{harness}"

    def list_all(self) -> list[tuple[str, str]]:
        """Return all (`<channel>:<harness>`, model) pairs."""
        with self._lock:
            con = self._connect()
            try:
                return con.execute(
                    f"SELECT key, value FROM {self._table}"
                ).fetchall()
            finally:
                con.close()


class HarnessStore(_SqliteKVStore):
    """Maps Slack channel_id -> harness for *new* threads in that channel.

    Set by `/<prefix>-harness`. A thread keeps the harness it started with, so
    changing this never moves an existing thread.
    """

    def __init__(self, db_path: Path | None = None):
        super().__init__("channel_harnesses", db_path)


def _norm_path(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _contains(parent: str, child: str) -> bool:
    try:
        return os.path.commonpath([parent, child]) == parent
    except ValueError:  # different drives
        return False


class ProjectStore:
    """Stores projects: name -> local directory path, plus their instructions
    and sparse checkout presets.

    A project's ``instructions`` are appended after the system prompt of every
    agent run whose working directory is inside the project (see
    ``skills._project_section``). Its ``presets`` are named sets of directories
    a worktree task may be limited to (``taskboard.worktree``): each is
    ``{"name", "paths", "is_default"}``, at most one the default.
    """

    def __init__(self, db_path: Path | None = None):
        self._db_path = db_path or DB_FILE
        self._lock = threading.Lock()
        self._init_table()

    def _connect(self) -> sqlite3.Connection:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        return sqlite3.connect(str(self._db_path))

    def _init_table(self) -> None:
        with self._lock:
            con = self._connect()
            try:
                con.execute(
                    "CREATE TABLE IF NOT EXISTS projects "
                    "(name TEXT PRIMARY KEY, path TEXT NOT NULL, "
                    "sort_order INTEGER NOT NULL DEFAULT 0, "
                    "instructions TEXT NOT NULL DEFAULT '')"
                )
                # Migrate: add sort_order if missing
                cols = [
                    r[1]
                    for r in con.execute("PRAGMA table_info(projects)").fetchall()
                ]
                if "sort_order" not in cols:
                    con.execute(
                        "ALTER TABLE projects ADD COLUMN "
                        "sort_order INTEGER NOT NULL DEFAULT 0"
                    )
                if "instructions" not in cols:
                    con.execute(
                        "ALTER TABLE projects ADD COLUMN "
                        "instructions TEXT NOT NULL DEFAULT ''"
                    )
                con.execute(
                    "CREATE TABLE IF NOT EXISTS sparse_presets ("
                    "project TEXT NOT NULL, "
                    "name TEXT NOT NULL, "
                    "paths TEXT NOT NULL, "
                    "is_default INTEGER NOT NULL DEFAULT 0, "
                    "sort_order INTEGER NOT NULL DEFAULT 0, "
                    "PRIMARY KEY (project, name))"
                )
                con.commit()
            finally:
                con.close()

    def list_all(self) -> list[dict]:
        with self._lock:
            con = self._connect()
            try:
                rows = con.execute(
                    "SELECT name, path, instructions FROM projects "
                    "ORDER BY sort_order, name"
                ).fetchall()
                presets = _presets_by_project(con)
            finally:
                con.close()
        return [
            {"name": r[0], "path": r[1], "instructions": r[2], "presets": presets.get(r[0], [])}
            for r in rows
        ]

    def presets(self, name: str) -> list[dict]:
        """The project's sparse presets, in order."""
        with self._lock:
            con = self._connect()
            try:
                return _presets_by_project(con, name).get(name, [])
            finally:
                con.close()

    def set_presets(self, name: str, presets: list[dict]) -> bool:
        """Replace the project's whole preset list. Returns False for an
        unknown project. The caller validates; this keeps at most one default
        (the first one marked)."""
        with self._lock:
            con = self._connect()
            try:
                if not con.execute("SELECT 1 FROM projects WHERE name = ?", (name,)).fetchone():
                    return False
                con.execute("DELETE FROM sparse_presets WHERE project = ?", (name,))
                seen_default = False
                for i, p in enumerate(presets):
                    is_default = bool(p.get("is_default")) and not seen_default
                    seen_default = seen_default or is_default
                    con.execute(
                        "INSERT INTO sparse_presets (project, name, paths, is_default, sort_order) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (name, p["name"], json.dumps(p["paths"]), int(is_default), i),
                    )
                con.commit()
                return True
            finally:
                con.close()

    def add(self, name: str, path: str) -> None:
        with self._lock:
            con = self._connect()
            try:
                # New projects go to the top: sort_order before the current min
                row = con.execute(
                    "SELECT COALESCE(MIN(sort_order), 1) - 1 FROM projects"
                ).fetchone()
                next_order = row[0] if row else 0
                # Re-adding a name moves it to the top with the new path, and
                # keeps its instructions.
                con.execute(
                    "INSERT INTO projects (name, path, sort_order) VALUES (?, ?, ?) "
                    "ON CONFLICT(name) DO UPDATE SET "
                    "path = excluded.path, sort_order = excluded.sort_order",
                    (name, path, next_order),
                )
                con.commit()
            finally:
                con.close()

    def reorder(self, names: list[str]) -> None:
        """Set sort_order based on the given list of project names."""
        with self._lock:
            con = self._connect()
            try:
                for i, name in enumerate(names):
                    con.execute(
                        "UPDATE projects SET sort_order = ? WHERE name = ?",
                        (i, name),
                    )
                con.commit()
            finally:
                con.close()

    def remove(self, name: str) -> bool:
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute("DELETE FROM projects WHERE name = ?", (name,))
                con.execute("DELETE FROM sparse_presets WHERE project = ?", (name,))
                con.commit()
                return cur.rowcount > 0
            finally:
                con.close()

    def set_instructions(self, name: str, instructions: str) -> bool:
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute(
                    "UPDATE projects SET instructions = ? WHERE name = ?",
                    (instructions, name),
                )
                con.commit()
                return cur.rowcount > 0
            finally:
                con.close()

    def for_cwd(self, cwd: str) -> dict | None:
        """The project a run in `cwd` belongs to: the innermost one containing it.

        Containment rather than equality, so a task's worktree under
        ``<repo>/.claude/worktrees/`` still belongs to the repo's project.
        """
        target = _norm_path(cwd)
        best: dict | None = None
        for project in self.list_all():
            path = _norm_path(project["path"])
            if _contains(path, target) and (
                best is None or len(path) > len(_norm_path(best["path"]))
            ):
                best = project
        return best

    def get_path(self, name: str) -> str | None:
        with self._lock:
            con = self._connect()
            try:
                row = con.execute(
                    "SELECT path FROM projects WHERE name = ?", (name,)
                ).fetchone()
                return row[0] if row else None
            finally:
                con.close()


def _presets_by_project(con: sqlite3.Connection, project: str | None = None) -> dict[str, list[dict]]:
    sql = "SELECT project, name, paths, is_default FROM sparse_presets"
    params: tuple = ()
    if project is not None:
        sql += " WHERE project = ?"
        params = (project,)
    out: dict[str, list[dict]] = {}
    for proj, name, paths, is_default in con.execute(sql + " ORDER BY sort_order, name", params):
        out.setdefault(proj, []).append(
            {"name": name, "paths": json.loads(paths), "is_default": bool(is_default)}
        )
    return out


# `/<prefix>-model default` clears the pin for the channel's current harness.
DEFAULT_MODEL_ARG = "default"
