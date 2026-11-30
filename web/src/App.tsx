import { useEffect, useRef, useState, type ReactNode } from "react";
import AutomationsView from "./AutomationsView";
import Chat from "./chat/Chat";
import PluginsView from "./PluginsView";
import ProjectsView from "./ProjectsView";
import StatusView from "./StatusView";
import TasksView from "./tasks/TasksView";
import Terminal from "./Terminal";
import UpdatePrompt from "./UpdatePrompt";
import "./App.css";

type Tab =
  | "sessions"
  | "chat"
  | "tasks"
  | "projects"
  | "automations"
  | "status"
  | "plugins"
  | "more";

interface Session {
  thread_ts: string;
  session_id: string;
  channel_id: string | null;
  slack_url: string | null;
  title: string | null;
  session_type: "slack" | "zellij";
  project: string | null;
  alive?: boolean;
}

function formatTs(ts: string): string {
  const epoch = parseFloat(ts) * 1000;
  if (isNaN(epoch)) return ts;
  const d = new Date(epoch);
  return d.toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function EditableTitle({
  title,
  onSave,
}: {
  title: string;
  onSave: (newTitle: string) => void;
}) {
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(title);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    setDraft(title);
    setEditing(false);
  }, [title]);

  useEffect(() => {
    if (editing) inputRef.current?.focus();
  }, [editing]);

  const save = () => {
    const trimmed = draft.trim();
    if (trimmed && trimmed !== title) {
      onSave(trimmed);
    }
    setEditing(false);
  };

  if (editing) {
    return (
      <input
        ref={inputRef}
        className="title-input"
        value={draft}
        onChange={(e) => setDraft(e.target.value)}
        onBlur={save}
        onKeyDown={(e) => {
          if (e.key === "Enter") save();
          if (e.key === "Escape") {
            setDraft(title);
            setEditing(false);
          }
        }}
      />
    );
  }

  return (
    <div className="title-row">
      <h2>{title}</h2>
      <button
        className="edit-btn"
        onClick={() => setEditing(true)}
        title="Rename"
        aria-label="Rename"
      >
        &#9998;
      </button>
    </div>
  );
}

function groupByProject(sessions: Session[]): Map<string, Session[]> {
  const groups = new Map<string, Session[]>();
  for (const s of sessions) {
    const project = s.project || "Other";
    const list = groups.get(project) || [];
    list.push(s);
    groups.set(project, list);
  }
  return groups;
}

function NewZellijForm({
  project,
  onCreated,
}: {
  project: string;
  onCreated: (s: Session) => void;
}) {
  const [open, setOpen] = useState(false);
  const [worktree, setWorktree] = useState("");
  const [loading, setLoading] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (open) inputRef.current?.focus();
  }, [open]);

  const submit = () => {
    const name = worktree.trim();
    if (!name) return;
    setLoading(true);
    fetch("/api/sessions/zellij", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name, project, worktree: name }),
    })
      .then((r) => {
        if (!r.ok) throw new Error("Failed to create session");
        return r.json();
      })
      .then((data) => {
        onCreated(data as Session);
        setWorktree("");
        setOpen(false);
      })
      .catch(console.error)
      .finally(() => setLoading(false));
  };

  if (!open) {
    return (
      <button
        className="new-session-btn"
        onClick={() => setOpen(true)}
        title="New Zellij session"
      >
        +
      </button>
    );
  }

  return (
    <span className="new-session-form">
      <input
        ref={inputRef}
        placeholder="worktree name"
        value={worktree}
        onChange={(e) => setWorktree(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter") submit();
          if (e.key === "Escape") {
            setWorktree("");
            setOpen(false);
          }
        }}
        disabled={loading}
      />
      <button onClick={submit} disabled={loading || !worktree.trim()}>
        Go
      </button>
    </span>
  );
}

function SessionsView() {
  const [sessions, setSessions] = useState<Session[]>([]);
  const [selected, setSelected] = useState<string | null>(null);
  const [termKey, setTermKey] = useState(0);
  const [attached, setAttached] = useState(false);
  const [collapsed, setCollapsed] = useState<Set<string>>(new Set());
  const [sidebarOpen, setSidebarOpen] = useState(true);

  useEffect(() => {
    fetch("/api/sessions")
      .then((r) => r.json())
      .then(setSessions)
      .catch(console.error);
  }, []);

  const active = sessions.find((s) => s.thread_ts === selected);

  const updateTitle = (threadTs: string, newTitle: string) => {
    fetch(`/api/sessions/${encodeURIComponent(threadTs)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title: newTitle }),
    })
      .then((r) => {
        if (!r.ok) throw new Error("Failed to update title");
        setSessions((prev) =>
          prev.map((s) =>
            s.thread_ts === threadTs ? { ...s, title: newTitle } : s
          )
        );
      })
      .catch(console.error);
  };

  const addSession = (s: Session) => {
    setSessions((prev) => [{ ...s, alive: true }, ...prev]);
    setSelected(s.thread_ts);
    setAttached(false);
  };

  const closeZellijSession = (threadTs: string) => {
    fetch(`/api/sessions/zellij/${encodeURIComponent(threadTs)}`, {
      method: "DELETE",
    })
      .then((r) => {
        if (!r.ok) throw new Error("Failed to close session");
        setSessions((prev) =>
          prev.map((s) =>
            s.thread_ts === threadTs ? { ...s, alive: false } : s
          )
        );
        setAttached(false);
      })
      .catch(console.error);
  };

  const deleteZellijSession = (threadTs: string) => {
    // Kill if alive, then remove from DB
    const session = sessions.find((s) => s.thread_ts === threadTs);
    const doDelete = () => {
      fetch(`/api/sessions/${encodeURIComponent(threadTs)}`, {
        method: "DELETE",
      })
        .then((r) => {
          if (!r.ok) throw new Error("Failed to delete session");
          setSessions((prev) => prev.filter((s) => s.thread_ts !== threadTs));
          if (selected === threadTs) {
            setSelected(null);
            setAttached(false);
          }
        })
        .catch(console.error);
    };
    if (session?.alive) {
      fetch(`/api/sessions/zellij/${encodeURIComponent(threadTs)}`, {
        method: "DELETE",
      })
        .then((r) => {
          if (!r.ok) throw new Error("Failed to kill session");
          doDelete();
        })
        .catch(console.error);
    } else {
      doDelete();
    }
  };

  const reopenAndAttach = (threadTs: string) => {
    fetch(`/api/sessions/zellij/${encodeURIComponent(threadTs)}/reopen`, {
      method: "POST",
    })
      .then((r) => {
        if (!r.ok) throw new Error("Failed to reopen session");
        setSessions((prev) =>
          prev.map((s) =>
            s.thread_ts === threadTs ? { ...s, alive: true } : s
          )
        );
        setTermKey((k) => k + 1);
        setAttached(true);
      })
      .catch(console.error);
  };

  const attachToSession = () => {
    setTermKey((k) => k + 1);
    setAttached(true);
  };

  const grouped = groupByProject(sessions);

  const toggleGroup = (project: string) => {
    setCollapsed((prev) => {
      const next = new Set(prev);
      if (next.has(project)) next.delete(project);
      else next.add(project);
      return next;
    });
  };

  const renderZellijDetail = (s: Session) => {
    if (attached) {
      return (
        <div className="session-detail terminal-view">
          <div className="terminal-toolbar">
            <button className="back-btn" onClick={() => setAttached(false)}>
              &larr; Back
            </button>
            <EditableTitle
              title={s.title || "Untitled"}
              onSave={(t) => updateTitle(s.thread_ts, t)}
            />
            <button
              className="close-session-btn"
              onClick={() => closeZellijSession(s.thread_ts)}
              title="Kill Zellij session"
            >
              Close
            </button>
          </div>
          <Terminal key={termKey} sessionKey={s.thread_ts} />
        </div>
      );
    }

    return (
      <div className="session-detail">
        <button className="back-btn" onClick={() => { setSelected(null); setAttached(false); }}>
          &larr; Back
        </button>
        <EditableTitle
          title={s.title || "Untitled"}
          onSave={(t) => updateTitle(s.thread_ts, t)}
        />
        <div className="zellij-actions">
          <div className="zellij-status">
            <span className={`alive-dot ${s.alive ? "alive" : "dead"}`} />
            {s.alive ? "Running" : "Stopped"}
          </div>
          {s.alive ? (
            <button className="action-btn attach-btn" onClick={attachToSession}>
              Attach
            </button>
          ) : (
            <button className="action-btn resume-btn" onClick={() => reopenAndAttach(s.thread_ts)}>
              Resume
            </button>
          )}
          <button
            className="action-btn delete-btn"
            onClick={() => deleteZellijSession(s.thread_ts)}
          >
            Delete
          </button>
        </div>
      </div>
    );
  };

  return (
    <div className={`app ${selected ? "detail-open" : ""} ${sidebarOpen ? "" : "sidebar-collapsed"}`}>
      <aside className="sidebar">
        <div className="sidebar-header">
          <h2>{sidebarOpen ? "Sessions" : ""}</h2>
          <button
            className="sidebar-toggle"
            onClick={() => setSidebarOpen((v) => !v)}
            title={sidebarOpen ? "Collapse sidebar" : "Expand sidebar"}
          >
            {sidebarOpen ? "\u00AB" : "\u00BB"}
          </button>
        </div>
        {sidebarOpen && [...grouped.entries()].map(([project, items]) => (
          <div key={project} className="project-group">
            <div className="project-header">
              <button
                className="project-toggle"
                onClick={() => toggleGroup(project)}
              >
                <span className={`toggle-arrow ${collapsed.has(project) ? "collapsed" : ""}`}>
                  &#9662;
                </span>
                <span className="project-name">{project}</span>
              </button>
              <NewZellijForm project={project} onCreated={addSession} />
            </div>
            {!collapsed.has(project) && <ul>
              {items.map((s) => (
                <li
                  key={s.thread_ts}
                  className={s.thread_ts === selected ? "active" : ""}
                  onClick={() => {
                    setSelected(s.thread_ts);
                    setAttached(false);
                  }}
                >
                  <span className="session-title">
                    <span
                      className={`session-type-badge ${s.session_type}`}
                    >
                      {s.session_type === "slack" ? "S" : "Z"}
                    </span>
                    {s.session_type === "zellij" && (
                      <span
                        className={`alive-dot ${s.alive ? "alive" : "dead"}`}
                        title={s.alive ? "Running" : "Stopped"}
                      />
                    )}
                    {s.title || s.session_id.slice(0, 8)}
                  </span>
                  <span className="session-date">
                    {s.session_type === "slack" ? formatTs(s.thread_ts) : ""}
                  </span>
                </li>
              ))}
            </ul>}
          </div>
        ))}
      </aside>
      <main className="content">
        {active ? (
          active.session_type === "zellij" ? (
            renderZellijDetail(active)
          ) : (
            <div className="session-detail">
              <button className="back-btn" onClick={() => setSelected(null)}>
                &larr; Back
              </button>
              <EditableTitle
                title={active.title || "Untitled"}
                onSave={(t) => updateTitle(active.thread_ts, t)}
              />
              <dl>
                <dt>Date</dt>
                <dd>{formatTs(active.thread_ts)}</dd>
                <dt>Session ID</dt>
                <dd>{active.session_id}</dd>
                <dt>Channel ID</dt>
                <dd>{active.channel_id ?? "—"}</dd>
                <dt>Slack Thread</dt>
                <dd>
                  {active.slack_url ? (
                    <a href={active.slack_url} target="_blank" rel="noreferrer">
                      {active.slack_url}
                    </a>
                  ) : (
                    "No channel info"
                  )}
                </dd>
              </dl>
            </div>
          )
        ) : (
          <p className="placeholder">Select a conversation from the sidebar</p>
        )}
      </main>
    </div>
  );
}

const ALL_TABS: Tab[] = [
  "chat",
  "tasks",
  "projects",
  "automations",
  "sessions",
  "status",
  "plugins",
  "more",
];

/** Tabs behind the "More" overflow. The bar holds four; these are the rest. */
const OVERFLOW_TABS: Tab[] = ["projects", "sessions", "status", "plugins"];

const TAB_LABELS: Record<Tab, string> = {
  chat: "Chat",
  tasks: "Tasks",
  projects: "Projects",
  automations: "Automations",
  sessions: "Sessions",
  status: "Status",
  plugins: "Plugins",
  more: "More",
};

const TAB_BLURBS: Partial<Record<Tab, string>> = {
  projects: "Folders chats and tasks can work in",
  sessions: "Slack threads and Zellij terminals",
  status: "Health of each running channel",
  plugins: "Install, enable, and restart",
};

function TabIcon({ tab }: { tab: Tab }) {
  const common = {
    className: "tab-icon",
    viewBox: "0 0 24 24",
    fill: "none",
    stroke: "currentColor",
    strokeWidth: 1.8,
    strokeLinecap: "round" as const,
    strokeLinejoin: "round" as const,
    "aria-hidden": true,
  };
  switch (tab) {
    case "chat":
      return (
        <svg {...common}>
          <path d="M21 12a8 8 0 0 1-11.6 7.1L4 21l1.9-5.4A8 8 0 1 1 21 12z" />
        </svg>
      );
    case "tasks":
      return (
        <svg {...common}>
          <rect x="4" y="3" width="16" height="18" rx="2" />
          <path d="M8 8l1.5 1.5L12 7M8 14l1.5 1.5L12 13M14 8.5h2.5M14 14.5h2.5" />
        </svg>
      );
    case "projects":
      return (
        <svg {...common}>
          <path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z" />
        </svg>
      );
    case "automations":
      return (
        <svg {...common}>
          <circle cx="12" cy="12" r="9" />
          <path d="M12 7v5l3 2" />
          <path d="M12 3v2M21 12h-2M12 21v-2M3 12h2" />
        </svg>
      );
    case "sessions":
      return (
        <svg {...common}>
          <rect x="3" y="4" width="18" height="16" rx="2" />
          <path d="M3 9h18" />
          <path d="M8 4v5" />
        </svg>
      );
    case "status":
      return (
        <svg {...common}>
          <circle cx="12" cy="12" r="10" />
          <path d="M12 6v6l4 2" />
        </svg>
      );
    case "plugins":
      return (
        <svg {...common}>
          <path d="M9 3v4M15 3v4" />
          <rect x="6" y="7" width="12" height="7" rx="2" />
          <path d="M12 14v3a4 4 0 0 0 4 4h2" />
        </svg>
      );
    default:
      return (
        <svg {...common}>
          <circle cx="5" cy="12" r="1.6" />
          <circle cx="12" cy="12" r="1.6" />
          <circle cx="19" cy="12" r="1.6" />
        </svg>
      );
  }
}

/** The "More" landing page: a plain list into each overflowed tab. */
function MoreView({ onSelect }: { onSelect: (tab: Tab) => void }) {
  return (
    <div className="more-view">
      <ul className="more-list">
        {OVERFLOW_TABS.map((t) => (
          <li key={t}>
            <button onClick={() => onSelect(t)}>
              <TabIcon tab={t} />
              <span className="more-text">
                <span className="more-label">{TAB_LABELS[t]}</span>
                <span className="more-blurb">{TAB_BLURBS[t]}</span>
              </span>
              <span className="more-chevron">&rsaquo;</span>
            </button>
          </li>
        ))}
      </ul>
    </div>
  );
}

interface Route {
  tab: Tab;
  chatId: string | null;
  taskId: number | null;
  /** The project whose settings the Projects tab shows (`#projects/<name>`). */
  project: string | null;
}

function parseHash(): Route {
  const hash = window.location.hash.replace(/^#/, "");
  const none = { chatId: null, taskId: null, project: null };
  if (hash.startsWith("chat/")) return { ...none, tab: "chat", chatId: hash.slice(5) || null };
  if (hash.startsWith("tasks/")) {
    const id = Number(hash.slice(6));
    return { ...none, tab: "tasks", taskId: Number.isInteger(id) && id > 0 ? id : null };
  }
  if (hash.startsWith("projects/")) {
    let project: string | null = null;
    try {
      project = decodeURIComponent(hash.slice(9)) || null;
    } catch {
      // A malformed link: just the Projects tab.
    }
    return { ...none, tab: "projects", project };
  }
  // Deep links to the overflowed tabs stay valid — they just render with the
  // "More" tab highlighted rather than a tab of their own.
  if ((ALL_TABS as string[]).includes(hash))
    return { tab: hash as Tab, ...none };
  // Fall back to localStorage for users without a hash yet
  const saved = window.localStorage.getItem("yuki-tab");
  if (saved && (ALL_TABS as string[]).includes(saved))
    return { tab: saved as Tab, ...none };
  return { tab: "chat", ...none };
}

function App() {
  const [tab, setTab] = useState<Tab>(() => parseHash().tab);
  const [chatId, setChatId] = useState<string | null>(() => parseHash().chatId);
  const [taskId, setTaskId] = useState<number | null>(() => parseHash().taskId);
  const [project, setProject] = useState<string | null>(() => parseHash().project);

  /** A tab picked from the bar opens at its top, not a project's settings. */
  const selectTab = (t: Tab) => {
    setTab(t);
    setProject(null);
  };

  // Sync hash -> state on popstate (back/forward)
  useEffect(() => {
    const onHashChange = () => {
      const parsed = parseHash();
      setTab(parsed.tab);
      // Only update chatId when navigating to a chat hash — switching to
      // another tab shouldn't clear the remembered chat selection.
      if (parsed.tab === "chat") {
        setChatId(parsed.chatId);
      }
      if (parsed.tab === "tasks") {
        setTaskId(parsed.taskId);
      }
      setProject(parsed.project);
    };
    window.addEventListener("hashchange", onHashChange);
    return () => window.removeEventListener("hashchange", onHashChange);
  }, []);

  // Sync state -> hash + localStorage
  useEffect(() => {
    const hash =
      tab === "chat" && chatId
        ? `chat/${chatId}`
        : tab === "tasks" && taskId !== null
          ? `tasks/${taskId}`
          : tab === "projects" && project
            ? `projects/${encodeURIComponent(project)}`
            : tab;
    if (window.location.hash !== `#${hash}`) {
      window.location.hash = hash;
    }
    window.localStorage.setItem("yuki-tab", tab);
  }, [tab, chatId, taskId, project]);

  // Chat, Tasks and Automations stay mounted once visited and are only hidden
  // when another tab is showing, so switching back costs no requests: their
  // state is kept and the chat socket keeps it current. The rest are cheap
  // and remount each time.
  const [visited, setVisited] = useState<Set<Tab>>(() => new Set([tab]));
  if (!visited.has(tab)) setVisited(new Set(visited).add(tab));
  const pane = (t: Tab, view: ReactNode) =>
    (tab === t || visited.has(t)) && (
      <div className="tab-pane" hidden={tab !== t}>
        {view}
      </div>
    );

  const renderOther = () => {
    switch (tab) {
      case "chat":
      case "tasks":
      case "automations":
        return null;
      case "projects":
        return <ProjectsView configuring={project} onConfigure={setProject} />;
      case "status":
        return <StatusView />;
      case "plugins":
        return <PluginsView />;
      case "sessions":
        return <SessionsView />;
      default:
        return <MoreView onSelect={selectTab} />;
    }
  };

  // The overflow tab reads as active whenever one of its children is showing.
  const barTabs: Tab[] = ["chat", "tasks", "automations", "more"];
  const isActive = (t: Tab) =>
    t === "more" ? tab === "more" || OVERFLOW_TABS.includes(tab) : tab === t;

  return (
    <div className="root">
      <div className="tab-content">
        {pane("chat", <Chat selectedId={chatId} onSelectId={setChatId} visible={tab === "chat"} />)}
        {pane(
          "tasks",
          <TasksView selectedId={taskId} onSelectId={setTaskId} visible={tab === "tasks"} />,
        )}
        {pane("automations", <AutomationsView visible={tab === "automations"} />)}
        {renderOther()}
      </div>
      <nav className="tabbar" role="tablist">
        {barTabs.map((t) => (
          <button
            key={t}
            role="tab"
            aria-selected={isActive(t)}
            className={`tab ${isActive(t) ? "active" : ""}`}
            onClick={() => selectTab(t)}
          >
            <TabIcon tab={t} />
            <span className="tab-label">
              {t === "more" && OVERFLOW_TABS.includes(tab)
                ? TAB_LABELS[tab]
                : TAB_LABELS[t]}
            </span>
          </button>
        ))}
      </nav>
      <UpdatePrompt />
    </div>
  );
}

export default App;


