import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  DndContext,
  KeyboardSensor,
  PointerSensor,
  TouchSensor,
  closestCenter,
  useSensor,
  useSensors,
} from "@dnd-kit/core";
import type { DragEndEvent } from "@dnd-kit/core";
import {
  SortableContext,
  arrayMove,
  sortableKeyboardCoordinates,
  useSortable,
  verticalListSortingStrategy,
} from "@dnd-kit/sortable";
import { CSS } from "@dnd-kit/utilities";
import { fetchProcessing, listHarnesses, listProjects, subscribeChatSocket } from "../chat/api";
import type { HarnessInfo, Project, StreamStep } from "../chat/api";
import { HarnessIcon, NewSessionPicker, RecentSetupsButton } from "../chat/shared";
import PullIndicator from "../PullIndicator";
import { usePullToRefresh } from "../usePullToRefresh";
import SidebarResizer from "../SidebarResizer";
import Snippet from "../Snippet";
import { useSidebarWidth } from "../sidebarWidth";
import {
  fetchTaskSteps,
  getBoardState,
  getTask,
  listTasks,
  refreshPrs,
  reorderTasks,
  listRecentTaskSetups,
  searchTasks,
  setBoardPaused,
  stepsKey,
} from "./api";
import { STATUS_LABELS } from "./api";
import type { BoardState, Task, TaskDetail as Detail, TaskSearchHit, TaskStatus } from "./api";
import { PrMarker, StatusBadge } from "./common";
import { HeartbeatChip, HeartbeatMark } from "../heartbeat/Heartbeat";
import { formatWhen } from "./format";
import TaskDetail from "./TaskDetail";
import type { Highlight } from "./TaskDetail";
import { loadDraft } from "./draft";
import TaskForm from "./TaskForm";
import "./tasks.css";

/** The board's columns, left to right: the way a task moves. Each groups
 *  one or more statuses, shown as sections in this order. */
type ColumnId = "draft" | "queued" | "review" | "done";
const COLUMNS: { id: ColumnId; label: string; statuses: TaskStatus[] }[] = [
  { id: "draft", label: "Draft", statuses: ["draft"] },
  { id: "queued", label: "Queued", statuses: ["todo", "waiting", "in_progress"] },
  { id: "review", label: "Review", statuses: ["needs_input", "ready_for_review"] },
  { id: "done", label: "Done", statuses: ["done"] },
];

/** Sections whose order is the user's, dragged to reorder. Everything else
 *  moves only as the agent works, so nothing crosses sections by hand. */
const SORTABLE: ReadonlySet<TaskStatus> = new Set(["draft", "todo"]);

/** What a phone shows: one column, or "active" (the default): Review, then
 *  Queued, then Draft, stacked in the order things need the user (see tasks.css). */
type MobileView = ColumnId | "active";
const MOBILE_COLUMN_KEY = "tasks-mobile-column";

const MOBILE_QUERY = "(max-width: 640px)";

function useIsMobile(): boolean {
  const [mobile, setMobile] = useState(() => window.matchMedia(MOBILE_QUERY).matches);
  useEffect(() => {
    const mq = window.matchMedia(MOBILE_QUERY);
    const onChange = () => setMobile(mq.matches);
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);
  return mobile;
}

/** Each status's cards. Draft, To Do and Waiting in queue order (To Do is
 *  the pickup order: a task its dependencies hold back is in Waiting, not
 *  here); the rest most recently changed first. */
function byStatus(tasks: Task[]): Record<TaskStatus, Task[]> {
  const groups = Object.fromEntries(
    COLUMNS.flatMap((c) => c.statuses).map((s) => [s, [] as Task[]]),
  ) as Record<TaskStatus, Task[]>;
  for (const t of tasks) groups[t.status].push(t);
  for (const s of ["draft", "todo", "waiting"] as const) {
    groups[s].sort((a, b) => a.sort_order - b.sort_order || a.id - b.id);
  }
  for (const s of ["in_progress", "needs_input", "ready_for_review", "done"] as const) {
    groups[s].sort((a, b) => b.updated_at - a.updated_at);
  }
  return groups;
}

function TaskCard({
  task,
  active,
  draggable,
  onOpen,
}: {
  task: Task;
  active: boolean;
  draggable: boolean;
  onOpen: () => void;
}) {
  const { attributes, listeners, setNodeRef, transform, transition, isDragging } = useSortable({
    id: task.id,
    disabled: !draggable,
  });
  const waiting = task.status === "waiting";
  // A picture that fails to load (deleted, unreachable) shows no thumbnail
  // rather than a broken-image box; a new URL gets another try.
  const [brokenThumb, setBrokenThumb] = useState<string | null>(null);
  const thumb = task.thumbnail_url !== brokenThumb ? task.thumbnail_url : null;
  return (
    <li
      ref={setNodeRef}
      style={{ transform: CSS.Transform.toString(transform), transition }}
      className={`task-card ${active ? "active" : ""} ${isDragging ? "dragging" : ""}`}
      onClick={onOpen}
    >
      {thumb && (
        <img
          className="task-card-thumb"
          src={thumb}
          alt=""
          loading="lazy"
          draggable={false}
          onError={() => setBrokenThumb(thumb)}
        />
      )}
      <div className="task-card-top">
        <span className="task-row-title">
          <span className="task-id">#{task.id}</span> {task.title}
        </span>
        {draggable && (
          <span
            className="task-drag"
            title="Drag to reorder"
            onClick={(e) => e.stopPropagation()}
            {...attributes}
            {...listeners}
          >
            ⋮⋮
          </span>
        )}
      </div>
      <span className="task-row-meta">
        <HarnessIcon name={task.harness} />
        <span className="task-card-project">{task.project}</span>
        {task.pr_url && <PrMarker url={task.pr_url} state={task.pr_state} />}
        {/* A task waiting on its heartbeat says when it checks next. */}
        {task.heartbeat &&
          (waiting ? <HeartbeatChip hb={task.heartbeat} /> : <HeartbeatMark hb={task.heartbeat} />)}
        {task.comment_count ? <span>💬 {task.comment_count}</span> : null}
        {task.blocked_by.length > 0 && (
          <span className="task-row-blocked" title="Starts once these tasks are Ready for Review or Done">
            ⏳ waits for {task.blocked_by.map((id) => `#${id}`).join(", ")}
          </span>
        )}
        <span className="task-row-time">{formatWhen(task.updated_at)}</span>
      </span>
      {!task.harness_enabled && task.status === "todo" && (
        <span className="task-row-warning">{task.harness} not enabled here</span>
      )}
    </li>
  );
}

/** One status's cards within a column. Draft and To Do are each a sortable
 *  list of their own, so a card can be reordered but never dropped into
 *  another section. */
function BoardSection({
  status,
  tasks,
  heading,
  selectedId,
  onOpen,
  onReorder,
  onDragging,
}: {
  status: TaskStatus;
  tasks: Task[];
  heading: boolean;
  selectedId: number | null;
  onOpen: (id: number) => void;
  onReorder: (ids: number[]) => void;
  onDragging: (on: boolean) => void;
}) {
  const sortable = SORTABLE.has(status) && tasks.length > 1;
  const ids = tasks.map((t) => t.id);
  const sensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 6 } }),
    useSensor(TouchSensor, { activationConstraint: { delay: 150, tolerance: 8 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }),
  );
  const onDragEnd = ({ active, over }: DragEndEvent) => {
    onDragging(false);
    if (!over || active.id === over.id) return;
    onReorder(arrayMove(ids, ids.indexOf(Number(active.id)), ids.indexOf(Number(over.id))));
  };
  const cards = (
    <ul className="task-column-cards">
      {tasks.map((t) => (
        <TaskCard
          key={t.id}
          task={t}
          active={t.id === selectedId}
          draggable={sortable}
          onOpen={() => onOpen(t.id)}
        />
      ))}
    </ul>
  );
  return (
    <div className={`task-section section-${status}`}>
      {heading && (
        <h4 className="task-section-header">
          <span className={`task-column-dot status-${status}`} aria-hidden="true" />
          {STATUS_LABELS[status]}
          <span className="task-filter-count">{tasks.length}</span>
        </h4>
      )}
      {sortable ? (
        <DndContext
          sensors={sensors}
          collisionDetection={closestCenter}
          onDragStart={() => onDragging(true)}
          onDragCancel={() => onDragging(false)}
          onDragEnd={onDragEnd}
        >
          <SortableContext items={ids} strategy={verticalListSortingStrategy}>
            {cards}
          </SortableContext>
        </DndContext>
      ) : (
        cards
      )}
    </div>
  );
}

/** One column: its statuses' sections in order, empty ones left out. A
 *  column of a single status needs no section heading; its own says it. */
function BoardColumn({
  id,
  label,
  statuses,
  groups,
  selectedId,
  onOpen,
  onReorder,
  onDragging,
  footer,
}: {
  id: ColumnId;
  label: string;
  statuses: TaskStatus[];
  groups: Record<TaskStatus, Task[]>;
  selectedId: number | null;
  onOpen: (id: number) => void;
  onReorder: (ids: number[]) => void;
  onDragging: (on: boolean) => void;
  footer?: React.ReactNode;
}) {
  const count = statuses.reduce((n, s) => n + groups[s].length, 0);
  return (
    <section className={`task-column column-${id} ${count === 0 ? "empty" : ""}`} aria-label={label}>
      <header className="task-column-header">
        <span className={`task-column-dot column-dot-${id}`} aria-hidden="true" />
        <h3>{label}</h3>
        <span className="task-filter-count">{count}</span>
      </header>
      <div className="task-column-body">
        {statuses
          .filter((s) => groups[s].length > 0)
          .map((s) => (
            <BoardSection
              key={s}
              status={s}
              tasks={groups[s]}
              heading={statuses.length > 1}
              selectedId={selectedId}
              onOpen={onOpen}
              onReorder={onReorder}
              onDragging={onDragging}
            />
          ))}
        {count === 0 && <p className="task-column-empty">Nothing here</p>}
        {footer}
      </div>
    </section>
  );
}

function SearchResults({
  hits,
  loading,
  selectedId,
  onPick,
}: {
  hits: TaskSearchHit[] | null;
  loading: boolean;
  selectedId: number | null;
  onPick: (hit: TaskSearchHit) => void;
}) {
  if (hits === null) return loading ? <p className="placeholder task-list-empty">Searching…</p> : null;
  if (hits.length === 0) return <p className="placeholder task-list-empty">No matches.</p>;
  return (
    <ul className="task-list task-search-results">
      {hits.map((h) => (
        <li
          key={h.task_id}
          className={`task-row ${h.task_id === selectedId ? "active" : ""}`}
          onClick={() => onPick(h)}
        >
          <div className="task-row-main">
            <span className="task-row-title">
              <span className="task-id">#{h.task_id}</span> {h.title}
            </span>
            <span className="task-row-meta">
              <StatusBadge status={h.status} />
              {h.comment_id !== null && <span>💬 #{h.comment_id}</span>}
            </span>
            <span className="task-search-snippet">
              <Snippet text={h.snippet} />
            </span>
          </div>
        </li>
      ))}
    </ul>
  );
}

export default function TasksView({
  selectedId,
  onSelectId,
  visible,
}: {
  selectedId: number | null;
  onSelectId: (id: number | null) => void;
  /** False while another tab is showing; the view stays mounted, hidden. */
  visible: boolean;
}) {
  const [tasks, setTasks] = useState<Task[]>([]);
  const [loading, setLoading] = useState(true);
  const detailWidth = useSidebarWidth("tasks-detail-width", 560, 1000);
  const [board, setBoard] = useState<BoardState | null>(null);
  const [showOld, setShowOld] = useState(false);
  const [detail, setDetail] = useState<Detail | null>(null);
  // Sidebar search: while the box has text, results replace the list.
  const [query, setQuery] = useState("");
  // The last answer and the query it answers; kept while a newer one loads.
  const [results, setResults] = useState<{ q: string; hits: TaskSearchHit[] } | null>(null);
  const [highlight, setHighlight] = useState<Highlight | null>(null);
  // Live steps of a task's turn, tagged with the task they belong to so a
  // switch of selection never shows another task's stream.
  const [live, setLive] = useState<{ id: number | null; steps: StreamStep[]; running: boolean }>({
    id: null,
    steps: [],
    running: false,
  });
  // A new task starts with the agent + project picker, then the form; a saved
  // draft already has both, so it reopens straight into the form.
  const [form, setForm] = useState<
    "pick" | { harness: string | null; project: string; model?: string | null } | "edit" | null
  >(null);
  const [harnesses, setHarnesses] = useState<HarnessInfo[]>([]);
  const [projects, setProjects] = useState<Project[]>([]);
  useEffect(() => {
    listProjects().then(setProjects).catch(console.error);
    listHarnesses()
      .then((h) => setHarnesses(h.harnesses.filter((x) => x.available)))
      .catch(console.error);
  }, []);
  const newTask = () => {
    const draft = loadDraft();
    setForm(draft ? { harness: draft.input.harness, project: draft.input.project } : "pick");
  };
  const selectedRef = useRef(selectedId);
  useEffect(() => {
    selectedRef.current = selectedId;
  }, [selectedId]);

  const refreshList = useCallback(
    () =>
      Promise.all([
        listTasks(showOld)
          .then(setTasks)
          .catch(console.error)
          .finally(() => setLoading(false)),
        getBoardState().then(setBoard).catch(console.error),
      ]),
    [showOld],
  );

  const refreshDetail = useCallback(() => {
    const id = selectedRef.current;
    if (id === null) return;
    getTask(id)
      .then((t) => {
        if (selectedRef.current === t.id) setDetail(t);
      })
      .catch(() => {
        if (selectedRef.current === id) setDetail(null);
      });
  }, []);

  /** Replay the open task's buffered steps, and whether its turn is running.
   *  The buffer outlives a turn, so "running" comes from the processing map. */
  const refreshLive = useCallback(() => {
    const id = selectedRef.current;
    if (id === null) return;
    Promise.all([fetchTaskSteps(id), fetchProcessing()])
      .then(([steps, processing]) => {
        if (selectedRef.current !== id) return; // switched away meanwhile
        setLive({ id, steps, running: stepsKey(id) in processing });
      })
      .catch(console.error);
  }, []);

  useEffect(() => {
    refreshList();
  }, [refreshList]);

  // While hidden, task changes only mark the board stale; showing the tab
  // again catches up once, instead of refetching on every change unseen.
  const visibleRef = useRef(visible);
  const stale = useRef(false);

  // Comments on PRs aren't polled: showing the tab checks them, and any
  // change comes back as a task broadcast.
  const wasVisible = useRef(false);
  useEffect(() => {
    visibleRef.current = visible;
    const shown = visible && !wasVisible.current;
    wasVisible.current = visible;
    if (!shown) return;
    refreshPrs().catch(console.error);
    if (stale.current) {
      stale.current = false;
      refreshList();
      refreshDetail();
    }
  }, [visible, refreshList, refreshDetail]);

  // Load the selected task and replay its live steps.
  useEffect(() => {
    if (selectedId === null) return;
    refreshDetail();
    refreshLive();
  }, [selectedId, refreshDetail, refreshLive]);

  // Live updates: task changes refetch; steps stream for the open task.
  useEffect(() => {
    let pending: ReturnType<typeof setTimeout> | null = null;
    const changed = new Set<number>();
    let firstOpen = true;
    const unsubscribe = subscribeChatSocket({
      onEvent: (e) => {
        if (e.type === "task") {
          // Coalesce bursts (a turn's end writes several changes at once),
          // remembering every task they touched.
          if (!visibleRef.current) {
            stale.current = true;
            return;
          }
          changed.add(e.id);
          if (pending) clearTimeout(pending);
          pending = setTimeout(() => {
            pending = null;
            refreshList();
            if (selectedRef.current !== null && changed.has(selectedRef.current)) refreshDetail();
            changed.clear();
          }, 150);
          return;
        }
        const id = selectedRef.current;
        if (id === null || !("conversation_id" in e) || e.conversation_id !== stepsKey(id)) return;
        if (e.type === "step") {
          setLive((cur) => {
            const steps = cur.id === id ? cur.steps : [];
            if (steps.some((s) => s.seq === e.step.seq)) return cur;
            return { id, steps: [...steps, e.step], running: true };
          });
        } else if (e.type === "processing") {
          setLive((cur) => ({
            id,
            steps: e.on || cur.id !== id ? [] : cur.steps,
            running: e.on,
          }));
        }
      },
      // Anything may have happened while disconnected: catch up fully.
      onOpen: () => {
        // The first open is this subscription starting, which the load
        // effects above already cover; only a reconnect needs catching up.
        if (firstOpen) {
          firstOpen = false;
          return;
        }
        refreshLive();
        if (!visibleRef.current) {
          stale.current = true;
          return;
        }
        refreshList();
        refreshDetail();
      },
    });
    return () => {
      if (pending) clearTimeout(pending);
      unsubscribe();
    };
  }, [refreshList, refreshDetail, refreshLive]);

  // Debounced search, rerun when the board changes so statuses stay current;
  // a stale response never overwrites a newer query's.
  const q = query.trim();
  useEffect(() => {
    if (!q) return;
    let cancelled = false;
    const timer = setTimeout(() => {
      searchTasks(q)
        .then((hits) => {
          if (!cancelled) setResults({ q, hits });
        })
        .catch(console.error);
    }, 200);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [q, tasks]);

  const openHit = (hit: TaskSearchHit) => {
    setHighlight((prev) => ({ taskId: hit.task_id, commentId: hit.comment_id, n: (prev?.n ?? 0) + 1 }));
    onSelectId(hit.task_id);
  };

  const groups = useMemo(() => byStatus(tasks), [tasks]);
  const columnCount = (c: (typeof COLUMNS)[number]) =>
    c.statuses.reduce((n, s) => n + groups[s].length, 0);

  const shownDetail = detail && detail.id === selectedId ? detail : null;

  // A phone shows one column at a time, picked from a dropdown.
  const mobile = useIsMobile();
  const [mobileColumn, setMobileColumn] = useState<MobileView | null>(
    () => localStorage.getItem(MOBILE_COLUMN_KEY) as MobileView | null,
  );
  const shownColumn: MobileView =
    mobileColumn && COLUMNS.some((c) => c.id === mobileColumn) ? mobileColumn : "active";
  const activeCount = tasks.filter((t) => t.status !== "done").length;
  const pickColumn = (s: MobileView) => {
    setMobileColumn(s);
    localStorage.setItem(MOBILE_COLUMN_KEY, s);
  };

  // Pull-to-refresh on a phone's column: the board, plus a check of the PRs.
  // Off while a drag-to-reorder holds the touch.
  const [dragging, setDragging] = useState(false);
  const { pull, refreshing, attach: pullTarget } = usePullToRefresh(
    useCallback(() => Promise.all([refreshList(), refreshPrs().catch(console.error)]), [refreshList]),
    dragging || !mobile,
  );

  const reorder = (order: number[]) => {
    // Optimistic: renumber locally so the card doesn't jump back while saving.
    setTasks((cur) => {
      const slots = cur
        .filter((t) => order.includes(t.id))
        .map((t) => t.sort_order)
        .sort((a, b) => a - b);
      const next = new Map(order.map((id, i) => [id, slots[i]]));
      return cur.map((t) => (next.has(t.id) ? { ...t, sort_order: next.get(t.id)! } : t));
    });
    reorderTasks(order).catch((err) => {
      console.error(err);
      refreshList();
    });
  };

  const togglePause = () => {
    if (!board) return;
    setBoardPaused(!board.paused).then(setBoard).catch(console.error);
  };

  return (
    <div
      className={`app tasks-view ${selectedId !== null ? "detail-open" : ""}`}
      style={detailWidth.style}
    >
      <section className="task-board-pane">
        <div className="task-board-header">
          <h2>Tasks</h2>
          {board && (
            <div className={`task-board-state ${board.paused ? "paused" : ""}`}>
              <button className="task-pause" onClick={togglePause}>
                {board.paused ? "▶ Resume" : "⏸ Pause"}
              </button>
              <span className="task-capacity">
                {Object.keys(board.limits).map((h) => (
                  <span key={h} title={`${h}: running / limit`}>
                    <HarnessIcon name={h} /> {board.running[h] ?? 0}/{board.limits[h]}
                  </span>
                ))}
              </span>
            </div>
          )}
          <div className="task-search">
            <input
              type="search"
              className="task-search-input"
              placeholder="Search tasks"
              aria-label="Search tasks"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Escape") setQuery("");
              }}
            />
            {query && (
              <button
                type="button"
                className="task-search-clear"
                aria-label="Clear search"
                title="Clear search"
                // Keep focus off the input, so the keyboard closes on mobile.
                onMouseDown={(e) => e.preventDefault()}
                onClick={() => {
                  setQuery("");
                  (document.activeElement as HTMLElement | null)?.blur();
                }}
              >
                ✕
              </button>
            )}
          </div>
          <span className="task-new-group">
            <RecentSetupsButton
              className="task-recent"
              load={listRecentTaskSetups}
              harnesses={harnesses}
              projects={projects}
              allowNoProject={false}
              onPick={(s) => s.project && setForm({ harness: s.harness, project: s.project, model: s.model })}
            />
            <button className="primary task-new" onClick={newTask}>
              + New
            </button>
          </span>
        </div>
        {board?.paused && <div className="task-paused-banner">Paused — no new tasks will start</div>}

        {q ? (
          <div className="task-search-pane">
            <SearchResults
              hits={results?.hits ?? null}
              loading={results?.q !== q}
              selectedId={selectedId}
              onPick={openHit}
            />
          </div>
        ) : loading ? (
          <p className="placeholder task-list-empty">Loading…</p>
        ) : (
          <>
            <div className="task-column-picker">
              <select
                aria-label="Column"
                value={shownColumn}
                onChange={(e) => pickColumn(e.target.value as MobileView)}
              >
                <option value="active">Active ({activeCount})</option>
                {COLUMNS.map((c) => (
                  <option key={c.id} value={c.id}>
                    {c.label} ({columnCount(c)})
                  </option>
                ))}
              </select>
            </div>
            <PullIndicator pull={pull} refreshing={refreshing} />
            <div className="task-board" data-column={shownColumn} ref={pullTarget}>
              {shownColumn === "active" && activeCount === 0 && (
                <p className="task-board-nothing">Nothing active. Create a task to get an agent on it.</p>
              )}
              {COLUMNS.map((c) => (
                <BoardColumn
                  key={c.id}
                  id={c.id}
                  label={c.label}
                  statuses={c.statuses}
                  groups={groups}
                  selectedId={selectedId}
                  onOpen={onSelectId}
                  onReorder={reorder}
                  onDragging={setDragging}
                  footer={
                    c.id === "done" && (
                      <label className="task-old-toggle">
                        <input
                          type="checkbox"
                          checked={showOld}
                          onChange={(e) => setShowOld(e.target.checked)}
                        />
                        Show done over 30 days ago
                      </label>
                    )
                  }
                />
              ))}
            </div>
          </>
        )}
      </section>

      {selectedId !== null && <SidebarResizer sidebar={detailWidth} side="right" />}
      {selectedId !== null && (
        <main className="content task-content">
        {shownDetail ? (
          <TaskDetail
            // Fresh composer state (draft, quote, uploads) per task.
            key={shownDetail.id}
            task={shownDetail}
            steps={live.id === selectedId ? live.steps : []}
            running={live.id === selectedId && live.running}
            highlight={highlight?.taskId === shownDetail.id ? highlight : null}
            visible={visible}
            onBack={() => onSelectId(null)}
            onEdit={() => setForm("edit")}
            onOpenTask={onSelectId}
            onArchived={() => {
              onSelectId(null);
              refreshList();
            }}
            onChanged={() => {
              refreshDetail();
              refreshList();
            }}
          />
        ) : (
          <p className="placeholder">Loading…</p>
        )}
        </main>
      )}

      {form === "pick" && (
        <NewSessionPicker
          harnesses={harnesses}
          projects={projects}
          allowNoProject={false}
          onPick={(harness, project) => project && setForm({ harness, project })}
          onCancel={() => setForm(null)}
        />
      )}
      {form && form !== "pick" && (
        <TaskForm
          task={form === "edit" && shownDetail ? shownDetail : undefined}
          picked={form === "edit" ? undefined : form}
          tasks={tasks}
          harnesses={harnesses}
          projects={projects}
          onCancel={() => setForm(null)}
          onSaved={(t) => {
            setForm(null);
            refreshList();
            if (t.id === selectedId) refreshDetail();
            else onSelectId(t.id);
          }}
        />
      )}
    </div>
  );
}
