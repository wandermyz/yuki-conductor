"""SQLite storage for the taskboard: tasks and their comment timelines.

Status changes go through `taskboard.transitions`, never `set_status`
directly, so every change leaves a system comment and reaches its listeners.
"""

import json
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from yuki_conductor.config import DB_FILE
from yuki_conductor.conversation_store import (
    FTS_TOKENIZE,
    SNIPPET_MARK,
    SNIPPET_TOKENS,
    begin_index_rebuild,
    cjk_split,
    cjk_unsplit,
    fts_query,
)
from yuki_conductor.store import _SqliteKVStore

DRAFT = "draft"
TODO = "todo"
WAITING = "waiting"
IN_PROGRESS = "in_progress"
NEEDS_INPUT = "needs_input"
READY_FOR_REVIEW = "ready_for_review"
DONE = "done"
STATUSES = (DRAFT, TODO, WAITING, IN_PROGRESS, NEEDS_INPUT, READY_FOR_REVIEW, DONE)

STATUS_LABELS = {
    DRAFT: "Draft",
    TODO: "To Do",
    WAITING: "Waiting",
    IN_PROGRESS: "In Progress",
    NEEDS_INPUT: "Needs Input",
    READY_FOR_REVIEW: "Ready for Review",
    DONE: "Done",
}

# A task nobody has picked up yet can be edited in these.
EDITABLE_STATUSES = (DRAFT, TODO, WAITING)
# A dependency in one of these no longer holds back the tasks that wait on it.
DEPENDENCY_MET = (READY_FOR_REVIEW, DONE)

COMMENT_AUTHORS = ("user", "agent", "system", "github")

# A task's PR as GitHub last showed it (`pr_watcher.pr_state`).
PR_STATES = ("OPEN", "DRAFT", "MERGED", "CLOSED")

# Done tasks older than this are hidden from the default list.
HIDE_DONE_AFTER_SECONDS = 30 * 24 * 3600

_TASK_COLUMNS = (
    "id", "title", "body", "attachments", "project", "harness", "model", "use_worktree",
    "status", "sort_order", "session_id", "worktree_path", "branch", "pr_url",
    "pr_state", "pr_checked_at", "asked_input", "done_requested", "parent_task_id",
    "cleanup_error", "created_at", "updated_at", "started_at", "done_at", "archived_at",
    "wait_for_mcp", "skip_permissions", "heartbeat_return_status", "depends_on",
    "sparse_preset", "sparse_paths",
)
_COMMENT_COLUMNS = (
    "id", "task_id", "author", "body", "quote_comment_id", "attachments",
    "delivered", "external_url", "external_author", "created_at",
)

# Columns `update_fields` may write. Status, ordering and timestamps have
# dedicated methods so their invariants live in one place.
_UPDATABLE = frozenset({
    "title", "body", "attachments", "project", "harness", "model", "use_worktree",
    "session_id", "worktree_path", "branch", "pr_url", "pr_state", "pr_checked_at",
    "asked_input", "done_requested", "cleanup_error",
    "wait_for_mcp", "skip_permissions", "depends_on", "sparse_preset", "sparse_paths",
})


@dataclass
class Task:
    id: int
    title: str
    body: str
    attachments: list[str]
    project: str
    harness: str
    model: str | None
    use_worktree: bool
    status: str
    sort_order: float
    session_id: str | None
    worktree_path: str | None
    branch: str | None
    pr_url: str | None
    pr_state: str | None
    pr_checked_at: float | None
    asked_input: bool
    done_requested: bool  # the agent ran `task done` this turn
    parent_task_id: int | None
    cleanup_error: str | None
    created_at: float
    updated_at: float
    started_at: float | None
    done_at: float | None
    archived_at: float | None  # set: hidden from the board, only reachable via SQL
    wait_for_mcp: bool = False
    skip_permissions: bool = False
    # Set while a heartbeat tick runs (In Progress): where a quiet tick
    # returns the task. Cleared by any other status change.
    heartbeat_return_status: str | None = None
    # Tasks that must reach Ready for Review or Done before this one is first picked up.
    depends_on: list[int] = field(default_factory=list)
    # The sparse checkout the worktree is limited to: the preset's name, for
    # display, and a snapshot of its paths taken when the task was saved, so
    # later edits to the preset never change it. None / []: full checkout.
    sparse_preset: str | None = None
    sparse_paths: list[str] = field(default_factory=list)

    @property
    def editable(self) -> bool:
        """Only a task nobody has picked up yet may be edited."""
        return self.status in EDITABLE_STATUSES and self.started_at is None

    @property
    def waits_on_dependencies(self) -> bool:
        """In Waiting because its dependencies hold back its first pickup. A
        task that has run waits on its heartbeat instead (see `blocked_by`:
        only a task never picked up waits on dependencies)."""
        return self.status == WAITING and self.started_at is None



@dataclass
class TaskComment:
    id: int
    task_id: int
    author: str
    body: str
    quote_comment_id: int | None
    attachments: list[str] = field(default_factory=list)
    delivered: bool = False
    external_url: str | None = None
    external_author: str | None = None
    created_at: float = 0.0


@dataclass
class TaskSearchHit:
    task_id: int
    title: str
    status: str
    comment_id: int | None  # None: the match is in the title or description
    snippet: str
    score: float


def _task(row: tuple) -> Task:
    d = dict(zip(_TASK_COLUMNS, row, strict=True))
    d["attachments"] = json.loads(d["attachments"])
    d["depends_on"] = json.loads(d["depends_on"])
    d["sparse_paths"] = json.loads(d["sparse_paths"])
    d["use_worktree"] = bool(d["use_worktree"])
    d["asked_input"] = bool(d["asked_input"])
    d["done_requested"] = bool(d["done_requested"])
    d["wait_for_mcp"] = bool(d["wait_for_mcp"])
    d["skip_permissions"] = bool(d["skip_permissions"])
    return Task(**d)


def _comment(row: tuple) -> TaskComment:
    d = dict(zip(_COMMENT_COLUMNS, row, strict=True))
    d["attachments"] = json.loads(d["attachments"])
    d["delivered"] = bool(d["delivered"])
    return TaskComment(**d)


class TaskStore:
    """Tasks and comments in the workspace DB.

    `sort_order` is REAL so a task can be put before the first or after the
    last without renumbering anything else.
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
                    "CREATE TABLE IF NOT EXISTS tasks ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "title TEXT NOT NULL, "
                    "body TEXT NOT NULL DEFAULT '', "
                    "attachments TEXT NOT NULL DEFAULT '[]', "
                    "project TEXT NOT NULL, "
                    "harness TEXT NOT NULL, "
                    "model TEXT, "
                    "use_worktree INTEGER NOT NULL, "
                    "status TEXT NOT NULL, "
                    "sort_order REAL NOT NULL, "
                    "session_id TEXT, "
                    "worktree_path TEXT, "
                    "branch TEXT, "
                    "pr_url TEXT, "
                    "pr_state TEXT, "
                    "pr_checked_at REAL, "
                    "asked_input INTEGER NOT NULL DEFAULT 0, "
                    "done_requested INTEGER NOT NULL DEFAULT 0, "
                    "parent_task_id INTEGER REFERENCES tasks(id), "
                    "cleanup_error TEXT, "
                    "created_at REAL NOT NULL, "
                    "updated_at REAL NOT NULL, "
                    "started_at REAL, "
                    "done_at REAL, "
                    "archived_at REAL, "
                    "wait_for_mcp INTEGER NOT NULL DEFAULT 0, "
                    "skip_permissions INTEGER NOT NULL DEFAULT 0, "
                    "heartbeat_return_status TEXT, "
                    "depends_on TEXT NOT NULL DEFAULT '[]', "
                    "sparse_preset TEXT, "
                    "sparse_paths TEXT NOT NULL DEFAULT '[]')"
                )
                columns = {row[1] for row in con.execute("PRAGMA table_info(tasks)")}
                if "sparse_preset" not in columns:
                    con.execute("ALTER TABLE tasks ADD COLUMN sparse_preset TEXT")
                    con.execute(
                        "ALTER TABLE tasks ADD COLUMN sparse_paths TEXT NOT NULL DEFAULT '[]'"
                    )
                if "depends_on" not in columns:
                    con.execute("ALTER TABLE tasks ADD COLUMN depends_on TEXT NOT NULL DEFAULT '[]'")
                if "heartbeat_return_status" not in columns:
                    con.execute("ALTER TABLE tasks ADD COLUMN heartbeat_return_status TEXT")
                for flag in ("wait_for_mcp", "skip_permissions"):
                    if flag not in columns:
                        con.execute(
                            f"ALTER TABLE tasks ADD COLUMN {flag} INTEGER NOT NULL DEFAULT 0"
                        )
                if "model" not in columns:
                    con.execute("ALTER TABLE tasks ADD COLUMN model TEXT")
                if "archived_at" not in columns:
                    con.execute("ALTER TABLE tasks ADD COLUMN archived_at REAL")
                if "done_requested" not in columns:
                    con.execute(
                        "ALTER TABLE tasks ADD COLUMN done_requested INTEGER NOT NULL DEFAULT 0"
                    )
                if "pr_state" not in columns:
                    con.execute("ALTER TABLE tasks ADD COLUMN pr_state TEXT")
                    # The PR watcher's Done moves say how a PR ended.
                    for state, reason in (("MERGED", "PR merged"), ("CLOSED", "PR closed%")):
                        con.execute(
                            "UPDATE tasks SET pr_state = ? WHERE pr_url IS NOT NULL AND id IN "
                            "(SELECT task_id FROM task_comments WHERE author = 'system' "
                            "AND body LIKE ?)",
                            (state, f"%→ Done: {reason}"),
                        )
                con.execute(
                    "CREATE TABLE IF NOT EXISTS task_comments ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "task_id INTEGER NOT NULL REFERENCES tasks(id), "
                    "author TEXT NOT NULL, "
                    "body TEXT NOT NULL, "
                    "quote_comment_id INTEGER, "
                    "attachments TEXT NOT NULL DEFAULT '[]', "
                    "delivered INTEGER NOT NULL DEFAULT 0, "
                    "external_url TEXT, "
                    "external_author TEXT, "
                    "created_at REAL NOT NULL)"
                )
                con.execute(
                    "CREATE INDEX IF NOT EXISTS idx_task_comments_task "
                    "ON task_comments (task_id, id)"
                )
                _init_search_index(con)
                con.commit()
            finally:
                con.close()

    # -- tasks -------------------------------------------------------------

    def create(
        self,
        title: str,
        project: str,
        harness: str,
        use_worktree: bool,
        body: str = "",
        attachments: list[str] | None = None,
        parent_task_id: int | None = None,
        model: str | None = None,
        wait_for_mcp: bool = False,
        skip_permissions: bool = False,
        draft: bool = False,
        depends_on: list[int] | None = None,
        sparse_preset: str | None = None,
        sparse_paths: list[str] | None = None,
    ) -> Task:
        """Add a task at the end of the To Do queue, or as a draft, which
        nothing picks up until it's queued."""
        now = time.time()
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute(
                    "INSERT INTO tasks (title, body, attachments, project, harness, model, "
                    "use_worktree, status, sort_order, parent_task_id, created_at, "
                    "updated_at, wait_for_mcp, skip_permissions, depends_on, sparse_preset, "
                    "sparse_paths) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, "
                    "(SELECT COALESCE(MAX(sort_order), 0) + 1 FROM tasks), ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        title, body, json.dumps(attachments or []), project, harness, model,
                        int(use_worktree), DRAFT if draft else TODO, parent_task_id, now, now,
                        int(wait_for_mcp), int(skip_permissions), json.dumps(depends_on or []),
                        sparse_preset, json.dumps(sparse_paths or []),
                    ),
                )
                task_id = cur.lastrowid
                _index_task(con, task_id)
                con.commit()
            finally:
                con.close()
        return self.get(task_id)

    def get(self, task_id: int) -> Task | None:
        """The task by id, archived or not."""
        with self._lock:
            con = self._connect()
            try:
                row = con.execute(
                    f"SELECT {', '.join(_TASK_COLUMNS)} FROM tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
            finally:
                con.close()
        return _task(row) if row else None

    def list_tasks(self, include_old: bool = False) -> list[Task]:
        """Every unarchived task in queue order. Done tasks past the cutoff
        are left out unless `include_old`."""
        sql = f"SELECT {', '.join(_TASK_COLUMNS)} FROM tasks WHERE archived_at IS NULL"
        params: tuple = ()
        if not include_old:
            sql += " AND NOT (status = ? AND done_at < ?)"
            params = (DONE, time.time() - HIDE_DONE_AFTER_SECONDS)
        sql += " ORDER BY sort_order, id"
        with self._lock:
            con = self._connect()
            try:
                rows = con.execute(sql, params).fetchall()
            finally:
                con.close()
        return [_task(r) for r in rows]

    def list_status(self, status: str) -> list[Task]:
        """Unarchived tasks in one status, in queue order."""
        with self._lock:
            con = self._connect()
            try:
                rows = con.execute(
                    f"SELECT {', '.join(_TASK_COLUMNS)} FROM tasks WHERE status = ? "
                    "AND archived_at IS NULL ORDER BY sort_order, id",
                    (status,),
                ).fetchall()
            finally:
                con.close()
        return [_task(r) for r in rows]

    def children(self, task_id: int) -> list[Task]:
        with self._lock:
            con = self._connect()
            try:
                rows = con.execute(
                    f"SELECT {', '.join(_TASK_COLUMNS)} FROM tasks "
                    "WHERE parent_task_id = ? AND archived_at IS NULL ORDER BY id",
                    (task_id,),
                ).fetchall()
            finally:
                con.close()
        return [_task(r) for r in rows]

    def blocked_by(self) -> dict[int, list[int]]:
        """Every task that may not start yet, with the dependencies it waits on.

        Only a task that was never picked up waits: once it has run, a
        dependency reopened later doesn't hold back its follow-up turns. A
        dependency holds it back until it's Ready for Review or Done
        (`DEPENDENCY_MET`): its work is up for review, which is enough for the
        next task to build on. An archived (or missing) one no longer counts.
        """
        with self._lock:
            con = self._connect()
            try:
                rows = con.execute(
                    "SELECT t.id, dep.id FROM tasks t, json_each(t.depends_on) d "
                    "JOIN tasks dep ON dep.id = d.value "
                    "WHERE t.started_at IS NULL AND t.archived_at IS NULL "
                    "AND dep.status NOT IN (?, ?) AND dep.archived_at IS NULL "
                    "ORDER BY t.id, dep.id",
                    DEPENDENCY_MET,
                ).fetchall()
            finally:
                con.close()
        blocked: dict[int, list[int]] = {}
        for task_id, dep_id in rows:
            blocked.setdefault(task_id, []).append(dep_id)
        return blocked

    def dependents(self, task_id: int) -> list[Task]:
        """Unarchived tasks that depend on this one."""
        with self._lock:
            con = self._connect()
            try:
                rows = con.execute(
                    f"SELECT {', '.join('t.' + c for c in _TASK_COLUMNS)} FROM tasks t "
                    "WHERE t.archived_at IS NULL AND EXISTS "
                    "(SELECT 1 FROM json_each(t.depends_on) d WHERE d.value = ?) ORDER BY t.id",
                    (task_id,),
                ).fetchall()
            finally:
                con.close()
        return [_task(r) for r in rows]

    def update_fields(self, task_id: int, **fields) -> Task | None:
        """Write any of the `_UPDATABLE` columns and bump `updated_at`."""
        unknown = set(fields) - _UPDATABLE
        if unknown:
            raise ValueError(f"Not updatable: {', '.join(sorted(unknown))}")
        for column in ("attachments", "depends_on", "sparse_paths"):
            if column in fields:
                fields[column] = json.dumps(fields[column])
        for flag in ("use_worktree", "asked_input", "done_requested", "wait_for_mcp", "skip_permissions"):
            if flag in fields:
                fields[flag] = int(fields[flag])
        fields["updated_at"] = time.time()
        assignments = ", ".join(f"{k} = ?" for k in fields)
        with self._lock:
            con = self._connect()
            try:
                con.execute(
                    f"UPDATE tasks SET {assignments} WHERE id = ?",
                    (*fields.values(), task_id),
                )
                if fields.keys() & {"title", "body"}:
                    _index_task(con, task_id)
                con.commit()
            finally:
                con.close()
        return self.get(task_id)

    def edit_if_untouched(self, task_id: int, **fields) -> bool:
        """Like `update_fields`, but only while the task is a draft, To Do or
        Waiting and has never been picked up, checked in the same statement so a pickup can't slip
        in between. Returns whether the edit happened."""
        unknown = set(fields) - _UPDATABLE
        if unknown:
            raise ValueError(f"Not updatable: {', '.join(sorted(unknown))}")
        for column in ("attachments", "depends_on", "sparse_paths"):
            if column in fields:
                fields[column] = json.dumps(fields[column])
        for flag in ("use_worktree", "wait_for_mcp", "skip_permissions"):
            if flag in fields:
                fields[flag] = int(fields[flag])
        fields["updated_at"] = time.time()
        assignments = ", ".join(f"{k} = ?" for k in fields)
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute(
                    f"UPDATE tasks SET {assignments} WHERE id = ? AND status IN (?, ?, ?) "
                    "AND started_at IS NULL",
                    (*fields.values(), task_id, *EDITABLE_STATUSES),
                )
                if cur.rowcount == 1 and fields.keys() & {"title", "body"}:
                    _index_task(con, task_id)
                con.commit()
                return cur.rowcount == 1
            finally:
                con.close()

    def claim(self, task_id: int) -> bool:
        """Move a To Do task to In Progress, atomically.

        Returns False if the task is no longer To Do (cancelled, claimed or
        archived in the meantime), so pickup can't race a cancel.
        """
        now = time.time()
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute(
                    "UPDATE tasks SET status = ?, started_at = COALESCE(started_at, ?), "
                    "updated_at = ? WHERE id = ? AND status = ? AND archived_at IS NULL",
                    (IN_PROGRESS, now, now, task_id, TODO),
                )
                con.commit()
                return cur.rowcount == 1
            finally:
                con.close()

    def claim_heartbeat(self, task_id: int, expected: str) -> bool:
        """Move a waiting task to In Progress for a heartbeat tick, remembering
        `expected` as where a quiet tick returns it. Compare-and-set like
        `claim`. A task waiting on its dependencies (never picked up) is
        never claimed."""
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute(
                    "UPDATE tasks SET status = ?, heartbeat_return_status = ?, updated_at = ? "
                    "WHERE id = ? AND status = ? AND archived_at IS NULL "
                    "AND (status != ? OR started_at IS NOT NULL)",
                    (IN_PROGRESS, expected, time.time(), task_id, expected, WAITING),
                )
                con.commit()
                return cur.rowcount == 1
            finally:
                con.close()

    def set_status(
        self, task_id: int, status: str, *, expected: str, position: str | None = None
    ) -> bool:
        """Low-level compare-and-set. Only `taskboard.transitions` should call it.

        Writes `status` only if the task is still in `expected`, and returns
        whether it did, so a cancel can't overwrite a pickup (or a turn's end)
        that landed in between. `position` is "top" or "end" of the queue, for
        tasks entering To Do. `done_at` is set on entering Done and cleared
        otherwise.
        """
        if status not in STATUSES:
            raise ValueError(f"Unknown status {status!r}")
        now = time.time()
        sql = (
            "UPDATE tasks SET status = ?, updated_at = ?, done_at = ?, "
            "heartbeat_return_status = NULL"
        )
        if position == "top":
            sql += ", sort_order = (SELECT MIN(sort_order) - 1 FROM tasks)"
        elif position == "end":
            sql += ", sort_order = (SELECT MAX(sort_order) + 1 FROM tasks)"
        elif position is not None:
            raise ValueError(f"Unknown position {position!r}")
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute(
                    sql + " WHERE id = ? AND status = ?",
                    (status, now, now if status == DONE else None, task_id, expected),
                )
                con.commit()
                return cur.rowcount == 1
            finally:
                con.close()

    def archive(self, task_id: int, *, expected: str) -> bool:
        """Hide a task from the board for good, if it's still in `expected`.

        Compare-and-set like `set_status`, so a task requeued (and maybe
        picked up) while its worktree was being cleaned up isn't archived.
        There's no unarchive: an archived task is only reachable by SQL.
        """
        now = time.time()
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute(
                    "UPDATE tasks SET archived_at = ?, updated_at = ? "
                    "WHERE id = ? AND status = ? AND archived_at IS NULL",
                    (now, now, task_id, expected),
                )
                con.commit()
                return cur.rowcount == 1
            finally:
                con.close()

    def move_to_top(self, task_id: int) -> None:
        self._reposition(task_id, "MIN(sort_order) - 1")

    def move_to_end(self, task_id: int) -> None:
        self._reposition(task_id, "MAX(sort_order) + 1")

    def _reposition(self, task_id: int, expr: str) -> None:
        with self._lock:
            con = self._connect()
            try:
                con.execute(
                    f"UPDATE tasks SET sort_order = (SELECT {expr} FROM tasks) WHERE id = ?",
                    (task_id,),
                )
                con.commit()
            finally:
                con.close()

    def reorder(self, ids: list[int]) -> None:
        """Put the given To Do tasks, or the given Drafts, in this order.

        They're reassigned the sort slots they already hold between them, so
        tasks not named keep their place relative to the rest of the queue.
        Raises ValueError unless the ids are distinct tasks that are all To Do
        or all Draft.
        """
        with self._lock:
            con = self._connect()
            try:
                placeholders = ", ".join("?" for _ in ids)
                rows = con.execute(
                    f"SELECT id, sort_order, status FROM tasks WHERE status IN (?, ?) "
                    f"AND archived_at IS NULL AND id IN ({placeholders})",
                    (TODO, DRAFT, *ids),
                ).fetchall()
                if (
                    len(rows) != len(set(ids))
                    or len(ids) != len(set(ids))
                    or len({status for *_, status in rows}) > 1
                ):
                    raise ValueError(
                        "reorder accepts distinct task ids, all To Do or all Draft"
                    )
                slots = sorted(order for _, order, _ in rows)
                con.executemany(
                    "UPDATE tasks SET sort_order = ? WHERE id = ?",
                    list(zip(slots, ids, strict=True)),
                )
                con.commit()
            finally:
                con.close()

    def recent_setups(self, limit: int = 5) -> list[dict]:
        """The last `limit` distinct (harness, project, model) combinations
        tasks were created with, newest first. Archived tasks count too: the
        choice was made either way."""
        with self._lock:
            con = self._connect()
            try:
                rows = con.execute(
                    "SELECT harness, project, model FROM tasks "
                    "GROUP BY harness, project, model "
                    "ORDER BY MAX(created_at) DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            finally:
                con.close()
        return [{"harness": h, "project": p, "model": m} for h, p, m in rows]

    def running_counts(self) -> dict[str, int]:
        """In Progress tasks per harness."""
        with self._lock:
            con = self._connect()
            try:
                rows = con.execute(
                    "SELECT harness, COUNT(*) FROM tasks WHERE status = ? GROUP BY harness",
                    (IN_PROGRESS,),
                ).fetchall()
            finally:
                con.close()
        return dict(rows)

    def search(self, query: str, limit: int = 20) -> list[TaskSearchHit]:
        """Keyword search over unarchived tasks: title, description, comments.

        Same query syntax as `ConversationStore.search` (`fts_query`). One hit
        per task — its best match, whose snippet wraps matched terms in
        `SNIPPET_MARK`. System comments aren't searched. A match in the task
        itself (title over description) beats any comment match, both when
        picking a task's hit and when ordering tasks: bm25 scores from two
        indexes aren't comparable. Best task first.
        """
        match = fts_query(query)
        if match is None:
            return []
        start, end = SNIPPET_MARK
        with self._lock:
            con = self._connect()
            try:
                # snippet() and bm25() only work straight off an FTS cursor,
                # so each index is materialized before anything is joined.
                rows = con.execute(
                    """
                    WITH task_hits AS MATERIALIZED (
                        SELECT rowid AS task_id, NULL AS comment_id,
                               snippet(tasks_fts, -1, ?, ?, '…', ?) AS snippet,
                               bm25(tasks_fts, 5.0, 1.0) AS rank
                        FROM tasks_fts WHERE tasks_fts MATCH ?
                    ),
                    comment_hits AS MATERIALIZED (
                        SELECT rowid AS comment_id,
                               snippet(task_comments_fts, 0, ?, ?, '…', ?) AS snippet,
                               bm25(task_comments_fts) AS rank
                        FROM task_comments_fts WHERE task_comments_fts MATCH ?
                    ),
                    hits AS (
                        SELECT task_id, comment_id, snippet, rank FROM task_hits
                        UNION ALL
                        SELECT c.task_id, h.comment_id, h.snippet, h.rank
                        FROM comment_hits h JOIN task_comments c ON c.id = h.comment_id
                    )
                    SELECT task_id, title, status, comment_id, snippet, rank FROM (
                        SELECT h.*, t.title, t.status,
                               ROW_NUMBER() OVER (
                                   PARTITION BY h.task_id
                                   ORDER BY h.comment_id IS NOT NULL, h.rank,
                                            h.comment_id DESC
                               ) AS n
                        FROM hits h JOIN tasks t ON t.id = h.task_id
                        WHERE t.archived_at IS NULL
                    )
                    WHERE n = 1
                    ORDER BY comment_id IS NOT NULL, rank
                    LIMIT ?
                    """,
                    (start, end, SNIPPET_TOKENS, match, start, end, SNIPPET_TOKENS, match, limit),
                ).fetchall()
            finally:
                con.close()
        # bm25() is negative, lower is better; flip it so a score reads naturally.
        return [
            TaskSearchHit(
                task_id=r[0], title=r[1], status=r[2], comment_id=r[3], snippet=cjk_unsplit(r[4]),
                score=-r[5],
            )
            for r in rows
        ]

    # -- comments ----------------------------------------------------------

    def add_comment(
        self,
        task_id: int,
        author: str,
        body: str,
        *,
        quote_comment_id: int | None = None,
        attachments: list[str] | None = None,
        external_url: str | None = None,
        external_author: str | None = None,
    ) -> TaskComment:
        """Append to a task's timeline and bump the task's `updated_at`.

        Only user and GitHub comments start undelivered: they're what the
        agent hasn't seen yet. Its own and system comments never need sending.
        Raises KeyError for an unknown task.
        """
        if author not in COMMENT_AUTHORS:
            raise ValueError(f"Unknown comment author {author!r}")
        delivered = author not in ("user", "github")
        now = time.time()
        with self._lock:
            con = self._connect()
            try:
                if not con.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone():
                    raise KeyError(task_id)
                cur = con.execute(
                    "INSERT INTO task_comments (task_id, author, body, quote_comment_id, "
                    "attachments, delivered, external_url, external_author, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        task_id, author, body, quote_comment_id,
                        json.dumps(attachments or []), int(delivered), external_url,
                        external_author, now,
                    ),
                )
                comment_id = cur.lastrowid
                if author != "system":
                    con.execute(
                        "INSERT INTO task_comments_fts(rowid, body) VALUES (?, ?)",
                        (comment_id, cjk_split(body)),
                    )
                con.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (now, task_id))
                con.commit()
            finally:
                con.close()
        return TaskComment(
            id=comment_id, task_id=task_id, author=author, body=body,
            quote_comment_id=quote_comment_id, attachments=list(attachments or []),
            delivered=delivered, external_url=external_url,
            external_author=external_author, created_at=now,
        )

    def delete_pending_comment(self, task_id: int, comment_id: int) -> bool:
        """Delete a user comment the agent hasn't been sent yet.

        Compare-and-set on `delivered`: False when the comment isn't the
        task's, isn't the user's, or a turn already picked it up. Comments
        quoting it lose the quote.
        """
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute(
                    "DELETE FROM task_comments WHERE id = ? AND task_id = ? "
                    "AND author = 'user' AND delivered = 0",
                    (comment_id, task_id),
                )
                if not cur.rowcount:
                    return False
                con.execute("DELETE FROM task_comments_fts WHERE rowid = ?", (comment_id,))
                con.execute(
                    "UPDATE task_comments SET quote_comment_id = NULL "
                    "WHERE quote_comment_id = ?",
                    (comment_id,),
                )
                con.execute(
                    "UPDATE tasks SET updated_at = ? WHERE id = ?", (time.time(), task_id)
                )
                con.commit()
            finally:
                con.close()
        return True

    def comments(self, task_id: int) -> list[TaskComment]:
        return self._comments("WHERE task_id = ?", (task_id,))

    def comment_counts(self) -> dict[int, int]:
        """Non-system comments per task, for the list view."""
        with self._lock:
            con = self._connect()
            try:
                rows = con.execute(
                    "SELECT task_id, COUNT(*) FROM task_comments WHERE author != 'system' "
                    "GROUP BY task_id"
                ).fetchall()
            finally:
                con.close()
        return dict(rows)

    def image_comments(self) -> list[TaskComment]:
        """Non-system comments that may hold a picture (an attachment or a
        Markdown image), oldest first: what the board's thumbnails look at."""
        return self._comments(
            "WHERE author != 'system' AND (attachments != '[]' OR body LIKE '%![%')", ()
        )

    def undelivered(self, task_id: int) -> list[TaskComment]:
        """Comments the agent hasn't been sent yet, oldest first."""
        return self._comments("WHERE task_id = ? AND delivered = 0", (task_id,))

    def _comments(self, where: str, params: tuple) -> list[TaskComment]:
        with self._lock:
            con = self._connect()
            try:
                rows = con.execute(
                    f"SELECT {', '.join(_COMMENT_COLUMNS)} FROM task_comments "
                    f"{where} ORDER BY id",
                    params,
                ).fetchall()
            finally:
                con.close()
        return [_comment(r) for r in rows]

    def mark_delivered(self, comment_ids: list[int], delivered: bool = True) -> None:
        if not comment_ids:
            return
        placeholders = ", ".join("?" for _ in comment_ids)
        with self._lock:
            con = self._connect()
            try:
                con.execute(
                    f"UPDATE task_comments SET delivered = ? WHERE id IN ({placeholders})",
                    (int(delivered), *comment_ids),
                )
                con.commit()
            finally:
                con.close()


def _init_search_index(con: sqlite3.Connection) -> None:
    """Create `tasks_fts` and `task_comments_fts`, the keyword indexes, if stale.

    Regular FTS5 tables of `cjk_split` text keyed by the row's id, kept in
    step from Python and versioned like `conversation_store._init_search_index`.
    System comments are never indexed.
    """
    if begin_index_rebuild(con, "tasks_fts"):
        con.execute(f"CREATE VIRTUAL TABLE tasks_fts USING fts5(title, body, {FTS_TOKENIZE})")
        tasks = con.execute("SELECT id, title, body FROM tasks").fetchall()
        con.executemany(
            "INSERT INTO tasks_fts(rowid, title, body) VALUES (?, ?, ?)",
            [(i, cjk_split(title), cjk_split(body)) for i, title, body in tasks],
        )
    if begin_index_rebuild(con, "task_comments_fts"):
        con.execute(f"CREATE VIRTUAL TABLE task_comments_fts USING fts5(body, {FTS_TOKENIZE})")
        comments = con.execute(
            "SELECT id, body FROM task_comments WHERE author != 'system'"
        ).fetchall()
        con.executemany(
            "INSERT INTO task_comments_fts(rowid, body) VALUES (?, ?)",
            [(i, cjk_split(body)) for i, body in comments],
        )


def _index_task(con: sqlite3.Connection, task_id: int) -> None:
    """Bring a task's `tasks_fts` row up to date with its title and body."""
    con.execute("DELETE FROM tasks_fts WHERE rowid = ?", (task_id,))
    title, body = con.execute(
        "SELECT title, body FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    con.execute(
        "INSERT INTO tasks_fts(rowid, title, body) VALUES (?, ?, ?)",
        (task_id, cjk_split(title), cjk_split(body)),
    )


class TaskboardStateStore(_SqliteKVStore):
    """Board-wide settings that must survive a restart (the pause switch)."""

    def __init__(self, db_path: Path | None = None):
        super().__init__("taskboard_state", db_path)

    def paused(self) -> bool:
        return self.get("paused") == "1"

    def set_paused(self, paused: bool) -> None:
        self.set("paused", "1" if paused else "0")
