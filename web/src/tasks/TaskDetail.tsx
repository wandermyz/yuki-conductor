import { Fragment, useCallback, useEffect, useRef, useState } from "react";
import { uploadFile } from "../chat/api";
import type { AttachmentRef, StreamStep } from "../chat/api";
import { SessionIdModal } from "../chat/Chat";
import { HarnessIcon, StepList } from "../chat/shared";
import { FileAttachment } from "../FileAttachment";
import Markdown from "../Markdown";
import { imageMarkers, insertAt, pastedFiles, withoutMarker } from "../paste";
import {
  archiveTask,
  cancelTask,
  queueTask,
  commentOnTask,
  deleteTaskComment,
  editTask,
  markTaskDone,
  refreshTaskPr,
  reopenTask,
  moveTaskToTop,
  retryCleanup,
  startTaskConversation,
  taskConversationPrompt,
} from "./api";
import type { TaskAttachment, TaskComment, TaskDetail as Detail } from "./api";
import { PrMarker, StatusBadge } from "./common";
import { HeartbeatChip } from "../heartbeat/Heartbeat";
import { loadCommentDraft, saveCommentDraft } from "./draft";
import { formatWhen } from "./format";

const IMAGE_RE = /\.(png|jpe?g|gif|webp|svg)$/i;

interface MenuItem {
  label: string;
  onClick: () => void;
  danger?: boolean;
  disabled?: boolean;
  /** A checkbox item: drawn ☑ / ☐. */
  checked?: boolean;
  title?: string;
  /** A divider goes above it. */
  divided?: boolean;
}

/** The detail bar's "⋯" menu; shares the chat menu's look. */
function TaskMenu({ items, onClose }: { items: MenuItem[]; onClose: () => void }) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const handler = (e: MouseEvent) => {
      if (ref.current && !ref.current.parentElement?.contains(e.target as Node)) onClose();
    };
    document.addEventListener("mousedown", handler);
    return () => document.removeEventListener("mousedown", handler);
  }, [onClose]);
  return (
    <div className="conv-menu task-menu" ref={ref} role="menu">
      {items.map((item) => (
        <Fragment key={item.label}>
          {item.divided && <div className="conv-menu-divider" />}
          <button
            role={item.checked === undefined ? "menuitem" : "menuitemcheckbox"}
            aria-checked={item.checked}
            title={item.title}
            className={`conv-menu-item${item.danger ? " conv-menu-item-danger" : ""}`}
            disabled={item.disabled}
            onClick={() => {
              onClose();
              item.onClick();
            }}
          >
            {item.checked !== undefined && <span aria-hidden="true">{item.checked ? "☑ " : "☐ "}</span>}
            {item.label}
          </button>
        </Fragment>
      ))}
    </div>
  );
}

function Attachments({ items }: { items: TaskAttachment[] }) {
  if (!items.length) return null;
  return (
    <div className="task-attachments">
      {items.map((a) =>
        IMAGE_RE.test(a.filename) ? (
          <a key={a.path} href={a.url} target="_blank" rel="noreferrer">
            <img src={a.url} alt={a.filename} />
          </a>
        ) : (
          <FileAttachment key={a.path} url={a.url} filename={a.filename} />
        ),
      )}
    </div>
  );
}

function authorLabel(c: TaskComment, harness: string): React.ReactNode {
  switch (c.author) {
    case "user":
      return "You";
    case "agent":
      return (
        <>
          <HarnessIcon name={harness} /> Agent
        </>
      );
    case "github":
      return c.external_url ? (
        <a href={c.external_url} target="_blank" rel="noreferrer">
          {c.external_author ?? "GitHub"} on GitHub
        </a>
      ) : (
        `${c.external_author ?? "GitHub"} on GitHub`
      );
    default:
      return "System";
  }
}

/** Turn selected text into a Markdown quote block. */
function quoteBlock(text: string): string {
  return (
    text
      .trim()
      .split("\n")
      .map((l) => `> ${l}`)
      .join("\n") + "\n\n"
  );
}

interface QuoteTarget {
  text: string;
  commentId: number | null; // null: the task body
  top: number;
  left: number;
}

/**
 * Watch text selections inside the timeline. A selection that sits within a
 * single comment (or the task body) offers a floating "Quote" button.
 */
function useQuoteSelection(container: React.RefObject<HTMLDivElement | null>) {
  const [target, setTarget] = useState<QuoteTarget | null>(null);

  useEffect(() => {
    const onChange = () => {
      const sel = window.getSelection();
      const root = container.current;
      if (!sel || sel.isCollapsed || !root || !sel.rangeCount) {
        setTarget(null);
        return;
      }
      const range = sel.getRangeAt(0);
      const host = (n: Node | null) =>
        (n instanceof Element ? n : n?.parentElement)?.closest<HTMLElement>("[data-quote-id]");
      const start = host(range.startContainer);
      if (!start || start !== host(range.endContainer) || !root.contains(start)) {
        setTarget(null);
        return;
      }
      const rect = range.getBoundingClientRect();
      const box = root.getBoundingClientRect();
      const id = start.dataset.quoteId!;
      setTarget({
        text: sel.toString(),
        commentId: id === "body" ? null : Number(id),
        top: rect.bottom - box.top + root.scrollTop + 6,
        left: Math.min(Math.max(rect.left - box.left, 0), box.width - 90),
      });
    };
    document.addEventListener("selectionchange", onChange);
    return () => document.removeEventListener("selectionchange", onChange);
  }, [container]);

  return [target, () => setTarget(null)] as const;
}

/** A search hit to scroll to and flash: a comment, or (null) the description.
 *  `n` makes each click a new request, so clicking the same hit scrolls again. */
export interface Highlight {
  taskId: number;
  commentId: number | null;
  n: number;
}

export default function TaskDetail({
  task,
  steps,
  running,
  highlight,
  onBack,
  onEdit,
  onOpenTask,
  onArchived,
  onChanged,
  visible,
}: {
  task: Detail;
  steps: StreamStep[];
  running: boolean;
  highlight: Highlight | null;
  onBack: () => void;
  onEdit: () => void;
  onOpenTask: (id: number) => void;
  onArchived: () => void;
  onChanged: () => void;
  /** False while another tab is showing: the view stays mounted, hidden. */
  visible: boolean;
}) {
  // The composer is kept per task (this view is keyed by task id), so a
  // comment in progress survives switching tasks and a reload.
  const [saved] = useState(() => loadCommentDraft(task.id));
  const [draft, setDraft] = useState(saved?.text ?? "");
  const [quoteId, setQuoteId] = useState<number | null>(saved?.quoteId ?? null);
  const [uploads, setUploads] = useState<AttachmentRef[]>(saved?.uploads ?? []);
  useEffect(() => {
    saveCommentDraft(task.id, { text: draft, quoteId, uploads });
  }, [task.id, draft, quoteId, uploads]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [showSession, setShowSession] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  const closeMenu = useCallback(() => setMenuOpen(false), []);
  const [refreshingPr, setRefreshingPr] = useState(false);
  const timelineRef = useRef<HTMLDivElement>(null);
  const composerRef = useRef<HTMLTextAreaElement>(null);
  const [quoteTarget, clearQuote] = useQuoteSelection(timelineRef);

  // Follow new comments and live steps, unless the user has scrolled up to
  // read. A newly opened task starts at the bottom, where the latest is.
  const followRef = useRef(true);
  useEffect(() => {
    followRef.current = true;
  }, [task.id]);
  useEffect(() => {
    const el = timelineRef.current;
    if (el && visible && followRef.current) el.scrollTop = el.scrollHeight;
  }, [task.id, task.comments.length, steps.length, running, visible]);
  const scrollToComment = useCallback((id: number | "body") => {
    const el = timelineRef.current?.querySelector<HTMLElement>(`[data-quote-id="${id}"]`);
    if (!el) return;
    el.scrollIntoView({ behavior: "smooth", block: "center" });
    el.classList.add("task-comment-flash");
    setTimeout(() => el.classList.remove("task-comment-flash"), 1500);
  }, []);

  // Scroll a search hit into view. Declared after the follow-the-bottom
  // effect above, so it wins when the task has just opened.
  const scrolledFor = useRef<number | null>(null);
  useEffect(() => {
    if (!highlight || scrolledFor.current === highlight.n) return;
    scrolledFor.current = highlight.n;
    followRef.current = false;
    scrollToComment(highlight.commentId ?? "body");
  }, [highlight, scrollToComment]);
  const onTimelineScroll = () => {
    const el = timelineRef.current;
    if (el) followRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 120;
  };

  const act = useCallback(
    async (fn: () => Promise<unknown>) => {
      setError(null);
      try {
        await fn();
        onChanged();
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e));
      }
    },
    [onChanged],
  );

  // Archived tasks never come back in the UI; they stay in the DB. The
  // server removes the worktree and branches first, and refuses if it can't.
  const archive = async () => {
    if (!confirm("Archive this task? Its worktree and branches are removed, and it disappears from the board.")) return;
    setBusy(true);
    setError(null);
    try {
      await archiveTask(task.id);
      onArchived();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      onChanged(); // show the cleanup error, if that's what failed
    }
    setBusy(false);
  };

  // A chat set up like the task's runs, opened with a first message about
  // the task waiting in its composer (the chat keeps drafts per conversation).
  const startConversation = async () => {
    setError(null);
    try {
      const conv = await startTaskConversation(task.id);
      localStorage.setItem(`draft:${conv.id}`, taskConversationPrompt(task));
      window.location.hash = `chat/${conv.id}`;
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  };

  const refreshPr = async () => {
    setRefreshingPr(true);
    await act(() => refreshTaskPr(task.id));
    setRefreshingPr(false);
  };

  // Only a comment of yours the agent hasn't been sent yet; the server
  // refuses once a turn has picked it up.
  const deleteComment = (commentId: number) => {
    if (!confirm("Delete this pending comment?")) return;
    if (quoteId === commentId) setQuoteId(null);
    act(() => deleteTaskComment(task.id, commentId));
  };

  const quote = (text: string, commentId: number | null) => {
    setDraft((cur) => (cur && !cur.endsWith("\n") ? `${cur}\n\n` : cur) + quoteBlock(text));
    setQuoteId(commentId);
    clearQuote();
    window.getSelection()?.removeAllRanges();
    composerRef.current?.focus();
  };

  const send = async () => {
    if (!draft.trim() && !uploads.length) return;
    setBusy(true);
    await act(async () => {
      await commentOnTask(task.id, draft, quoteId, uploads.map((u) => u.id));
      setDraft("");
      setQuoteId(null);
      setUploads([]);
    });
    setBusy(false);
  };

  /** Upload `files`; pasted images also get an inline marker at `markerAt`. */
  const addFiles = async (files: File[], markerAt?: number) => {
    try {
      const added = await Promise.all(files.map(uploadFile));
      setUploads((cur) => [...cur, ...added]);
      if (markerAt !== undefined) setDraft((cur) => insertAt(cur, markerAt, imageMarkers(added)));
    } catch (e) {
      setError(String(e));
    }
  };


  // Waiting on its dependencies (never picked up), not on its heartbeat.
  const waitsOnDependencies = task.status === "waiting" && task.started_at === null;
  const composerHint =
    task.status === "in_progress"
      ? "The agent is working. Your comment will reach it when this turn ends."
      : task.status === "done"
        ? "This task is done. Comments are kept but won't reopen it; use Reopen for that."
        : task.status === "todo" || task.status === "draft" || waitsOnDependencies
          ? "Your comment will be included when the task is picked up."
          : "Commenting puts the task back in the queue.";

  return (
    <div className="task-detail">
      {showSession && (
        <SessionIdModal
          sessionId={task.session_id || "(no session yet)"}
          onClose={() => setShowSession(false)}
        />
      )}

      {/* One line, like the chat's thread header, so the tabs line up. */}
      <div className="task-detail-bar">
        <button className="task-back" onClick={onBack} aria-label="Back to tasks">
          ‹
        </button>
        <h2 className="task-detail-title" title={task.title}>
          <span className="task-id">#{task.id}</span> {task.title}
        </h2>
        <div className="task-actions">
          {task.editable && <button onClick={onEdit}>Edit</button>}
          {task.status === "draft" && (
            <button className="primary" title="Queue it for an agent to pick up" onClick={() => act(() => queueTask(task.id))}>
              Queue
            </button>
          )}
          {task.status === "todo" && (
            <button onClick={() => act(() => moveTaskToTop(task.id))}>Move to top</button>
          )}
          {(task.status === "todo" || task.status === "in_progress") && (
            <button onClick={() => act(() => cancelTask(task.id))}>Cancel</button>
          )}
          {task.status === "waiting" && (
            <button
              title="Stop waiting; it moves to Needs Input"
              onClick={() => act(() => cancelTask(task.id))}
            >
              Stop waiting
            </button>
          )}
          {(task.status === "waiting" ||
            task.status === "needs_input" ||
            task.status === "ready_for_review") && (
            <button onClick={() => act(() => markTaskDone(task.id))}>Mark done</button>
          )}
          <div className="menu-anchor">
            <button
              className="task-more"
              onClick={() => setMenuOpen((o) => !o)}
              aria-label="More actions"
              title="More actions"
            >
              ⋯
            </button>
            {menuOpen && (
              <TaskMenu
                onClose={closeMenu}
                items={[
                  { label: "Start a Conversation", onClick: startConversation },
                  { label: "Session ID", onClick: () => setShowSession(true) },
                  // Read at the start of every turn, so they change in any
                  // status and apply from the next turn on.
                  {
                    label: "Wait for MCP",
                    checked: task.wait_for_mcp,
                    title: "Wait up to 30 seconds for MCP tools before each turn",
                    divided: true,
                    onClick: () => act(() => editTask(task.id, { wait_for_mcp: !task.wait_for_mcp })),
                  },
                  {
                    label: "Skip Permissions",
                    checked: task.skip_permissions,
                    title: "Skip approval checks instead of automatic review on subsequent turns",
                    onClick: () => act(() => editTask(task.id, { skip_permissions: !task.skip_permissions })),
                  },
                  ...(task.status === "done"
                    ? [{ label: "Reopen", divided: true, onClick: () => act(() => reopenTask(task.id)) }]
                    : []),
                  ...(task.status !== "in_progress"
                    ? [{ label: "Archive", onClick: archive, danger: true, disabled: busy, divided: task.status !== "done" }]
                    : []),
                ]}
              />
            )}
          </div>
        </div>
      </div>

      <header className="task-detail-header">
        <div className="task-meta">
          <StatusBadge status={task.status} />
          <span>{task.project}</span>
          <span className="task-meta-harness">
            <HarnessIcon name={task.harness} /> {task.harness}
          </span>
          {task.branch && <code>{task.branch}</code>}
          {!task.branch && task.use_worktree && <span>worktree</span>}
          {task.sparse_preset && (
            <span
              className="task-sparse-chip"
              title={["Sparse checkout:", ...task.sparse_paths, "(plus root files, .claude/, .agents/, .github/)"].join("\n")}
            >
              ◧ sparse: {task.sparse_preset}
            </span>
          )}
          {task.heartbeat && (
            <HeartbeatChip hb={task.heartbeat} />
          )}
          {task.pr_url && (
            <span className="task-pr">
              <PrMarker url={task.pr_url} state={task.pr_state} link />
              <button
                className={`task-pr-refresh${refreshingPr ? " spinning" : ""}`}
                onClick={refreshPr}
                disabled={refreshingPr}
                title="Check the PR's status on GitHub now"
                aria-label="Refresh PR status"
              >
                ↻
              </button>
            </span>
          )}
        </div>
        {task.parent && (
          <div className="task-links">
            Follow-up of{" "}
            <button className="link" onClick={() => onOpenTask(task.parent!.id)}>
              #{task.parent.id} {task.parent.title}
            </button>
          </div>
        )}
        {task.children.length > 0 && (
          <div className="task-links">
            Follow-ups:{" "}
            {task.children.map((c) => (
              <button key={c.id} className="link" onClick={() => onOpenTask(c.id)}>
                #{c.id} {c.title} <StatusBadge status={c.status} />
              </button>
            ))}
          </div>
        )}
        {task.dependencies.length > 0 && (
          <div className="task-links">
            Waits for:{" "}
            {task.dependencies.map((d) => (
              <button key={d.id} className="link" onClick={() => onOpenTask(d.id)}>
                #{d.id} {d.title} <StatusBadge status={d.status} />
              </button>
            ))}
          </div>
        )}
        {task.dependents.length > 0 && (
          <div className="task-links">
            Blocks:{" "}
            {task.dependents.map((d) => (
              <button key={d.id} className="link" onClick={() => onOpenTask(d.id)}>
                #{d.id} {d.title} <StatusBadge status={d.status} />
              </button>
            ))}
          </div>
        )}
        {task.blocked_by.length > 0 &&
          (task.status === "todo" || task.status === "draft" || task.status === "waiting") && (
          <p className="task-note">
            ⏳ Starts once {task.blocked_by.map((id) => `#${id}`).join(", ")}{" "}
            {task.blocked_by.length === 1 ? "is" : "are"} in review or done.
          </p>
        )}
        {task.status === "waiting" && !waitsOnDependencies && (
          <p className="task-note">
            🕒 Waiting on its heartbeat: each tick checks back, and the task moves on when
            there's news.
          </p>
        )}
        {!task.harness_enabled && task.status === "todo" && (
          <p className="task-warning">
            {task.harness} isn't enabled on this machine, so this task won't be picked up.
          </p>
        )}
        {task.cleanup_error && (
          <p className="task-warning">
            Cleanup failed: {task.cleanup_error}{" "}
            {task.status === "done" ? (
              <button onClick={() => act(() => retryCleanup(task.id))}>Retry cleanup</button>
            ) : (
              <button disabled={busy} onClick={archive}>
                Retry archive
              </button>
            )}
          </p>
        )}
        {error && <p className="task-error">{error}</p>}
      </header>

      <div className="task-timeline" ref={timelineRef} onScroll={onTimelineScroll}>
        <article className="task-comment task-body" data-quote-id="body">
          <div className="task-comment-head">
            <span className="task-comment-author">Description</span>
            <span className="task-comment-time">{formatWhen(task.created_at)}</span>
          </div>
          {task.body.trim() ? (
            <Markdown text={task.body} breaks />
          ) : (
            <p className="placeholder">No description.</p>
          )}
          <Attachments items={task.attachments} />
        </article>

        {task.comments.map((c) =>
          c.author === "system" ? (
            <div key={c.id} className="task-event">
              {c.body} · {formatWhen(c.created_at)}
            </div>
          ) : (
            <article key={c.id} className={`task-comment author-${c.author}`} data-quote-id={c.id}>
              <div className="task-comment-head">
                <span className="task-comment-author">{authorLabel(c, task.harness)}</span>
                <span className="task-comment-time">{formatWhen(c.created_at)}</span>
                {!c.delivered && <span className="task-pending">pending</span>}
                <span className="task-comment-buttons">
                  {!c.delivered && c.author === "user" && (
                    <button className="task-comment-button" onClick={() => deleteComment(c.id)}>
                      Delete
                    </button>
                  )}
                  <button className="task-comment-button" onClick={() => quote(c.body, c.id)}>
                    Quote
                  </button>
                </span>
              </div>
              {c.quote_comment_id !== null && (
                <button className="task-quote-link" onClick={() => scrollToComment(c.quote_comment_id!)}>
                  ↪ replying to #{c.quote_comment_id}
                </button>
              )}
              <Markdown text={c.body} breaks={c.author === "user"} />
              <Attachments items={c.attachments} />
            </article>
          ),
        )}

        {(running || steps.length > 0) && task.status === "in_progress" && (
          <StepList steps={steps} running={running} agent="Agent" />
        )}

        {quoteTarget && (
          <button
            className="task-quote-float"
            style={{ top: quoteTarget.top, left: quoteTarget.left }}
            // Act on press, not click: by the time a tap's click fires, iOS
            // has already cleared the selection and hidden this button.
            onPointerDown={(e) => {
              e.preventDefault();
              quote(quoteTarget.text, quoteTarget.commentId);
            }}
          >
            ❝ Quote
          </button>
        )}
      </div>

      <div className="task-composer">
        {quoteId !== null && (
          <div className="task-composer-quote">
            Replying to #{quoteId}{" "}
            <button className="link" onClick={() => setQuoteId(null)}>
              ×
            </button>
          </div>
        )}
        {uploads.length > 0 && (
          <div className="task-form-files">
            {uploads.map((u) => (
              <span key={u.id} className="task-file-chip">
                📎 {u.filename}
                <button
                  onClick={() => {
                    setUploads((cur) => cur.filter((x) => x.id !== u.id));
                    setDraft((cur) => withoutMarker(cur, u));
                  }}
                >
                  ×
                </button>
              </span>
            ))}
          </div>
        )}
        <textarea
          ref={composerRef}
          value={draft}
          rows={3}
          placeholder="Comment (Markdown). Select text above to quote it, paste images to attach them."
          onChange={(e) => setDraft(e.target.value)}
          onPaste={(e) => {
            const files = pastedFiles(e);
            if (!files.length) return;
            e.preventDefault();
            addFiles(files, e.currentTarget.selectionStart);
          }}
          onKeyDown={(e) => {
            if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) {
              e.preventDefault();
              send();
            }
          }}
        />
        <div className="task-composer-row">
          <label className="task-attach-btn" title="Attach files">
            📎
            <input type="file" multiple hidden onChange={(e) => addFiles(Array.from(e.target.files ?? []))} />
          </label>
          <span className="task-composer-hint">{composerHint}</span>
          <button
            className="primary"
            disabled={busy || (!draft.trim() && !uploads.length)}
            onClick={send}
          >
            Comment
          </button>
        </div>
      </div>
    </div>
  );
}
