import { useEffect, useRef, useState } from "react";
import {
  addProject,
  browseDirectory,
  listProjectDirs,
  listProjects,
  removeProject,
  reorderProjects,
  setProjectInstructions,
  setProjectPresets,
} from "./chat/api";
import type { BrowseResult, Project, SparsePreset } from "./chat/api";

/** Checked out in every sparse worktree on top of the preset (`sparse.ALWAYS_SPARSE`). */
const ALWAYS_SPARSE = [".claude/", ".agents/", ".github/"];

/** Normalize as the server does: forward slashes, no leading/trailing slash. */
function normalizeDir(raw: string): string {
  return raw
    .trim()
    .replace(/\\/g, "/")
    .split("/")
    .filter((p) => p && p !== ".")
    .join("/");
}

const parentOf = (path: string) => (path.includes("/") ? path.slice(0, path.lastIndexOf("/")) : "");

/** Edit one preset: its name, its directories (completed against the
 * default branch) and whether it's the project's default. */
function PresetEditor({
  project,
  preset,
  taken,
  onSave,
  onCancel,
}: {
  project: string;
  preset: SparsePreset | null;
  /** Names the other presets already use. */
  taken: string[];
  onSave: (preset: SparsePreset) => Promise<void>;
  onCancel: () => void;
}) {
  const [name, setName] = useState(preset?.name ?? "");
  const [paths, setPaths] = useState<string[]>(preset?.paths ?? []);
  const [isDefault, setIsDefault] = useState(preset?.is_default ?? false);
  const [typed, setTyped] = useState("");
  // Directory listings by parent ("" = the root), as fetched.
  const [listings, setListings] = useState<Record<string, string[]>>({});
  const [branch, setBranch] = useState("the default branch");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const requested = useRef(new Set<string>());

  const need = (parent: string) => {
    if (requested.current.has(parent)) return;
    requested.current.add(parent);
    listProjectDirs(project, parent)
      .then((r) => {
        setBranch(r.branch);
        setListings((cur) => ({ ...cur, [parent]: r.dirs }));
      })
      .catch(() => requested.current.delete(parent));
  };

  // The input completes against the level it's typing in.
  const typedNorm = typed.replace(/\\/g, "/").replace(/^\/+/, "");
  const typedParent = normalizeDir(parentOf(typedNorm));
  useEffect(() => need(typedParent), [typedParent]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => paths.forEach((p) => need(parentOf(p))), [paths]); // eslint-disable-line react-hooks/exhaustive-deps

  const suggestions = (listings[typedParent] ?? [])
    .filter((d) => d.toLowerCase().startsWith(typedNorm.toLowerCase()) && !paths.includes(d))
    .slice(0, 8);
  const missing = (path: string) => {
    const listing = listings[parentOf(path)];
    return listing !== undefined && !listing.includes(path);
  };

  const add = (raw: string) => {
    const path = normalizeDir(raw);
    if (!path || path.split("/").includes("..")) return;
    setPaths((cur) => (cur.includes(path) ? cur : [...cur, path]));
    setTyped("");
  };

  const trimmedName = name.trim();
  const nameTaken = taken.includes(trimmedName);
  const canSave = !!trimmedName && !nameTaken && paths.length > 0 && !saving;

  const save = async () => {
    setSaving(true);
    setError(null);
    try {
      await onSave({ name: trimmedName, paths, is_default: isDefault });
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      setSaving(false);
    }
  };

  return (
    <div className="modal-overlay" onClick={onCancel}>
      <div className="modal-content preset-editor" onClick={(e) => e.stopPropagation()}>
        <h3 className="modal-title">Sparse preset · {project}</h3>
        <label className="preset-editor-field">
          <span>Name</span>
          <input
            className="project-form-input"
            value={name}
            autoFocus
            placeholder="e.g. payments"
            onChange={(e) => setName(e.target.value)}
          />
        </label>
        {nameTaken && <p className="project-config-error">Another preset already has that name.</p>}

        <div className="preset-editor-label">
          Directories <small>(cone mode: each includes everything under it)</small>
        </div>
        <ul className="preset-editor-paths">
          {paths.map((p) => (
            <li key={p}>
              <code>{p}</code>
              {missing(p) && (
                <span className="preset-editor-missing" title="It can still be saved, e.g. if it is about to land">
                  ⚠ not on {branch}
                </span>
              )}
              <button
                className="preset-editor-remove"
                title="Remove"
                aria-label={`Remove ${p}`}
                onClick={() => setPaths((cur) => cur.filter((x) => x !== p))}
              >
                ×
              </button>
            </li>
          ))}
          <li className="preset-editor-input">
            <input
              className="project-form-input"
              value={typed}
              placeholder={paths.length ? "Add another directory…" : "Type a directory, e.g. services/"}
              onChange={(e) => setTyped(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  e.preventDefault();
                  add(typed);
                } else if (e.key === "Tab" && suggestions.length && typedNorm) {
                  // Complete to the first match and descend into it.
                  e.preventDefault();
                  setTyped(`${suggestions[0]}/`);
                }
              }}
            />
          </li>
        </ul>
        {suggestions.length > 0 && (
          <ul className="preset-editor-suggestions">
            {suggestions.map((d) => (
              <li key={d}>
                <button className="preset-editor-suggestion" onClick={() => add(d)} title="Add this directory">
                  {d}
                </button>
                <button
                  className="preset-editor-descend"
                  onClick={() => setTyped(`${d}/`)}
                  title="Show its subdirectories"
                  aria-label={`Show subdirectories of ${d}`}
                >
                  ›
                </button>
              </li>
            ))}
          </ul>
        )}
        <p className="project-config-hint">
          Always included: files at the repo root, {ALWAYS_SPARSE.join(", ")}
        </p>

        <label className="preset-editor-check">
          <input type="checkbox" checked={isDefault} onChange={(e) => setIsDefault(e.target.checked)} />
          Default for new tasks in this project
        </label>

        {error && <p className="project-config-error">{error}</p>}
        <div className="project-form-actions preset-editor-actions">
          <button className="project-cancel-btn" onClick={onCancel}>
            Cancel
          </button>
          <button className="new-chat-btn" onClick={save} disabled={!canSave}>
            {saving ? "Saving…" : "Save preset"}
          </button>
        </div>
      </div>
    </div>
  );
}

/** A project's sparse presets: listed, starred, edited one at a time. Every
 * change saves the whole list. */
function PresetsSection({
  project,
  onSaved,
}: {
  project: Project;
  onSaved: (presets: SparsePreset[]) => void;
}) {
  // null: closed; "new": a new preset; otherwise the index being edited.
  const [editing, setEditing] = useState<number | "new" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const presets = project.presets;

  const save = async (next: SparsePreset[]) => {
    setError(null);
    onSaved(await setProjectPresets(project.name, next));
  };
  const quietly = (next: SparsePreset[]) =>
    save(next).catch((e) => setError(e instanceof Error ? e.message : String(e)));

  // Starring one unstars the rest: at most one default.
  const withDefault = (list: SparsePreset[], idx: number | null) =>
    list.map((p, i) => ({ ...p, is_default: i === idx }));

  return (
    <div className="project-presets">
      <div className="project-config-label">Sparse checkout presets</div>
      <p className="project-config-hint">
        Named sets of directories a worktree task can be limited to, picked under "Work in a git
        worktree" in the task form. ★ marks the one preselected for new tasks.
      </p>
      {presets.length === 0 && <p className="project-presets-empty">No presets: tasks get a full checkout.</p>}
      <ul className="project-presets-list">
        {presets.map((p, idx) => (
          <li key={p.name} className="project-preset">
            <button
              className={`project-preset-star${p.is_default ? " on" : ""}`}
              title={p.is_default ? "Default for new tasks (click to unset)" : "Make this the default for new tasks"}
              aria-label={p.is_default ? "Unset default" : "Make default"}
              onClick={() => quietly(withDefault(presets, p.is_default ? null : idx))}
            >
              {p.is_default ? "★" : "☆"}
            </button>
            <div className="project-preset-info">
              <span className="project-preset-name">{p.name}</span>
              <span className="project-preset-paths">{p.paths.join(" · ")}</span>
            </div>
            <div className="project-preset-actions">
              <button className="project-cancel-btn" onClick={() => setEditing(idx)}>
                Edit
              </button>
              <button
                className="project-cancel-btn"
                onClick={() => {
                  if (confirm(`Delete preset "${p.name}"? Tasks already using it keep their checkout.`))
                    quietly(presets.filter((_, i) => i !== idx));
                }}
              >
                Delete
              </button>
            </div>
          </li>
        ))}
      </ul>
      <div className="project-form-actions">
        <button className="new-chat-btn" onClick={() => setEditing("new")}>
          + New preset
        </button>
        {error && <span className="project-config-error">{error}</span>}
      </div>
      {editing !== null && (
        <PresetEditor
          project={project.name}
          preset={editing === "new" ? null : presets[editing]}
          taken={presets.filter((_, i) => i !== editing).map((p) => p.name)}
          onCancel={() => setEditing(null)}
          onSave={async (preset) => {
            const next =
              editing === "new" ? [...presets, preset] : presets.map((p, i) => (i === editing ? preset : p));
            const idx = next.indexOf(preset);
            await save(preset.is_default ? withDefault(next, idx) : next);
            setEditing(null);
          }}
        />
      )}
    </div>
  );
}

function FolderPicker({
  onSelect,
  onCancel,
}: {
  onSelect: (path: string) => void;
  onCancel: () => void;
}) {
  const [browse, setBrowse] = useState<BrowseResult | null>(null);
  const [loading, setLoading] = useState(true);
  const [manualPath, setManualPath] = useState("");

  const navigate = (path: string) => {
    setLoading(true);
    browseDirectory(path)
      .then((r) => {
        setBrowse(r);
        setManualPath(r.path);
      })
      .catch(console.error)
      .finally(() => setLoading(false));
  };

  useEffect(() => {
    navigate("");
  }, []);

  return (
    <div className="modal-overlay" onClick={onCancel}>
      <div className="modal-content folder-picker" onClick={(e) => e.stopPropagation()}>
        <h3 className="modal-title">Select Folder</h3>

        <div className="folder-picker-path-row">
          <input
            className="folder-picker-path-input"
            value={manualPath}
            onChange={(e) => setManualPath(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") navigate(manualPath);
            }}
            placeholder="Type a path and press Enter"
          />
          <button className="folder-picker-go" onClick={() => navigate(manualPath)}>
            Go
          </button>
        </div>

        {browse && browse.parent !== null && (
          <button className="folder-picker-up" onClick={() => navigate(browse.parent!)}>
            .. (up)
          </button>
        )}

        <ul className="folder-picker-list">
          {loading && <li className="folder-picker-loading">Loading...</li>}
          {!loading && browse && browse.dirs.length === 0 && (
            <li className="folder-picker-empty">No subdirectories</li>
          )}
          {!loading &&
            browse?.dirs.map((d) => (
              <li key={d.path}>
                <button
                  className="folder-picker-dir"
                  onClick={() => navigate(d.path)}
                >
                  {d.name}
                </button>
              </li>
            ))}
        </ul>

        <div className="folder-picker-actions">
          <button
            className="new-chat-btn"
            onClick={() => onSelect(browse?.path || manualPath)}
            disabled={!browse?.path && !manualPath.trim()}
          >
            Select This Folder
          </button>
          <button className="project-cancel-btn" onClick={onCancel}>
            Cancel
          </button>
        </div>
      </div>
    </div>
  );
}

/** One project's settings: the instructions its agent runs get, and its
 * sparse checkout presets. */
function ProjectConfig({
  project,
  onBack,
  onSaved,
}: {
  project: Project;
  onBack: () => void;
  onSaved: (changes: Partial<Project>) => void;
}) {
  const [instructions, setInstructions] = useState(project.instructions);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const dirty = instructions !== project.instructions;

  const save = async () => {
    setSaving(true);
    setError(null);
    try {
      await setProjectInstructions(project.name, instructions);
      onSaved({ instructions });
      setSaved(true);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="projects-view project-config">
      <div className="projects-header">
        <button className="project-cancel-btn" onClick={onBack}>
          &larr; Projects
        </button>
      </div>
      <h2 className="project-config-name">{project.name}</h2>
      <div className="project-item-path project-config-path">{project.path}</div>

      <label className="project-config-label" htmlFor="project-instructions">
        Project instructions
      </label>
      <p className="project-config-hint">
        Appended after the system prompt of every agent session that runs in this project
        (chats, tasks and automations, including task worktrees inside it). Leave empty for none.
      </p>
      <textarea
        id="project-instructions"
        className="project-form-input project-config-textarea"
        value={instructions}
        onChange={(e) => {
          setInstructions(e.target.value);
          setSaved(false);
        }}
        onKeyDown={(e) => {
          if (e.key === "Enter" && (e.metaKey || e.ctrlKey) && dirty) save();
        }}
        placeholder="e.g. Run the test suite before committing. Prefer small PRs."
        rows={14}
        disabled={saving}
      />
      <div className="project-form-actions">
        <button className="new-chat-btn" onClick={save} disabled={saving || !dirty}>
          {saving ? "Saving…" : "Save"}
        </button>
        <button
          className="project-cancel-btn"
          onClick={() => setInstructions(project.instructions)}
          disabled={saving || !dirty}
        >
          Revert
        </button>
        {saved && !dirty && <span className="project-config-status">Saved</span>}
        {error && <span className="project-config-error">{error}</span>}
      </div>

      <PresetsSection project={project} onSaved={(presets) => onSaved({ presets })} />
    </div>
  );
}

export default function ProjectsView({
  configuring,
  onConfigure,
}: {
  /** The project whose settings are open (`#projects/<name>`), if any. */
  configuring: string | null;
  onConfigure: (name: string | null) => void;
}) {
  const [projects, setProjects] = useState<Project[]>([]);
  const [showForm, setShowForm] = useState(false);
  const [name, setName] = useState("");
  const [path, setPath] = useState("");
  const [showPicker, setShowPicker] = useState(false);
  const [loading, setLoading] = useState(false);
  const nameRef = useRef<HTMLInputElement>(null);
  const dragIdx = useRef<number | null>(null);
  const [dragOverIdx, setDragOverIdx] = useState<number | null>(null);

  useEffect(() => {
    listProjects().then(setProjects).catch(console.error);
  }, []);

  useEffect(() => {
    if (showForm) nameRef.current?.focus();
  }, [showForm]);

  const handleAdd = async () => {
    const trimName = name.trim();
    const trimPath = path.trim();
    if (!trimName || !trimPath) return;
    setLoading(true);
    try {
      await addProject(trimName, trimPath);
      setProjects((prev) => [
        {
          name: trimName,
          path: trimPath,
          instructions: prev.find((p) => p.name === trimName)?.instructions ?? "",
          presets: prev.find((p) => p.name === trimName)?.presets ?? [],
        },
        ...prev.filter((p) => p.name !== trimName),
      ]);
      setName("");
      setPath("");
      setShowForm(false);
    } catch (e) {
      console.error(e);
    } finally {
      setLoading(false);
    }
  };

  const handleRemove = async (projectName: string) => {
    if (!confirm(`Remove project "${projectName}"?`)) return;
    try {
      await removeProject(projectName);
      setProjects((prev) => prev.filter((p) => p.name !== projectName));
    } catch (e) {
      console.error(e);
    }
  };

  const autoNameFromPath = (dirPath: string) => {
    setPath(dirPath);
    if (!name.trim()) {
      const parts = dirPath.replace(/[\\/]+$/, "").split(/[\\/]/);
      const last = parts[parts.length - 1];
      if (last) setName(last);
    }
  };

  const handleDragStart = (idx: number) => {
    dragIdx.current = idx;
  };

  const handleDragOver = (e: React.DragEvent, idx: number) => {
    e.preventDefault();
    setDragOverIdx(idx);
  };

  const handleDrop = async (targetIdx: number) => {
    const fromIdx = dragIdx.current;
    dragIdx.current = null;
    setDragOverIdx(null);
    if (fromIdx === null || fromIdx === targetIdx) return;

    const reordered = [...projects];
    const [moved] = reordered.splice(fromIdx, 1);
    reordered.splice(targetIdx, 0, moved);
    setProjects(reordered);

    try {
      await reorderProjects(reordered.map((p) => p.name));
    } catch (e) {
      console.error(e);
      // Revert on failure
      listProjects().then(setProjects).catch(console.error);
    }
  };

  const handleDragEnd = () => {
    dragIdx.current = null;
    setDragOverIdx(null);
  };

  const moveProject = async (idx: number, direction: -1 | 1) => {
    const targetIdx = idx + direction;
    if (targetIdx < 0 || targetIdx >= projects.length) return;

    const reordered = [...projects];
    [reordered[idx], reordered[targetIdx]] = [reordered[targetIdx], reordered[idx]];
    setProjects(reordered);

    try {
      await reorderProjects(reordered.map((p) => p.name));
    } catch (e) {
      console.error(e);
      listProjects().then(setProjects).catch(console.error);
    }
  };

  const configured = projects.find((p) => p.name === configuring);
  if (configured) {
    return (
      <ProjectConfig
        key={configured.name}
        project={configured}
        onBack={() => onConfigure(null)}
        onSaved={(changes) =>
          setProjects((prev) =>
            prev.map((p) => (p.name === configured.name ? { ...p, ...changes } : p)),
          )
        }
      />
    );
  }

  return (
    <div className="projects-view">
      <div className="projects-header">
        <h2>Projects</h2>
        <button className="new-chat-btn" onClick={() => setShowForm(true)}>
          + Add Project
        </button>
      </div>

      {showForm && (
        <div className="project-add-form">
          <input
            ref={nameRef}
            className="project-form-input"
            placeholder="Project name"
            value={name}
            onChange={(e) => setName(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") handleAdd();
              if (e.key === "Escape") {
                setShowForm(false);
                setName("");
                setPath("");
              }
            }}
            disabled={loading}
          />
          <div className="project-path-row">
            <input
              className="project-form-input project-form-path"
              placeholder="Local directory path"
              value={path}
              onChange={(e) => setPath(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") handleAdd();
                if (e.key === "Escape") {
                  setShowForm(false);
                  setName("");
                  setPath("");
                }
              }}
              disabled={loading}
            />
            <button
              className="browse-btn"
              onClick={() => setShowPicker(true)}
              type="button"
              title="Browse folders"
            >
              Browse
            </button>
          </div>
          <div className="project-form-actions">
            <button
              className="new-chat-btn"
              onClick={handleAdd}
              disabled={loading || !name.trim() || !path.trim()}
            >
              Add
            </button>
            <button
              className="project-cancel-btn"
              onClick={() => {
                setShowForm(false);
                setName("");
                setPath("");
              }}
            >
              Cancel
            </button>
          </div>
        </div>
      )}

      {showPicker && (
        <FolderPicker
          onSelect={(p) => {
            autoNameFromPath(p);
            setShowPicker(false);
          }}
          onCancel={() => setShowPicker(false)}
        />
      )}

      {projects.length === 0 && !showForm && (
        <p className="projects-empty">
          No projects yet. Add one to get started.
        </p>
      )}

      <ul className="projects-list">
        {projects.map((p, idx) => (
          <li
            key={p.name}
            className={`project-item${dragOverIdx === idx ? " project-drag-over" : ""}`}
            draggable
            onDragStart={() => handleDragStart(idx)}
            onDragOver={(e) => handleDragOver(e, idx)}
            onDrop={() => handleDrop(idx)}
            onDragEnd={handleDragEnd}
          >
            <span className="project-drag-handle" title="Drag to reorder">&#x2630;</span>
            <div className="project-item-info">
              <span className="project-item-name">
                {p.name}
                {p.instructions.trim() && (
                  <span className="project-item-badge" title="Has project instructions">
                    instructions
                  </span>
                )}
                {p.presets.length > 0 && (
                  <span
                    className="project-item-badge"
                    title={`Sparse presets: ${p.presets.map((x) => x.name).join(", ")}`}
                  >
                    {p.presets.length} {p.presets.length === 1 ? "preset" : "presets"}
                  </span>
                )}
              </span>
              <span className="project-item-path">{p.path}</span>
            </div>
            <div className="project-item-actions">
              <button
                className="project-move-btn project-config-btn"
                onClick={() => onConfigure(p.name)}
                title="Configure project"
                aria-label="Configure project"
              >
                &#x2699;
              </button>
              <button
                className="project-move-btn"
                onClick={() => moveProject(idx, -1)}
                disabled={idx === 0}
                title="Move up"
                aria-label="Move up"
              >
                &#x25B2;
              </button>
              <button
                className="project-move-btn"
                onClick={() => moveProject(idx, 1)}
                disabled={idx === projects.length - 1}
                title="Move down"
                aria-label="Move down"
              >
                &#x25BC;
              </button>
              <button
                className="project-remove-btn"
                onClick={() => handleRemove(p.name)}
                title="Remove project"
                aria-label="Remove project"
              >
                &times;
              </button>
            </div>
          </li>
        ))}
      </ul>
    </div>
  );
}
