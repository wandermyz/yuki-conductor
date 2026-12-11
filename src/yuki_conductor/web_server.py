"""FastAPI HTTP server for the agent conductor web UI."""

import asyncio
import logging
import os
import shutil
import sys
import threading
import time
import uuid
from dataclasses import asdict
from pathlib import Path

import uvicorn
from fastapi import (
    FastAPI,
    File,
    HTTPException,
    Query,
    Request,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from yuki_conductor import apns, heartbeat, heartbeat_store, web_push, zellij_manager
from yuki_conductor.config import CLAUDE_WORKING_DIR, WEB_UPLOADS_DIR
from yuki_conductor.conversation_store import (
    ConversationStore,
    QueuedMessage,
    StoredAttachment,
    StoredMessage,
)
from yuki_conductor.harness import HARNESSES, default_harness
from yuki_conductor.harness.process import cancel_process
from yuki_conductor.heartbeat_store import CONVERSATION
from yuki_conductor.messaging import (
    Attachment,
    IncomingMessage,
    OutgoingMessage,
    handle_incoming_message,
)
from yuki_conductor.messaging.web_platform import (
    ConnectionManager,
    WebPlatform,
    resolve_file,
    serialize_message,
)
from yuki_conductor.model_config import ModelConfigError, load_harness_models
from yuki_conductor.reader_page import render_reader_page
from yuki_conductor.store import CronRunStore, ProjectStore, SessionStore

logger = logging.getLogger(__name__)

# Served file types a browser would run script in when opened directly.
SCRIPTABLE_SUFFIXES = {".html", ".htm", ".xhtml", ".svg", ".xml"}
MARKDOWN_SUFFIXES = {".md", ".markdown"}
FILE_SANDBOX_CSP = "sandbox allow-scripts allow-forms allow-modals allow-popups allow-downloads"

_receivers: list = []

# Identifies this daemon process. After asking for a restart, the frontend
# polls /api/daemon until it reports a different one: that's the only reliable
# "the new daemon is up", since a proxy like `tailscale serve` answers 502
# rather than failing the request while the daemon is down.
BOOT_ID = uuid.uuid4().hex


def set_receivers(receivers: list) -> None:
    global _receivers
    _receivers = receivers

WEB_PORT = int(os.environ.get("WEB_PORT", "2333"))
WEB_HOST = os.environ.get("WEB_HOST", "127.0.0.1")
# Where the user opens the web UI (e.g. a `tailscale serve` URL). Only used to
# print links from the CLI, so it falls back to the local address.
WEB_PUBLIC_URL = os.environ.get("WEB_PUBLIC_URL") or f"http://127.0.0.1:{WEB_PORT}"
SLACK_WORKSPACE = os.environ.get("SLACK_WORKSPACE", "wandermyz")
# Optional path to a personal favicon image. It lives outside the repo (set it
# in ~/.yuki-conductor/.env) so a private avatar never ends up in git.
WEB_FAVICON = os.environ.get("WEB_FAVICON", "")

# Appended to every `/api/push` message so a proactive note from a cron task or
# background run reads differently from a reply to something the user asked.
# It's markdown, so every platform renders it.
PUSH_MARKER = "_📨 Pushed message_"

# Resolve path to the built frontend assets
_WEB_DIST = Path(__file__).resolve().parent.parent.parent / "web" / "dist"

store = SessionStore()
conv_store = ConversationStore()
project_store = ProjectStore()
cron_run_store = CronRunStore()
ws_manager = ConnectionManager()


def platform_for(conv_id: str):
    """Return the platform that owns `conv_id`, or None if nothing does."""
    if conv_store.get_conversation(conv_id):
        return WebPlatform(conv_store, ws_manager)
    session_type = store.get_session_type(conv_id)
    for rec in _receivers:
        if rec.platform.name == session_type:
            return rec.platform
    return None


# ------------------------------------------------------------------ web turns
#
# A message submitted while a web turn runs is queued in the DB
# (`queued_messages`) rather than sent. When the conversation's last web turn
# ends, the whole queue goes out as one message: one turn, not one per message.
# `_turns` counts web turns started and not yet finished, per conversation.
# Queuing stores the item and then drains; a turn's end uncounts it and then
# drains. Whichever comes second sees both, so an item is never stranded, and
# the check-and-take runs under `_turns_lock`, so two drains can't both send.

_turns_lock = threading.Lock()
_turns: dict[str, int] = {}


def serialize_queued(item: QueuedMessage) -> dict:
    return {
        "id": item.id,
        "conversation_id": item.conversation_id,
        "text": item.text,
        "attachments": [asdict(a) for a in item.attachments],
        "created_at": item.created_at,
    }


def _broadcast_queue(conv_id: str) -> None:
    ws_manager.broadcast(
        conv_id,
        {
            "type": "queue",
            "items": [serialize_queued(q) for q in conv_store.list_queued(conv_id)],
        },
    )


def _stored_attachments(file_ids: list[str]) -> list[StoredAttachment]:
    """Uploaded file ids as message attachments; 400 on an unknown one."""
    out = []
    for fid in file_ids:
        path = resolve_file(fid)
        if path is None:
            raise HTTPException(status_code=400, detail=f"Unknown attachment id {fid}")
        out.append(StoredAttachment(id=fid, filename=path.name, url=f"/api/files/{fid}"))
    return out


def _launch_turn(conv, text: str, attachments: list[StoredAttachment]) -> StoredMessage:
    """Store the user's message and run the agent on it in a worker thread.

    The caller has already counted the turn in `_turns`; it's uncounted when
    the run ends, which then sends anything queued meanwhile.
    """
    conv_id = conv.id
    try:
        incoming = []
        for a in attachments:
            path = resolve_file(a.id)
            if path is None:
                logger.warning("Attachment %s for %s is gone; dropped", a.id, conv_id)
                continue
            incoming.append(Attachment(filename=path.name, local_path=path))

        user_msg = conv_store.add_message(
            conv_id, role="user", text=text, attachments=attachments
        )
        ws_manager.broadcast(
            conv_id, {"type": "message", "message": serialize_message(user_msg)}
        )
        reopened = conv_store.reopen_if_done(conv_id, "user")
        if reopened:
            ws_manager.broadcast(conv_id, {"type": "status", "status": reopened})

        # Auto-title the conversation from the first message.
        is_thread_start = conv.claude_session_id is None
        if is_thread_start and not conv.title and text.strip():
            title = text.strip().splitlines()[0][:80]
            conv_store.update_conversation(conv_id, title=title)
            ws_manager.broadcast(conv_id, {"type": "title", "title": title})

        msg = IncomingMessage(
            platform="web",
            conversation_key=conv_id,
            message_id=user_msg.id,
            text=text,
            attachments=incoming,
            is_thread_start=is_thread_start,
            title_hint=user_msg.text[:80] if is_thread_start else None,
            model=conv.model,
            wait_for_mcp=bool(conv.wait_for_mcp),
            skip_permissions=bool(conv.skip_permissions),
            # Runs in the conversation's project, if it has one.
            cwd=project_store.get_path(conv.project) if conv.project else None,
        )
        threading.Thread(
            target=_run_turn,
            args=(WebPlatform(conv_store, ws_manager), msg),
            name=f"web-msg-{user_msg.id}",
            daemon=True,
        ).start()
    except BaseException:
        _turn_ended(conv_id)
        raise
    return user_msg


def _run_turn(platform: WebPlatform, msg: IncomingMessage) -> None:
    try:
        handle_incoming_message(platform, msg)
    except Exception:
        logger.exception("Web turn failed for %s", msg.conversation_key)
    finally:
        _turn_ended(msg.conversation_key)


def _turn_ended(conv_id: str) -> None:
    with _turns_lock:
        left = _turns.get(conv_id, 0) - 1
        if left > 0:
            _turns[conv_id] = left
        else:
            _turns.pop(conv_id, None)
    drain_queue(conv_id)


def drain_queue(conv_id: str) -> bool:
    """Send a conversation's queue as one message, unless a web turn runs.

    Returns whether a turn was started.
    """
    with _turns_lock:
        if _turns.get(conv_id):
            return False
        items = conv_store.take_queued(conv_id)
        if not items:
            return False
        conv = conv_store.get_conversation(conv_id)
        if conv is None or conv.archived_at is not None:
            return False
        _turns[conv_id] = 1
    _broadcast_queue(conv_id)
    text = "\n\n".join(t for t in (q.text.strip() for q in items) if t)
    attachments = [a for q in items for a in q.attachments]
    try:
        _launch_turn(conv, text, attachments)
    except Exception:
        logger.exception("Sending the queue of %s failed", conv_id)
        return False
    return True


def drain_all_queues() -> None:
    """At startup no turn is running, so whatever was queued goes out now."""
    for conv_id in {q.conversation_id for q in conv_store.list_queued()}:
        drain_queue(conv_id)


def _slack_thread_url(channel_id: str, thread_ts: str) -> str:
    ts_no_dot = thread_ts.replace(".", "")
    return f"https://{SLACK_WORKSPACE}.slack.com/archives/{channel_id}/p{ts_no_dot}"


# Plugin toggles only take effect when receivers are rebuilt, which happens at
# startup. Rather than pretend otherwise with a half-working hot reload, every
# mutation sets this flag and the UI shows a banner until a restart clears it.
_restart_required = {"value": False}


def _mark_restart_required() -> None:
    _restart_required["value"] = True


def _clear_restart_required() -> None:
    _restart_required["value"] = False


def create_api() -> FastAPI:
    from yuki_conductor.heartbeat_routes import router as heartbeat_router
    from yuki_conductor.taskboard.routes import router as taskboard_router

    api = FastAPI(title="Agent Conductor")
    # The UI is often used over a slow link, where the JSON lists and the
    # bundle dominate load time and shrink 5-10x. Starlette already leaves
    # media, already-compressed types and 206 range responses alone.
    api.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)
    api.include_router(taskboard_router)
    api.include_router(heartbeat_router)

    @api.exception_handler(ModelConfigError)
    async def model_config_error(request: Request, exc: ModelConfigError):
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    @api.get("/api/favicon")
    def favicon():
        """Serve `WEB_FAVICON` if it exists, else the bundled default icon."""
        if WEB_FAVICON:
            custom = Path(WEB_FAVICON).expanduser()
            if custom.is_file():
                return FileResponse(custom)
            logger.warning("WEB_FAVICON %s not found; using default", custom)
        default = _WEB_DIST / "favicon.svg"
        if not default.is_file():
            raise HTTPException(status_code=404)
        return FileResponse(default)

    @api.get("/api/status")
    def plugin_status():
        result = {}
        for rec in _receivers:
            try:
                result[rec.name] = rec.status()
            except Exception as exc:
                result[rec.name] = {"status": "error", "message": str(exc)}
        from yuki_conductor import db_backup

        result["db-backup"] = db_backup.status()
        return result

    @api.get("/api/sessions")
    def list_sessions(days: int = Query(default=7, ge=1, le=365)):
        cutoff = time.time() - days * 86400
        sessions = store.list_all()
        alive_sessions = set(zellij_manager.list_sessions())
        result = []
        for s in sessions:
            # Zellij sessions use "zellij:<name>" keys — always include them
            if s["session_type"] == "zellij":
                s["slack_url"] = None
                s["alive"] = s["session_id"] in alive_sessions
                result.append(s)
                continue
            # Chat-plugin sessions use "<plugin>:<msg_id>" keys — always include them
            if s["session_type"] != "slack":
                s["slack_url"] = None
                s["alive"] = False
                result.append(s)
                continue
            # Slack sessions: filter by timestamp age
            try:
                ts_float = float(s["thread_ts"])
            except (ValueError, TypeError):
                continue
            if ts_float < cutoff:
                continue
            if s["channel_id"]:
                s["slack_url"] = _slack_thread_url(s["channel_id"], s["thread_ts"])
            else:
                s["slack_url"] = None
            result.append(s)
        result.sort(key=lambda s: s["thread_ts"], reverse=True)
        return result

    class TitleUpdate(BaseModel):
        title: str

    @api.patch("/api/sessions/{thread_ts:path}")
    def update_session_title(thread_ts: str, body: TitleUpdate):
        if not store.get(thread_ts):
            raise HTTPException(status_code=404, detail="Session not found")
        store.set_title(thread_ts, body.title)
        return {"ok": True, "title": body.title}

    class ZellijSessionCreate(BaseModel):
        name: str
        project: str
        worktree: str

    @api.post("/api/sessions/zellij")
    def create_zellij_session(body: ZellijSessionCreate):
        zellij_manager.create_session(body.name, body.worktree)
        key = store.create_zellij_session(
            zellij_session_name=body.name,
            title=body.name,
            project=body.project,
        )
        return {
            "thread_ts": key,
            "session_id": body.name,
            "session_type": "zellij",
            "project": body.project,
            "title": body.name,
        }

    @api.delete("/api/sessions/zellij/{session_key:path}")
    def delete_zellij_session(session_key: str):
        """Kill the Zellij process but keep the session record."""
        if not session_key.startswith("zellij:"):
            raise HTTPException(status_code=400, detail="Not a Zellij session")
        zellij_name = session_key[len("zellij:"):]
        zellij_manager.kill_session(zellij_name)
        return {"ok": True}

    @api.post("/api/sessions/zellij/{session_key:path}/reopen")
    def reopen_zellij_session(session_key: str):
        """Reopen a stopped Zellij session with claude --continue."""
        if not session_key.startswith("zellij:"):
            raise HTTPException(status_code=400, detail="Not a Zellij session")
        zellij_name = session_key[len("zellij:"):]
        zellij_manager.create_session(zellij_name, zellij_name, resume=True)
        return {"ok": True, "alive": True}

    @api.delete("/api/sessions/{thread_ts:path}")
    def delete_session(thread_ts: str):
        if not store.delete_session(thread_ts):
            raise HTTPException(status_code=404, detail="Session not found")
        return {"ok": True}

    # ── Project management endpoints ──────────────────────────────────────

    class ProjectCreate(BaseModel):
        name: str
        path: str

    @api.get("/api/projects")
    def list_projects():
        return project_store.list_all()

    @api.get("/api/projects/default")
    def default_project_dir():
        """Where a run with no project works: the CLAUDE_WORKING_DIR setting."""
        return {"path": CLAUDE_WORKING_DIR}

    @api.post("/api/projects")
    def add_project(body: ProjectCreate):
        project_store.add(body.name, body.path)
        return {"ok": True, "name": body.name, "path": body.path}

    class ProjectReorder(BaseModel):
        names: list[str]

    @api.put("/api/projects/order")
    def reorder_projects(body: ProjectReorder):
        project_store.reorder(body.names)
        return {"ok": True}

    class ProjectUpdate(BaseModel):
        instructions: str

    @api.patch("/api/projects/{name}")
    def update_project(name: str, body: ProjectUpdate):
        """Set the instructions appended to the system prompt of the project's runs."""
        if not project_store.set_instructions(name, body.instructions):
            raise HTTPException(status_code=404, detail="Project not found")
        return {"ok": True}

    class SparsePreset(BaseModel):
        name: str
        paths: list[str]
        is_default: bool = False

    class SparsePresets(BaseModel):
        presets: list[SparsePreset]

    @api.put("/api/projects/{name}/presets")
    def set_sparse_presets(name: str, body: SparsePresets):
        """Replace the project's sparse checkout presets with this list."""
        from yuki_conductor.taskboard import sparse

        try:
            presets = sparse.validate([p.model_dump() for p in body.presets])
        except sparse.PresetError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not project_store.set_presets(name, presets):
            raise HTTPException(status_code=404, detail="Project not found")
        return {"ok": True, "presets": presets}

    @api.get("/api/projects/{name}/dirs")
    def list_project_dirs(name: str, prefix: str = ""):
        """Directories under `prefix` on the project's `origin/<default>`, for
        the preset editor's autocomplete and its "not on the default branch" check."""
        from yuki_conductor.taskboard import sparse
        from yuki_conductor.taskboard.worktree import default_branch

        path = project_store.get_path(name)
        if path is None:
            raise HTTPException(status_code=404, detail="Project not found")
        try:
            dirs = sparse.list_dirs(path, prefix)
        except sparse.PresetError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"branch": f"origin/{default_branch(path)}", "dirs": dirs}

    @api.delete("/api/projects/{name}")
    def remove_project(name: str):
        if not project_store.remove(name):
            raise HTTPException(status_code=404, detail="Project not found")
        return {"ok": True}

    @api.get("/api/browse")
    def browse_directory(path: str = Query(default="")):
        """List directories under a given path for the folder picker."""
        import platform as _platform

        if not path:
            # Return filesystem roots
            if _platform.system() == "Windows":
                import string
                drives = []
                for letter in string.ascii_uppercase:
                    drive = f"{letter}:\\"
                    if os.path.isdir(drive):
                        drives.append({"name": f"{letter}:", "path": drive})
                return {"path": "", "parent": None, "dirs": drives}
            else:
                return {"path": "/", "parent": None, "dirs": [
                    {"name": d, "path": f"/{d}"}
                    for d in sorted(os.listdir("/"))
                    if os.path.isdir(f"/{d}") and not d.startswith(".")
                ]}

        resolved = os.path.abspath(os.path.expanduser(path))
        if not os.path.isdir(resolved):
            raise HTTPException(status_code=400, detail="Not a directory")

        parent = os.path.dirname(resolved)
        if parent == resolved:
            parent = ""  # at root

        try:
            entries = sorted(os.listdir(resolved))
        except PermissionError:
            entries = []

        dirs = []
        for e in entries:
            if e.startswith("."):
                continue
            full = os.path.join(resolved, e)
            if os.path.isdir(full):
                dirs.append({"name": e, "path": full})

        return {"path": resolved, "parent": parent, "dirs": dirs}

    if sys.platform == "win32":
        @api.websocket("/ws/terminal/{session_key:path}")
        async def terminal_websocket(websocket: WebSocket, session_key: str):
            await websocket.close(code=1011, reason="Terminal not supported on Windows")
    else:
        from yuki_conductor.pty_bridge import register_terminal_ws

        register_terminal_ws(api)

    # ── Web messaging endpoints ────────────────────────────────────────────

    class ConversationCreate(BaseModel):
        title: str | None = None
        project: str | None = None
        harness: str | None = None  # None: the default harness; fixed for the conversation's life
        model: str | None = None  # None: the harness default

    class ConversationUpdate(BaseModel):
        title: str | None = None
        project: str | None = None
        model: str | None = None  # only when sent; null returns to the harness default
        wait_for_mcp: bool = False
        skip_permissions: bool = False
        pinned: bool = False

    class MessageCreate(BaseModel):
        text: str = ""
        attachment_ids: list[str] = []

    def _conv_to_dict(c, hb=True) -> dict:
        """`hb`: the conversation's heartbeat if the caller has it (None:
        none); True looks it up."""
        if hb is True:
            hb = heartbeat_store.store.get(CONVERSATION, c.id)
        return {
            "id": c.id,
            "platform": c.platform,
            "title": c.title,
            "project": c.project,
            "claude_session_id": c.claude_session_id,
            "harness": c.harness,
            "model": c.model,
            "wait_for_mcp": bool(c.wait_for_mcp),
            "skip_permissions": bool(c.skip_permissions),
            "pinned_at": c.pinned_at,
            "created_at": c.created_at,
            "updated_at": c.updated_at,
            "heartbeat": heartbeat.serialize(hb),
        }

    @api.get("/api/conversations")
    def list_conversations(platform: str | None = Query(default="web")):
        beats = {hb.target_id: hb for hb in heartbeat_store.store.list_all(CONVERSATION)}
        return [
            _conv_to_dict(c, beats.get(c.id))
            for c in conv_store.list_conversations(platform=platform)
        ]

    @api.get("/api/search")
    def search_conversations(
        q: str = Query(default=""),
        limit: int = Query(default=20, ge=1, le=100),
    ):
        """Keyword search over web conversations, one hit per conversation.

        `snippet` marks each matched term with `\\x02`…`\\x03`.
        """
        return [asdict(hit) for hit in conv_store.search(q, limit=limit)]

    @api.get("/api/harnesses/{name}/icon")
    def harness_icon(name: str):
        from yuki_conductor.config import WORKSPACE_DIR

        if name in HARNESSES and getattr(HARNESSES[name], "manages_provider", False):
            icon = WORKSPACE_DIR / "icons" / f"{name}.png"
            if icon.is_file():
                return FileResponse(icon, media_type="image/png")
        raise HTTPException(status_code=404, detail="No harness icon")

    @api.get("/api/harnesses")
    def list_harnesses():
        """Harnesses enabled here (the HARNESSES setting); `default` is preselected.

        `available` additionally says whether the CLI is on PATH, so an enabled
        harness whose binary is missing isn't offered either.
        """
        return {
            "default": default_harness(),
            "harnesses": [
                {
                    "name": h.name,
                    "label": h.label,
                    "available": shutil.which(h.bin) is not None,
                    "default_model": h.default_model(),
                    "default_label": h.default_label(),
                    "models": [asdict(m) for m in h.models()],
                }
                for h in HARNESSES.values()
            ],
        }

    @api.post("/api/conversations")
    def create_conversation(body: ConversationCreate):
        harness = body.harness or default_harness()
        if harness not in HARNESSES:
            raise HTTPException(
                status_code=400, detail=f"Harness {harness!r} isn't enabled on this machine"
            )
        model = (body.model or "").strip() or None
        if model:
            try:
                load_harness_models(harness).resolve(model)
            except ModelConfigError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
        conv = conv_store.create_conversation(
            platform="web", title=body.title, project=body.project, harness=harness
        )
        if model:
            conv_store.set_model(conv.id, model)
            conv = conv_store.get_conversation(conv.id)
        return _conv_to_dict(conv)

    @api.get("/api/conversations/recent-setups")
    def recent_conversation_setups():
        """The last five (harness, project, model) combinations, for the chat's
        Recent button. Registered before `/api/conversations/{conv_id}`."""
        return conv_store.recent_setups()

    @api.post("/api/tasks/{task_id}/conversation", status_code=201)
    def start_task_conversation(task_id: int):
        """A web conversation set up like the task's runs: same project,
        harness, model, Wait for MCP and Skip Permissions. It starts empty;
        the browser prefills the first message."""
        from yuki_conductor.taskboard import actions
        from yuki_conductor.taskboard.actions import BoardError

        try:
            task = actions.get(task_id)
        except BoardError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from None
        if task.harness not in HARNESSES:
            raise HTTPException(
                status_code=400,
                detail=f"Harness {task.harness!r} isn't enabled on this machine",
            )
        conv = conv_store.create_conversation(
            platform="web", project=task.project, harness=task.harness
        )
        if task.model:
            conv_store.set_model(conv.id, task.model)
        if task.wait_for_mcp:
            conv_store.set_wait_for_mcp(conv.id, True)
        if task.skip_permissions:
            conv_store.set_skip_permissions(conv.id, True)
        return _conv_to_dict(conv_store.get_conversation(conv.id))

    @api.get("/api/conversations/{conv_id}")
    def get_conversation(conv_id: str):
        conv = conv_store.get_conversation(conv_id)
        if not conv or conv.archived_at is not None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        return _conv_to_dict(conv)

    @api.patch("/api/conversations/{conv_id}")
    def update_conversation(conv_id: str, body: ConversationUpdate):
        if conv_store.get_conversation(conv_id) is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        # The next turn runs on the new model; a resumed session carries on with it.
        if "model" in body.model_fields_set:
            selected = (body.model or "").strip() or None
            conv = conv_store.get_conversation(conv_id)
            if selected:
                try:
                    load_harness_models(conv.harness).resolve(selected)
                except ModelConfigError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from None
            conv_store.set_model(conv_id, selected)
        if "wait_for_mcp" in body.model_fields_set:
            conv_store.set_wait_for_mcp(conv_id, body.wait_for_mcp)
        if "skip_permissions" in body.model_fields_set:
            conv_store.set_skip_permissions(conv_id, body.skip_permissions)
        if "pinned" in body.model_fields_set:
            conv_store.set_pinned(conv_id, body.pinned)
        if body.title is not None or body.project is not None:
            conv_store.update_conversation(conv_id, title=body.title, project=body.project)
        # Mirror title into the legacy session store so the Sessions tab matches.
        if body.title and store.get(conv_id) is not None:
            store.set_title(conv_id, body.title)
        return _conv_to_dict(conv_store.get_conversation(conv_id))

    @api.post("/api/conversations/{conv_id}/archive")
    def archive_conversation(conv_id: str):
        """Hide a conversation from every web view; its rows stay in the DB."""
        if not conv_store.archive_conversation(conv_id):
            raise HTTPException(status_code=404, detail="Conversation not found")
        conv_store.take_queued(conv_id)
        heartbeat.target_gone(CONVERSATION, conv_id)
        return {"ok": True}

    @api.delete("/api/conversations/{conv_id}")
    def delete_conversation(conv_id: str):
        if not conv_store.delete_conversation(conv_id):
            raise HTTPException(status_code=404, detail="Conversation not found")
        store.delete_session(conv_id)
        heartbeat.target_gone(CONVERSATION, conv_id)
        return {"ok": True}

    @api.get("/api/chat/conversations/statuses")
    def get_conversation_statuses():
        return conv_store.get_all_statuses()

    class StatusUpdate(BaseModel):
        status: str

    @api.put("/api/chat/conversations/{conv_id}/status")
    def set_conversation_status(conv_id: str, body: StatusUpdate):
        if body.status not in ("unread", "read", "done"):
            raise HTTPException(status_code=400, detail="Invalid status")
        if not conv_store.set_status(conv_id, body.status):
            raise HTTPException(status_code=404, detail="Conversation not found")
        return {"ok": True}

    @api.get("/api/conversations/{conv_id}/messages")
    def list_messages(
        conv_id: str,
        before: float | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=500),
    ):
        conv = conv_store.get_conversation(conv_id)
        if not conv or conv.archived_at is not None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        msgs = conv_store.list_messages(conv_id, before=before, limit=limit)
        return [serialize_message(m) for m in msgs]

    @api.post("/api/conversations/{conv_id}/messages", status_code=201)
    def post_message(conv_id: str, body: MessageCreate):
        conv = conv_store.get_conversation(conv_id)
        if not conv:
            raise HTTPException(status_code=404, detail="Conversation not found")
        if not body.text.strip() and not body.attachment_ids:
            raise HTTPException(status_code=400, detail="Empty message")
        attachments = _stored_attachments(body.attachment_ids)
        with _turns_lock:
            _turns[conv_id] = _turns.get(conv_id, 0) + 1
        return serialize_message(_launch_turn(conv, body.text, attachments))

    @api.get("/api/chat/queued")
    def get_queued():
        """Every conversation's queued messages: {conv_id: [item, ...]}."""
        out: dict[str, list[dict]] = {}
        for item in conv_store.list_queued():
            out.setdefault(item.conversation_id, []).append(serialize_queued(item))
        return out

    @api.post("/api/conversations/{conv_id}/queue", status_code=201)
    def queue_message(conv_id: str, body: MessageCreate):
        """Queue a message for when the conversation's turn ends.

        With no web turn running it goes out at once, so a client that still
        thought the conversation busy doesn't strand it.
        """
        conv = conv_store.get_conversation(conv_id)
        if not conv or conv.archived_at is not None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        if not body.text.strip() and not body.attachment_ids:
            raise HTTPException(status_code=400, detail="Empty message")
        attachments = _stored_attachments(body.attachment_ids)
        item = conv_store.queue_message(conv_id, body.text, attachments)
        _broadcast_queue(conv_id)
        drain_queue(conv_id)
        return serialize_queued(item)

    @api.delete("/api/conversations/{conv_id}/queue/{item_id}")
    def unqueue_message(conv_id: str, item_id: str):
        """Take a queued message back; 404 once it's been sent."""
        item = conv_store.unqueue_message(conv_id, item_id)
        if item is None:
            raise HTTPException(status_code=404, detail="Not queued")
        _broadcast_queue(conv_id)
        return serialize_queued(item)

    class PushMessage(BaseModel):
        conversation_id: str | None = None
        text: str = ""
        title: str | None = None
        # Absolute paths on this machine; the daemon and the run share a disk.
        attachments: list[str] = []

    @api.post("/api/push")
    def push_message(body: PushMessage):
        """Deliver an out-of-band assistant message to a conversation.

        Backs the `yuki-conductor send` CLI, which is how a spawned Claude run
        (a cron task, a long-running agent) talks back to the user without
        being the reply to an in-flight turn. The message goes through the
        owning platform's `send`, the same path a normal reply takes, so web
        and Slack threads both work and attachments are delivered natively.
        """
        if not body.text.strip() and not body.attachments:
            raise HTTPException(status_code=400, detail="Empty message")

        attachments: list[Attachment] = []
        for raw in body.attachments:
            path = Path(raw)
            if not path.is_absolute() or not path.is_file():
                raise HTTPException(status_code=400, detail=f"Not a file: {raw}")
            attachments.append(Attachment(filename=path.name, local_path=path))

        if body.conversation_id is None:
            conv_id = conv_store.create_conversation(
                platform="web", title=body.title or body.text[:80] or attachments[0].filename
            ).id
            platform = WebPlatform(conv_store, ws_manager)
            created = True
        else:
            conv_id = body.conversation_id
            platform = platform_for(conv_id)
            if platform is None:
                raise HTTPException(status_code=404, detail="Conversation not found")
            created = False

        # Mark the text itself, not just the WS payload: `pushed` is not
        # persisted, so on reload a push would be indistinguishable from a
        # reply Claude actually made to something the user said.
        text = f"{body.text.rstrip()}\n\n{PUSH_MARKER}" if body.text.strip() else PUSH_MARKER
        platform.send(conv_id, OutgoingMessage(text=text, attachments=attachments, pushed=True))
        return {
            "ok": True,
            "conversation_id": conv_id,
            "platform": platform.name,
            "created": created,
        }

    # ── Browser notifications (Web Push) ──────────────────────────────────

    class WebPushKeys(BaseModel):
        p256dh: str
        auth: str

    class WebPushSubscription(BaseModel):
        """A browser `PushSubscription`, as `subscription.toJSON()` serializes it."""

        endpoint: str
        keys: WebPushKeys

    class WebPushEndpoint(BaseModel):
        endpoint: str

    @api.get("/api/webpush/key")
    def webpush_key():
        return {"public_key": web_push.public_key()}

    @api.post("/api/webpush/subscriptions")
    def webpush_subscribe(body: WebPushSubscription, request: Request):
        web_push.subscriptions.add(
            body.endpoint,
            body.keys.p256dh,
            body.keys.auth,
            user_agent=request.headers.get("user-agent"),
        )
        return {"ok": True}

    @api.post("/api/webpush/unsubscribe")
    def webpush_unsubscribe(body: WebPushEndpoint):
        return {"ok": True, "removed": web_push.subscriptions.remove(body.endpoint)}

    # ── Apple push (APNs) devices, registered by the iOS / macOS apps ─────

    @api.post("/api/apns/devices", status_code=204)
    async def apns_register(request: Request):
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("body must be a JSON object")
            apns.register(body, apns.load_settings().topics)
        except ValueError as exc:  # includes JSONDecodeError
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return Response(status_code=204)

    @api.delete("/api/apns/devices", status_code=204)
    async def apns_unregister(request: Request):
        try:
            body = await request.json()
            apns.unregister(body.get("token") if isinstance(body, dict) else None)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return Response(status_code=204)

    # ── Automations (cron) endpoints ──────────────────────────────────────

    def _task_to_dict(task, *, include_runs: bool = False) -> dict:
        from yuki_conductor.cron_config import describe_schedule, next_fire_times

        data = {
            "name": task.name,
            "label": task.label,
            "display_name": task.display_name,
            "description": task.description,
            "schedule": task.schedule,
            "schedule_text": describe_schedule(task.schedule),
            # A paused task has no upcoming firings — showing them would lie.
            "next_runs": [] if task.paused else next_fire_times(task.schedule, 3),
            "prompt": task.prompt,
            "chat_app": task.chat_app,
            "origin_conversation": task.origin_conversation,
            "paused": task.paused,
            "active": True,
        }
        _attach_runs(data, task.name, include_runs=include_runs)
        return data

    def _removed_to_dict(name: str, *, include_runs: bool = False) -> dict:
        """A task that only exists as run history — deleted from cron.yaml."""
        data = {
            "name": name,
            "label": name,
            "display_name": None,
            "description": "",
            "schedule": "",
            "schedule_text": "Removed from cron.yaml",
            "next_runs": [],
            "prompt": "",
            "chat_app": None,
            "origin_conversation": None,
            "paused": False,
            "active": False,
        }
        _attach_runs(data, name, include_runs=include_runs)
        return data

    def _attach_runs(data: dict, name: str, *, include_runs: bool) -> None:
        last = cron_run_store.last_run(name)
        data["last_run"] = last
        data["running"] = bool(last and last["status"] == "running")
        if include_runs:
            data["runs"] = cron_run_store.list_runs(name)

    @api.get("/api/automations")
    def list_automations():
        from yuki_conductor.cron_config import load_tasks

        defined = load_tasks()
        tasks = [_task_to_dict(t) for t in defined]
        # A task deleted from the YAML keeps its history, so it stays visible —
        # marked inactive and parked below every live task.
        known = {t.name for t in defined}
        removed = [
            _removed_to_dict(n) for n in cron_run_store.task_names() if n not in known
        ]

        def recency(t: dict) -> float:
            return t["last_run"]["started_at"] if t["last_run"] else 0.0

        # Most recently run first; never-run tasks sink to the bottom.
        tasks.sort(key=recency, reverse=True)
        removed.sort(key=recency, reverse=True)
        return tasks + removed

    @api.get("/api/automations/{name}")
    def get_automation(name: str):
        from yuki_conductor.cron_config import load_tasks

        task = next((t for t in load_tasks() if t.name == name), None)
        if task is not None:
            return _task_to_dict(task, include_runs=True)
        # Still openable while it has history to show; 404 once that's gone too.
        if cron_run_store.last_run(name):
            return _removed_to_dict(name, include_runs=True)
        raise HTTPException(status_code=404, detail="Automation not found")

    class AutomationUpdate(BaseModel):
        display_name: str | None = None
        paused: bool | None = None

    @api.patch("/api/automations/{name}")
    def update_automation(name: str, body: AutomationUpdate):
        """Write editable fields (`display_name`, `paused`) back into cron.yaml."""
        from yuki_conductor.cron_config import load_tasks, set_task_field

        # Only fields actually present in the request body are touched, so a
        # pause toggle doesn't clobber the label and vice versa.
        sent = body.model_fields_set
        edits: list[tuple[str, str | bool | None]] = []
        if "display_name" in sent:
            # An empty rename clears the override, falling back to the derived label.
            edits.append(("display_name", (body.display_name or "").strip() or None))
        if "paused" in sent:
            # Resuming drops the key entirely rather than writing `paused: false`.
            edits.append(("paused", True if body.paused else None))

        for field, value in edits:
            if not set_task_field(name, field, value):
                raise HTTPException(status_code=404, detail="Automation not found")

        task = next((t for t in load_tasks() if t.name == name), None)
        if task is None:
            raise HTTPException(status_code=404, detail="Automation not found")
        return _task_to_dict(task)

    @api.post("/api/automations/{name}/run")
    def run_automation(name: str):
        """Fire an automation immediately, off-schedule."""
        from yuki_conductor.cron_scheduler import trigger_task

        if cron_run_store.is_running(name):
            raise HTTPException(status_code=409, detail="Automation is already running")
        if not trigger_task(name):
            raise HTTPException(status_code=404, detail="Automation not found")
        return {"ok": True}

    @api.get("/api/automations/{name}/runs")
    def list_automation_runs(name: str, limit: int = Query(default=30, ge=1, le=30)):
        return cron_run_store.list_runs(name, limit=limit)

    _upload_default = File(...)

    @api.post("/api/uploads")
    async def upload_file(file: UploadFile = _upload_default):
        import uuid

        file_id = uuid.uuid4().hex
        dest_dir = WEB_UPLOADS_DIR / file_id
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / (file.filename or "upload.bin")
        with open(dest, "wb") as out:
            while chunk := await file.read(1024 * 1024):
                out.write(chunk)
        return {
            "id": file_id,
            "filename": dest.name,
            "url": f"/api/files/{file_id}",
            "mime_type": file.content_type,
        }

    @api.get("/api/files/{file_id}/markdown")
    def get_markdown_file(file_id: str):
        path = resolve_file(file_id)
        if path is None or path.suffix.lower() not in MARKDOWN_SUFFIXES:
            raise HTTPException(status_code=404, detail="Markdown file not found")
        return {"filename": path.name, "text": path.read_text(encoding="utf-8-sig", errors="replace")}

    @api.get("/api/files/{file_id}")
    def get_file(file_id: str, download: bool = False, raw: bool = False):
        """Open Markdown in the document viewer; serve other files inline.
        `?raw=1` serves the original and `?download=1` downloads it.

        Documents that can run script (HTML, SVG, XML) are served under a CSP
        sandbox, which gives them an opaque origin of their own: an agent's
        HTML page can run its scripts but can't call this API as the app.
        """
        path = resolve_file(file_id)
        if path is None:
            raise HTTPException(status_code=404, detail="File not found")
        if path.suffix.lower() in MARKDOWN_SUFFIXES and not (download or raw):
            return RedirectResponse(url=f"/?file={file_id}", status_code=307)
        headers = {}
        if path.suffix.lower() in SCRIPTABLE_SUFFIXES:
            headers["Content-Security-Policy"] = FILE_SANDBOX_CSP
        return FileResponse(
            str(path),
            filename=path.name,
            content_disposition_type="attachment" if download else "inline",
            headers=headers,
        )

    @api.get("/api/chat/processing")
    def get_processing():
        return ws_manager.get_processing()

    @api.get("/api/conversations/{conv_id}/steps")
    def get_steps(conv_id: str):
        """A conversation's buffered intermediate steps.

        A browser opening a conversation, or reconnecting, calls this to replay
        the step stream it missed; steps are memory-only, kept for the
        in-flight turn and the last finished one. Per conversation, since one
        long run's buffer is tens of kilobytes.
        """
        return ws_manager.get_steps(conv_id)

    @api.post("/api/conversations/{conv_id}/cancel")
    def cancel_conversation(conv_id: str):
        """Stop the running Claude process for a conversation."""
        if not cancel_process(conv_id):
            raise HTTPException(status_code=404, detail="No active process for this conversation")
        return {"ok": True}

    @api.get("/api/chat/conversations/usage")
    def get_all_usage():
        """Return aggregated token usage and cost per conversation."""
        return conv_store.get_all_conversation_usage()

    # ---------------------------------------------------------------- plugins

    def _plugin_to_dict(desc) -> dict:
        return {
            "name": desc.name,
            "description": desc.description,
            "version": desc.version,
            "source": desc.source,
            "path": str(desc.path) if desc.path else None,
            "enabled": desc.enabled,
            "builtin": desc.builtin,
            "channels": desc.channel_names,
            "skill_dirs": [str(p) for p in desc.skill_dirs],
            "cli_entry": desc.cli_entry,
            "status": desc.status,
            "error": desc.error,
        }

    @api.get("/api/plugins")
    def list_plugins():
        """Every known plugin, plus how channel enablement is currently resolved."""
        from yuki_conductor.config import channels, channels_override
        from yuki_conductor.plugins import discover_plugins

        override = channels_override()
        return {
            "plugins": [_plugin_to_dict(d) for d in discover_plugins()],
            "active_channels": channels(),
            "channels_override": override,
            "restart_required": _restart_required["value"],
        }

    class PluginAdd(BaseModel):
        path: str

    @api.post("/api/plugins", status_code=201)
    def add_plugin(body: PluginAdd):
        """Register a local plugin directory, disabled by default."""
        from yuki_conductor.plugin_config import add_plugin as write_plugin
        from yuki_conductor.plugin_config import load_records
        from yuki_conductor.plugins import MANIFEST_NAME, read_manifest

        path = Path(body.path.strip()).expanduser()
        if not path.is_dir():
            raise HTTPException(status_code=400, detail=f"Not a directory: {path}")
        try:
            manifest = read_manifest(path)
        except FileNotFoundError:
            raise HTTPException(
                status_code=400, detail=f"No {MANIFEST_NAME} in {path}"
            ) from None
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Bad manifest: {exc}") from None

        name = manifest["name"]
        if any(r.name == name for r in load_records()):
            raise HTTPException(
                status_code=409, detail=f"Plugin {name!r} is already registered"
            )

        write_plugin(name, path)
        _mark_restart_required()
        return {"name": name, "restart_required": True}

    class PluginUpdate(BaseModel):
        enabled: bool

    @api.patch("/api/plugins/{name}")
    def update_plugin(name: str, body: PluginUpdate):
        from yuki_conductor.plugin_config import ensure_file, set_plugin_field

        ensure_file()
        if not set_plugin_field(name, "enabled", body.enabled):
            raise HTTPException(status_code=404, detail="Plugin not found in registry")
        _mark_restart_required()
        return {"name": name, "enabled": body.enabled, "restart_required": True}

    @api.delete("/api/plugins/{name}")
    def delete_plugin(name: str):
        from yuki_conductor.plugin_config import load_records, remove_plugin

        record = next((r for r in load_records() if r.name == name), None)
        if record is None:
            raise HTTPException(status_code=404, detail="Plugin not found in registry")
        if record.builtin:
            raise HTTPException(
                status_code=400, detail="Built-in plugins can only be disabled"
            )
        remove_plugin(name)
        _mark_restart_required()
        return {"ok": True, "restart_required": True}

    @api.post("/api/daemon/restart", status_code=202)
    def restart_daemon():
        """Restart the daemon out-of-process.

        The web server runs *inside* the daemon, so the restart must be
        detached before it kills anything — otherwise it kills its own caller
        mid-response. Returns immediately; the frontend polls /api/daemon
        until the boot id changes.
        """
        from yuki_conductor.daemon import spawn_detached_restart

        try:
            spawn_detached_restart()
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from None
        _clear_restart_required()
        return {"ok": True, "restarting": True, "boot_id": BOOT_ID}

    @api.get("/api/daemon")
    def daemon_info():
        return {"boot_id": BOOT_ID}

    @api.get("/api/update")
    def check_update():
        """Fetch origin and list the upstream commits this checkout lacks.

        `running` counts the agent runs in flight by kind, since updating
        restarts the daemon and kills them; the popup waits until it's empty.
        """
        from yuki_conductor import updater
        from yuki_conductor.harness.process import running_runs

        try:
            return {**updater.check().to_dict(), "running": running_runs()}
        except updater.UpdateError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None

    @api.post("/api/update", status_code=202)
    def apply_update():
        """Rebase onto the upstream and restart, if there was anything to pull.

        `restarting: false` means the checkout was already up to date.
        """
        from yuki_conductor import updater
        from yuki_conductor.daemon import spawn_detached_restart

        try:
            status = updater.apply()
        except updater.UpdateError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        if status.behind == 0:
            return {"ok": True, "restarting": False, **status.to_dict()}
        try:
            spawn_detached_restart()
        except Exception as exc:
            raise HTTPException(
                status_code=500, detail=f"Updated, but restart failed: {exc}"
            ) from None
        _clear_restart_required()
        return {
            "ok": True,
            "restarting": True,
            "boot_id": BOOT_ID,
            **status.to_dict(),
        }

    @api.post("/api/admin/rebuild")
    def admin_rebuild():
        """Rebuild the frontend and notify all connected clients to reload."""
        from yuki_conductor.config import build_web_frontend

        success = build_web_frontend()
        if not success:
            raise HTTPException(status_code=500, detail="Frontend build failed")
        ws_manager.broadcast_all({"type": "reload"})
        return {"ok": True}

    @api.websocket("/ws/chat")
    async def chat_ws(websocket: WebSocket):
        await websocket.accept()
        loop = asyncio.get_event_loop()
        ws_manager.add(websocket, loop)
        try:
            while True:
                # The client pings to prove the path through the tunnel relay
                # is still alive; a socket can look open on its end long after
                # the relay or the devbox dropped it.
                if await websocket.receive_text() == "ping":
                    await websocket.send_json({"type": "pong"})
        except WebSocketDisconnect:
            pass
        finally:
            ws_manager.remove(websocket)

    @api.get("/read/{conv_id}/{msg_id}", response_class=HTMLResponse)
    def reader_page(conv_id: str, msg_id: str):
        """One reply as a plain article page for Safari Reader; `last` = latest reply."""
        conv = conv_store.get_conversation(conv_id)
        if conv is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        if msg_id == "last":
            msg = conv_store.latest_message(conv_id, "assistant")
        else:
            msg = conv_store.get_message(conv_id, msg_id)
        if msg is None:
            raise HTTPException(status_code=404, detail="Message not found")
        return render_reader_page(msg, conv.title)

    return api


class _FrontendFiles(StaticFiles):
    """StaticFiles with cache headers suited to a Vite build.

    Hashed files under `assets/` never change, so they're cached forever.
    Everything else — above all `index.html`, which names the current hashes —
    is `no-store`. Without it, an iOS home-screen web app keeps serving a stale
    `index.html` heuristically and never picks up a rebuild.
    """

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        # `path` uses the OS separator: `assets\index-….js` on Windows.
        if Path(path).parts[:1] == ("assets",):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "no-store"
        return response


def mount_static(api: FastAPI) -> None:
    """Mount the React frontend static files. Call after all API routes are registered."""
    if _WEB_DIST.is_dir():
        api.mount("/", _FrontendFiles(directory=str(_WEB_DIST), html=True), name="static")


# Module-level app for `uvicorn yuki_conductor.web_server:app`
app = create_api()
mount_static(app)


def start_web_server() -> FastAPI:
    """Start the web server in a daemon thread (non-blocking). Returns the app."""
    app = create_api()
    drain_all_queues()

    def _run():
        uvicorn.run(app, host=WEB_HOST, port=WEB_PORT, log_level="info")

    thread = threading.Thread(target=_run, daemon=True, name="web-server")
    thread.start()
    logger.info(f"Web server started on {WEB_HOST}:{WEB_PORT}")
    return app
