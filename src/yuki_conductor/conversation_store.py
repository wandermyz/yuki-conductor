"""SQLite store for web-platform conversations and messages.

Slack conversations stay in the legacy `sessions` table; only the web
chat persists structured messages here. The web UI is the only consumer
that needs scrollback.
"""

import json
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from yuki_conductor.config import DB_FILE


@dataclass
class StoredAttachment:
    id: str
    filename: str
    url: str
    mime_type: str | None = None


@dataclass
class StoredMessage:
    id: str
    conversation_id: str
    role: str  # "user" | "assistant"
    text: str
    attachments: list[StoredAttachment] = field(default_factory=list)
    created_at: float = 0.0
    # Only an assistant message ever has these: how full the model's context
    # was at the end of the turn that produced it, and how big that window is.
    context_tokens: int | None = None
    context_window: int | None = None
    model: str | None = None  # the exact model that answered


@dataclass
class QueuedMessage:
    """A message the user wrote while a turn was running, not yet sent."""

    id: str
    conversation_id: str
    text: str
    attachments: list[StoredAttachment] = field(default_factory=list)
    created_at: float = 0.0


@dataclass
class StoredConversation:
    id: str
    platform: str
    title: str | None
    project: str | None
    claude_session_id: str | None  # the harness's session id, whatever the harness
    created_at: float
    updated_at: float
    harness: str = "claude-code"  # fixed when the conversation is created
    archived_at: float | None = None  # set: hidden from the web UI, only reachable via SQL
    model: str | None = None  # harness-native model id; None: the harness's default
    wait_for_mcp: bool = False
    skip_permissions: bool = False
    pinned_at: float | None = None  # set: listed above every unpinned conversation


# Wraps each matched term in a search snippet. Control characters, so they
# can't collide with message text and the UI never has to parse HTML.
SNIPPET_MARK = ("\x02", "\x03")


@dataclass
class SearchHit:
    conversation_id: str
    title: str | None
    message_id: str
    snippet: str
    score: float


class ConversationStore:
    """Web-platform conversations + their message scrollback."""

    def __init__(self, db_path: Path | None = None):
        self._db_path = db_path or DB_FILE
        self._lock = threading.Lock()
        self._init_tables()

    def _connect(self) -> sqlite3.Connection:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        return sqlite3.connect(str(self._db_path))

    def _init_tables(self) -> None:
        with self._lock:
            con = self._connect()
            try:
                con.execute(
                    """
                    CREATE TABLE IF NOT EXISTS conversations (
                        id TEXT PRIMARY KEY,
                        platform TEXT NOT NULL,
                        title TEXT,
                        project TEXT,
                        claude_session_id TEXT,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL,
                        status TEXT NOT NULL DEFAULT 'read',
                        harness TEXT NOT NULL DEFAULT 'claude-code',
                        archived_at REAL,
                        model TEXT,
                        wait_for_mcp INTEGER NOT NULL DEFAULT 0,
                        skip_permissions INTEGER NOT NULL DEFAULT 0,
                        pinned_at REAL
                    )
                    """
                )
                con.execute(
                    """
                    CREATE TABLE IF NOT EXISTS messages (
                        id TEXT PRIMARY KEY,
                        conversation_id TEXT NOT NULL REFERENCES conversations(id),
                        role TEXT NOT NULL,
                        text TEXT NOT NULL,
                        attachments_json TEXT,
                        created_at REAL NOT NULL
                    )
                    """
                )
                con.execute(
                    "CREATE INDEX IF NOT EXISTS idx_messages_conv_created "
                    "ON messages(conversation_id, created_at)"
                )
                _init_search_index(con)
                con.execute(
                    """
                    CREATE TABLE IF NOT EXISTS message_usage (
                        message_id TEXT PRIMARY KEY REFERENCES messages(id),
                        conversation_id TEXT NOT NULL REFERENCES conversations(id),
                        input_tokens INTEGER,
                        output_tokens INTEGER,
                        cost_usd REAL,
                        context_tokens INTEGER,
                        context_window INTEGER,
                        model TEXT,
                        created_at REAL NOT NULL
                    )
                    """
                )
                con.execute(
                    "CREATE INDEX IF NOT EXISTS idx_usage_conv "
                    "ON message_usage(conversation_id)"
                )
                con.execute(
                    """
                    CREATE TABLE IF NOT EXISTS queued_messages (
                        id TEXT PRIMARY KEY,
                        conversation_id TEXT NOT NULL REFERENCES conversations(id),
                        text TEXT NOT NULL,
                        attachments_json TEXT,
                        created_at REAL NOT NULL
                    )
                    """
                )
                con.execute(
                    "CREATE INDEX IF NOT EXISTS idx_queued_conv "
                    "ON queued_messages(conversation_id, created_at)"
                )
                # Auto-migrate: add columns if missing
                cols = {
                    row[1]
                    for row in con.execute("PRAGMA table_info(conversations)").fetchall()
                }
                if "status" not in cols:
                    con.execute(
                        "ALTER TABLE conversations ADD COLUMN status TEXT NOT NULL DEFAULT 'read'"
                    )
                if "harness" not in cols:
                    con.execute(
                        "ALTER TABLE conversations ADD COLUMN harness TEXT NOT NULL "
                        "DEFAULT 'claude-code'"
                    )
                if "archived_at" not in cols:
                    con.execute("ALTER TABLE conversations ADD COLUMN archived_at REAL")
                if "model" not in cols:
                    con.execute("ALTER TABLE conversations ADD COLUMN model TEXT")
                if "wait_for_mcp" not in cols:
                    con.execute(
                        "ALTER TABLE conversations ADD COLUMN "
                        "wait_for_mcp INTEGER NOT NULL DEFAULT 0"
                    )
                if "skip_permissions" not in cols:
                    con.execute(
                        "ALTER TABLE conversations ADD COLUMN "
                        "skip_permissions INTEGER NOT NULL DEFAULT 0"
                    )
                if "pinned_at" not in cols:
                    con.execute("ALTER TABLE conversations ADD COLUMN pinned_at REAL")
                usage_cols = {
                    row[1]
                    for row in con.execute("PRAGMA table_info(message_usage)").fetchall()
                }
                for name in ("context_tokens", "context_window"):
                    if name not in usage_cols:
                        con.execute(f"ALTER TABLE message_usage ADD COLUMN {name} INTEGER")
                if "model" not in usage_cols:
                    con.execute("ALTER TABLE message_usage ADD COLUMN model TEXT")
                con.commit()
            finally:
                con.close()

    def create_conversation(
        self,
        platform: str = "web",
        title: str | None = None,
        project: str | None = None,
        harness: str = "claude-code",
    ) -> StoredConversation:
        now = time.time()
        conv = StoredConversation(
            id=uuid.uuid4().hex,
            platform=platform,
            title=title,
            project=project,
            claude_session_id=None,
            created_at=now,
            updated_at=now,
            harness=harness,
        )
        with self._lock:
            con = self._connect()
            try:
                con.execute(
                    "INSERT INTO conversations "
                    "(id, platform, title, project, claude_session_id, created_at, "
                    "updated_at, harness) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        conv.id,
                        conv.platform,
                        conv.title,
                        conv.project,
                        conv.claude_session_id,
                        conv.created_at,
                        conv.updated_at,
                        conv.harness,
                    ),
                )
                con.commit()
            finally:
                con.close()
        return conv

    def get_conversation(self, conv_id: str) -> StoredConversation | None:
        with self._lock:
            con = self._connect()
            try:
                row = con.execute(
                    "SELECT id, platform, title, project, claude_session_id, "
                    "created_at, updated_at, harness, archived_at, model, wait_for_mcp, "
                    "skip_permissions, pinned_at FROM conversations WHERE id = ?",
                    (conv_id,),
                ).fetchone()
                if not row:
                    return None
                return StoredConversation(*row)
            finally:
                con.close()

    def list_conversations(self, platform: str | None = None) -> list[StoredConversation]:
        """Unarchived conversations: the pinned ones first, most recently
        pinned on top, then the rest, most recently updated first."""
        select = (
            "SELECT id, platform, title, project, claude_session_id, "
            "created_at, updated_at, harness, archived_at, model, wait_for_mcp, "
            "skip_permissions, pinned_at FROM conversations WHERE archived_at IS NULL "
        )
        order = " ORDER BY pinned_at IS NULL, pinned_at DESC, updated_at DESC"
        with self._lock:
            con = self._connect()
            try:
                if platform is not None:
                    rows = con.execute(
                        select + "AND platform = ?" + order, (platform,)
                    ).fetchall()
                else:
                    rows = con.execute(select + order).fetchall()
                return [StoredConversation(*r) for r in rows]
            finally:
                con.close()

    def update_conversation(
        self,
        conv_id: str,
        *,
        title: str | None = None,
        project: str | None = None,
        claude_session_id: str | None = None,
    ) -> bool:
        sets = []
        args: list[object] = []
        if title is not None:
            sets.append("title = ?")
            args.append(title)
        if project is not None:
            sets.append("project = ?")
            args.append(project)
        if claude_session_id is not None:
            sets.append("claude_session_id = ?")
            args.append(claude_session_id)
        if not sets:
            return False
        sets.append("updated_at = ?")
        args.append(time.time())
        args.append(conv_id)
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute(
                    f"UPDATE conversations SET {', '.join(sets)} WHERE id = ?",
                    tuple(args),
                )
                con.commit()
                return cur.rowcount > 0
            finally:
                con.close()

    def set_model(self, conv_id: str, model: str | None) -> bool:
        """Pick the model for the conversation's next turns; None: the default.

        Leaves `updated_at` alone, so switching models doesn't reorder the list.
        """
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute(
                    "UPDATE conversations SET model = ? WHERE id = ?", (model, conv_id)
                )
                con.commit()
                return cur.rowcount > 0
            finally:
                con.close()

    def set_wait_for_mcp(self, conv_id: str, enabled: bool) -> bool:
        """Set startup waiting without reordering the conversation list."""
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute(
                    "UPDATE conversations SET wait_for_mcp = ? WHERE id = ?",
                    (int(enabled), conv_id),
                )
                con.commit()
                return cur.rowcount > 0
            finally:
                con.close()

    def set_skip_permissions(self, conv_id: str, enabled: bool) -> bool:
        """Set permission bypass without reordering the conversation list."""
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute(
                    "UPDATE conversations SET skip_permissions = ? WHERE id = ?",
                    (int(enabled), conv_id),
                )
                con.commit()
                return cur.rowcount > 0
            finally:
                con.close()

    def set_pinned(self, conv_id: str, pinned: bool) -> bool:
        """Pin a conversation to the top of the list, or unpin it.

        Pinning an already pinned conversation keeps its place among the pins,
        and neither leaves `updated_at` touched.
        """
        with self._lock:
            con = self._connect()
            try:
                if pinned:
                    cur = con.execute(
                        "UPDATE conversations SET pinned_at = COALESCE(pinned_at, ?) "
                        "WHERE id = ?",
                        (time.time(), conv_id),
                    )
                else:
                    cur = con.execute(
                        "UPDATE conversations SET pinned_at = NULL WHERE id = ?", (conv_id,)
                    )
                con.commit()
                return cur.rowcount > 0
            finally:
                con.close()

    def archive_conversation(self, conv_id: str) -> bool:
        """Hide a conversation from the web UI for good, keeping its rows.

        There's no unarchive: an archived conversation is only reachable by
        querying the DB directly.
        """
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute(
                    "UPDATE conversations SET archived_at = ? "
                    "WHERE id = ? AND archived_at IS NULL",
                    (time.time(), conv_id),
                )
                con.commit()
                return cur.rowcount > 0
            finally:
                con.close()

    def delete_conversation(self, conv_id: str) -> bool:
        with self._lock:
            con = self._connect()
            try:
                con.execute("DELETE FROM message_usage WHERE conversation_id = ?", (conv_id,))
                con.execute("DELETE FROM queued_messages WHERE conversation_id = ?", (conv_id,))
                con.execute(
                    "DELETE FROM messages_fts WHERE rowid IN "
                    "(SELECT rowid FROM messages WHERE conversation_id = ?)",
                    (conv_id,),
                )
                con.execute("DELETE FROM messages WHERE conversation_id = ?", (conv_id,))
                cur = con.execute("DELETE FROM conversations WHERE id = ?", (conv_id,))
                con.commit()
                return cur.rowcount > 0
            finally:
                con.close()

    def get_all_statuses(self) -> dict[str, str]:
        """Return {conv_id: status} for all conversations."""
        with self._lock:
            con = self._connect()
            try:
                rows = con.execute("SELECT id, status FROM conversations").fetchall()
                return {r[0]: r[1] for r in rows}
            finally:
                con.close()

    def set_status(self, conv_id: str, status: str) -> bool:
        """Set the status for a conversation. Returns True if found."""
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute(
                    "UPDATE conversations SET status = ? WHERE id = ?",
                    (status, conv_id),
                )
                con.commit()
                return cur.rowcount > 0
            finally:
                con.close()

    def reopen_if_done(self, conv_id: str, role: str) -> str | None:
        """Take a done conversation out of done because a message arrived.

        A user message makes it read (they're the one writing it); an
        assistant message makes it unread. Returns the new status, or None
        when the conversation wasn't done.
        """
        status = "read" if role == "user" else "unread"
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute(
                    "UPDATE conversations SET status = ? WHERE id = ? AND status = 'done'",
                    (status, conv_id),
                )
                con.commit()
                return status if cur.rowcount > 0 else None
            finally:
                con.close()

    def add_message(
        self,
        conv_id: str,
        role: str,
        text: str,
        attachments: list[StoredAttachment] | None = None,
    ) -> StoredMessage:
        msg = StoredMessage(
            id=uuid.uuid4().hex,
            conversation_id=conv_id,
            role=role,
            text=text,
            attachments=attachments or [],
            created_at=time.time(),
        )
        attachments_json = _attachments_json(msg.attachments)
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute(
                    "INSERT INTO messages "
                    "(id, conversation_id, role, text, attachments_json, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (msg.id, conv_id, role, text, attachments_json, msg.created_at),
                )
                con.execute(
                    "INSERT INTO messages_fts(rowid, text) VALUES (?, ?)",
                    (cur.lastrowid, cjk_split(text)),
                )
                con.execute(
                    "UPDATE conversations SET updated_at = ? WHERE id = ?",
                    (msg.created_at, conv_id),
                )
                con.commit()
            finally:
                con.close()
        return msg

    def list_messages(
        self,
        conv_id: str,
        before: float | None = None,
        limit: int = 100,
    ) -> list[StoredMessage]:
        # Usage lives in its own table, so left join it to keep user messages.
        select = (
            "SELECT m.id, m.conversation_id, m.role, m.text, m.attachments_json, m.created_at, "
            "u.context_tokens, u.context_window, u.model "
            "FROM messages m LEFT JOIN message_usage u ON u.message_id = m.id "
            "WHERE m.conversation_id = ?"
        )
        with self._lock:
            con = self._connect()
            try:
                if before is not None:
                    rows = con.execute(
                        select + " AND m.created_at < ? ORDER BY m.created_at DESC LIMIT ?",
                        (conv_id, before, limit),
                    ).fetchall()
                else:
                    rows = con.execute(
                        select + " ORDER BY m.created_at DESC LIMIT ?",
                        (conv_id, limit),
                    ).fetchall()
                msgs = [_row_to_message(r) for r in rows]
                msgs.reverse()  # ascending by time
                return msgs
            finally:
                con.close()

    # ------------------------------------------------------------ queue
    #
    # Messages submitted while a web turn runs wait here; when the turn ends
    # they're taken all at once and sent as one message.

    def queue_message(
        self,
        conv_id: str,
        text: str,
        attachments: list[StoredAttachment] | None = None,
    ) -> QueuedMessage:
        item = QueuedMessage(
            id=uuid.uuid4().hex,
            conversation_id=conv_id,
            text=text,
            attachments=attachments or [],
            created_at=time.time(),
        )
        with self._lock:
            con = self._connect()
            try:
                con.execute(
                    "INSERT INTO queued_messages "
                    "(id, conversation_id, text, attachments_json, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        item.id, conv_id, text,
                        _attachments_json(item.attachments), item.created_at,
                    ),
                )
                con.commit()
            finally:
                con.close()
        return item

    def list_queued(self, conv_id: str | None = None) -> list[QueuedMessage]:
        """Queued messages, oldest first: one conversation's, or every one's."""
        select = (
            "SELECT id, conversation_id, text, attachments_json, created_at "
            "FROM queued_messages"
        )
        with self._lock:
            con = self._connect()
            try:
                if conv_id is None:
                    rows = con.execute(select + " ORDER BY created_at").fetchall()
                else:
                    rows = con.execute(
                        select + " WHERE conversation_id = ? ORDER BY created_at",
                        (conv_id,),
                    ).fetchall()
                return [_row_to_queued(r) for r in rows]
            finally:
                con.close()

    def unqueue_message(self, conv_id: str, item_id: str) -> QueuedMessage | None:
        """Remove one queued message; None if it's gone (or already sent)."""
        with self._lock:
            con = self._connect()
            try:
                row = con.execute(
                    "DELETE FROM queued_messages WHERE conversation_id = ? AND id = ? "
                    "RETURNING id, conversation_id, text, attachments_json, created_at",
                    (conv_id, item_id),
                ).fetchone()
                con.commit()
                return _row_to_queued(row) if row else None
            finally:
                con.close()

    def take_queued(self, conv_id: str) -> list[QueuedMessage]:
        """Remove and return a conversation's whole queue, oldest first."""
        with self._lock:
            con = self._connect()
            try:
                rows = con.execute(
                    "DELETE FROM queued_messages WHERE conversation_id = ? "
                    "RETURNING id, conversation_id, text, attachments_json, created_at",
                    (conv_id,),
                ).fetchall()
                con.commit()
                return sorted((_row_to_queued(r) for r in rows), key=lambda q: q.created_at)
            finally:
                con.close()

    def get_message(self, conv_id: str, msg_id: str) -> StoredMessage | None:
        with self._lock:
            con = self._connect()
            try:
                row = con.execute(
                    "SELECT id, conversation_id, role, text, attachments_json, created_at "
                    "FROM messages WHERE conversation_id = ? AND id = ?",
                    (conv_id, msg_id),
                ).fetchone()
                return _row_to_message(row) if row else None
            finally:
                con.close()

    def latest_message(self, conv_id: str, role: str) -> StoredMessage | None:
        with self._lock:
            con = self._connect()
            try:
                row = con.execute(
                    "SELECT id, conversation_id, role, text, attachments_json, created_at "
                    "FROM messages WHERE conversation_id = ? AND role = ? "
                    "ORDER BY created_at DESC LIMIT 1",
                    (conv_id, role),
                ).fetchone()
                return _row_to_message(row) if row else None
            finally:
                con.close()

    def record_usage(
        self,
        message_id: str,
        conversation_id: str,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cost_usd: float | None = None,
        context_tokens: int | None = None,
        context_window: int | None = None,
        model: str | None = None,
    ) -> None:
        """Record token usage, cost and the answering model for an assistant message."""
        if (
            input_tokens is None
            and output_tokens is None
            and cost_usd is None
            and context_tokens is None
            and model is None
        ):
            return
        with self._lock:
            con = self._connect()
            try:
                con.execute(
                    "INSERT OR REPLACE INTO message_usage "
                    "(message_id, conversation_id, input_tokens, output_tokens, cost_usd, "
                    "context_tokens, context_window, model, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        message_id, conversation_id, input_tokens, output_tokens, cost_usd,
                        context_tokens, context_window, model, time.time(),
                    ),
                )
                con.commit()
            finally:
                con.close()

    def recent_setups(self, limit: int = 5) -> list[dict]:
        """The last `limit` distinct (harness, project, model) combinations of
        web conversations the user has written in, newest first. A conversation
        with no user message (a cron result, one opened and abandoned) doesn't
        count; archived ones do. The model is the conversation's current one."""
        with self._lock:
            con = self._connect()
            try:
                rows = con.execute(
                    "SELECT c.harness, c.project, c.model FROM conversations c "
                    "WHERE c.platform = 'web' AND EXISTS ("
                    "SELECT 1 FROM messages m "
                    "WHERE m.conversation_id = c.id AND m.role = 'user') "
                    "GROUP BY c.harness, c.project, c.model "
                    "ORDER BY MAX(c.created_at) DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            finally:
                con.close()
        return [{"harness": h, "project": p, "model": m} for h, p, m in rows]

    def search(self, query: str, limit: int = 20) -> list[SearchHit]:
        """Keyword search over unarchived conversations' messages.

        One hit per conversation — its best-ranked message, whose snippet
        wraps matched terms in `SNIPPET_MARK`. Best conversation first;
        `score` is higher for a better match.
        """
        match = fts_query(query)
        if match is None:
            return []
        start, end = SNIPPET_MARK
        with self._lock:
            con = self._connect()
            try:
                # snippet() and bm25() only work straight off the FTS cursor,
                # not under a window function, so materialize them first.
                rows = con.execute(
                    """
                    WITH hits AS MATERIALIZED (
                        SELECT rowid,
                               snippet(messages_fts, 0, ?, ?, '…', ?) AS snippet,
                               bm25(messages_fts) AS rank
                        FROM messages_fts WHERE messages_fts MATCH ?
                    )
                    SELECT conversation_id, title, message_id, snippet, rank FROM (
                        SELECT m.conversation_id, c.title, m.id AS message_id,
                               h.snippet, h.rank,
                               ROW_NUMBER() OVER (
                                   PARTITION BY m.conversation_id
                                   ORDER BY h.rank, m.created_at DESC
                               ) AS n
                        FROM hits h
                        JOIN messages m ON m.rowid = h.rowid
                        JOIN conversations c ON c.id = m.conversation_id
                        WHERE c.archived_at IS NULL
                    )
                    WHERE n = 1
                    ORDER BY rank
                    LIMIT ?
                    """,
                    (start, end, SNIPPET_TOKENS, match, limit),
                ).fetchall()
            finally:
                con.close()
        # bm25() is negative, lower is better; flip it so a score reads naturally.
        return [
            SearchHit(
                conversation_id=r[0], title=r[1], message_id=r[2], snippet=cjk_unsplit(r[3]),
                score=-r[4],
            )
            for r in rows
        ]

    def get_conversation_usage(self, conv_id: str) -> dict:
        """Return aggregated usage for a conversation."""
        with self._lock:
            con = self._connect()
            try:
                row = con.execute(
                    "SELECT COALESCE(SUM(input_tokens), 0), "
                    "COALESCE(SUM(output_tokens), 0), "
                    "SUM(cost_usd) "
                    "FROM message_usage WHERE conversation_id = ?",
                    (conv_id,),
                ).fetchone()
                return {
                    "input_tokens": row[0],
                    "output_tokens": row[1],
                    "total_tokens": row[0] + row[1],
                    "cost_usd": row[2],
                }
            finally:
                con.close()

    def get_all_conversation_usage(self) -> dict[str, dict]:
        """Return aggregated usage keyed by conversation_id."""
        with self._lock:
            con = self._connect()
            try:
                rows = con.execute(
                    "SELECT conversation_id, "
                    "COALESCE(SUM(input_tokens), 0), "
                    "COALESCE(SUM(output_tokens), 0), "
                    "SUM(cost_usd) "
                    "FROM message_usage GROUP BY conversation_id"
                ).fetchall()
                return {
                    r[0]: {
                        "input_tokens": r[1],
                        "output_tokens": r[2],
                        "total_tokens": r[1] + r[2],
                        "cost_usd": r[3],
                    }
                    for r in rows
                }
            finally:
                con.close()


def _init_search_index(con: sqlite3.Connection) -> None:
    """Create `messages_fts`, the keyword index over `messages.text`, if it's stale.

    A regular FTS5 table holding `cjk_split` text under the message's rowid.
    `add_message` and `delete_conversation` keep it in step from Python, since
    splitting can't be done by a trigger without a UDF that a raw `sqlite3`
    write wouldn't have; a raw write therefore isn't indexed until the next
    rebuild. `messages` has a TEXT primary key, so its rowid is implicit and a
    VACUUM could renumber it; nothing here vacuums.
    """
    if not begin_index_rebuild(con, "messages_fts"):
        return
    con.execute(f"CREATE VIRTUAL TABLE messages_fts USING fts5(text, {FTS_TOKENIZE})")
    rows = con.execute("SELECT rowid, text FROM messages").fetchall()
    con.executemany(
        "INSERT INTO messages_fts(rowid, text) VALUES (?, ?)",
        [(rowid, cjk_split(text)) for rowid, text in rows],
    )


# What every search index holds. Bump it whenever that changes (columns, the
# tokenizer, `cjk_split`), and each index is rebuilt once, by the first store
# to open the DB afterwards. To force a rebuild by hand, delete the index's
# row from `search_indexes`.
SEARCH_INDEX_VERSION = 1


def begin_index_rebuild(con: sqlite3.Connection, fts: str) -> bool:
    """Start rebuilding the FTS table `fts` unless it's already current.

    Its version lives in `search_indexes`. A stale index (older version, or
    none: the external-content index with its sync triggers that came before)
    is dropped and marked current, and True returned with the write
    transaction still open, so the caller creates and fills it before the
    commit and no writer ever sees it missing. Every short-lived CLI process
    opens a store too, so a current index is left alone.
    """
    con.commit()
    con.execute("BEGIN IMMEDIATE")  # one process rebuilds; the rest wait, then skip
    con.execute(
        "CREATE TABLE IF NOT EXISTS search_indexes "
        "(name TEXT PRIMARY KEY, version INTEGER NOT NULL)"
    )
    row = con.execute("SELECT version FROM search_indexes WHERE name = ?", (fts,)).fetchone()
    if row == (SEARCH_INDEX_VERSION,):
        con.commit()
        return False
    for suffix in ("ai", "ad", "au"):
        con.execute(f"DROP TRIGGER IF EXISTS {fts}_{suffix}")
    con.execute(f"DROP TABLE IF EXISTS {fts}")
    con.execute(
        "INSERT OR REPLACE INTO search_indexes (name, version) VALUES (?, ?)",
        (fts, SEARCH_INDEX_VERSION),
    )
    return True


# CJK has no spaces between words, so `unicode61` would index a whole run as
# one token and 认证 would never find 认证方式. Every CJK character is made its
# own token instead, by surrounding it with a zero-width space the tokenizer
# treats as a separator; a query is a phrase of those characters, so it
# matches like a substring. U+200B rather than a space, so snippets can strip
# exactly what was inserted and keep every space the user typed.
CJK_BREAK = "\u200b"
FTS_TOKENIZE = f"tokenize=\"unicode61 separators '{CJK_BREAK}'\""
_CJK_CHAR = re.compile(
    "["
    "\u1100-\u11ff"  # Hangul Jamo
    "\u3040-\u30ff"  # Hiragana, Katakana
    "\u3130-\u318f"  # Hangul Compatibility Jamo
    "\u31f0-\u31ff"  # Katakana Phonetic Extensions
    "\u3400-\u4dbf"  # CJK Extension A
    "\u4e00-\u9fff"  # CJK Unified Ideographs
    "\uac00-\ud7af"  # Hangul Syllables
    "\uf900-\ufaff"  # CJK Compatibility Ideographs
    "\U00020000-\U0003ffff"  # CJK Extension B onwards, Compatibility Supplement
    "]"
)

# Tokens in a snippet. Each CJK character is a token now, so this is what
# keeps a Chinese snippet from being a handful of characters.
SNIPPET_TOKENS = 48


def cjk_split(text: str) -> str:
    """`text` with every CJK character made its own FTS token (see `CJK_BREAK`)."""
    return _CJK_CHAR.sub(lambda m: f"{CJK_BREAK}{m[0]}{CJK_BREAK}", text)


def cjk_unsplit(text: str) -> str:
    """Undo `cjk_split`, e.g. in a snippet read back from an index."""
    return text.replace(CJK_BREAK, "")


def fts_query(query: str) -> str | None:
    """Turn what the user typed into an FTS5 query that can't be a syntax error.

    Every whitespace-separated term becomes a quoted prefix match (`"term"*`),
    ANDed together, so operators, quotes and parentheses are just text. A term
    is split like the indexed text, so 认证 is the phrase 认 证 and matches
    inside 认证方式. None means there's nothing to search for.
    """
    terms = [t for t in query.split() if any(ch.isalnum() for ch in t)]
    if not terms:
        return None
    return " ".join(
        '"' + cjk_split(t).strip(CJK_BREAK).replace('"', '""') + '"*' for t in terms
    )


def _attachments_json(atts: list[StoredAttachment]) -> str:
    return json.dumps(
        [
            {"id": a.id, "filename": a.filename, "url": a.url, "mime_type": a.mime_type}
            for a in atts
        ]
    )


def _parse_attachments(raw: str | None) -> list[StoredAttachment]:
    return [
        StoredAttachment(
            id=a["id"],
            filename=a["filename"],
            url=a["url"],
            mime_type=a.get("mime_type"),
        )
        for a in (json.loads(raw) if raw else [])
    ]


def _row_to_queued(r: tuple) -> QueuedMessage:
    return QueuedMessage(
        id=r[0],
        conversation_id=r[1],
        text=r[2],
        attachments=_parse_attachments(r[3]),
        created_at=r[4],
    )


def _row_to_message(r: tuple) -> StoredMessage:
    return StoredMessage(
        id=r[0],
        conversation_id=r[1],
        role=r[2],
        text=r[3],
        attachments=_parse_attachments(r[4]),
        created_at=r[5],
        # Only `list_messages` joins the usage table.
        context_tokens=r[6] if len(r) > 6 else None,
        context_window=r[7] if len(r) > 7 else None,
        model=r[8] if len(r) > 8 else None,
    )
