import { useEffect, useRef, useState } from "react";
import {
  addProject,
  browseDirectory,
  listProjects,
  removeProject,
  reorderProjects,
  setProjectInstructions,
} from "./chat/api";
import type { BrowseResult, Project } from "./chat/api";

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

/** One project's settings. For now: the instructions its agent runs get. */
function ProjectConfig({
  project,
  onBack,
  onSaved,
}: {
  project: Project;
  onBack: () => void;
  onSaved: (instructions: string) => void;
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
      onSaved(instructions);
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
    </div>
  );
}

export default function ProjectsView() {
  const [projects, setProjects] = useState<Project[]>([]);
  const [showForm, setShowForm] = useState(false);
  const [name, setName] = useState("");
  const [path, setPath] = useState("");
  const [showPicker, setShowPicker] = useState(false);
  const [loading, setLoading] = useState(false);
  const nameRef = useRef<HTMLInputElement>(null);
  const dragIdx = useRef<number | null>(null);
  const [dragOverIdx, setDragOverIdx] = useState<number | null>(null);
  const [configuring, setConfiguring] = useState<string | null>(null);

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
        onBack={() => setConfiguring(null)}
        onSaved={(instructions) =>
          setProjects((prev) =>
            prev.map((p) => (p.name === configured.name ? { ...p, instructions } : p)),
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
              </span>
              <span className="project-item-path">{p.path}</span>
            </div>
            <div className="project-item-actions">
              <button
                className="project-move-btn project-config-btn"
                onClick={() => setConfiguring(p.name)}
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
