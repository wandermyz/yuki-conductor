import { useEffect, useState } from "react";
import { uploadFile } from "../chat/api";
import type { AttachmentRef, HarnessInfo, Project } from "../chat/api";
import { HarnessIcon, ModelPicker, NewSessionPicker } from "../chat/shared";
import Markdown from "../Markdown";
import { imageMarkers, insertAt, pastedFiles, withoutMarker } from "../paste";
import { createTask, editTask } from "./api";
import type { Task, TaskDetail, TaskInput } from "./api";
import { DRAFT_KEY, loadDraft } from "./draft";

/** The Checkout select's "Manage presets…" entry, which opens the project's settings. */
const MANAGE = "__manage__";

/**
 * Create a task, or edit one nobody has picked up yet. A new task's agent and
 * project were chosen in the picker (`picked`) or come from its saved draft;
 * either way the title shows them, and clicking it reopens the same picker.
 */
export default function TaskForm({
  task,
  picked,
  tasks,
  harnesses,
  projects,
  onSaved,
  onCancel,
}: {
  task?: TaskDetail;
  /** `model` set (even to null): a Recent setup, applied over a saved draft too. */
  picked?: { harness: string | null; project: string; model?: string | null };
  /** The board, to pick dependencies from. */
  tasks: Task[];
  harnesses: HarnessInfo[];
  projects: Project[];
  onSaved: (task: Task) => void;
  onCancel: () => void;
}) {
  const [draft] = useState(() => (task ? null : loadDraft()));
  const [input, setInput] = useState<TaskInput>(
    () =>
      (draft && {
        ...draft.input,
        depends_on: draft.input.depends_on ?? [],
        ...(picked?.model !== undefined && {
          harness: picked.harness ?? draft.input.harness,
          project: picked.project,
          model: picked.model,
          // Another project's presets: start on its default.
          sparse_preset:
            picked.project === draft.input.project ? draft.input.sparse_preset : undefined,
        }),
      }) ?? {
        title: task?.title ?? "",
        body: task?.body ?? "",
        project: task?.project ?? picked?.project ?? "",
        // Empty means the server's default harness.
        harness: task?.harness ?? picked?.harness ?? "",
        model: task?.model ?? picked?.model ?? null,
        use_worktree: task?.use_worktree ?? true,
        // A new task starts on the project's default preset (undefined).
        sparse_preset: task ? task.sparse_preset : undefined,
        wait_for_mcp: task?.wait_for_mcp ?? false,
        skip_permissions: task?.skip_permissions ?? false,
        depends_on: task?.depends_on ?? [],
      },
  );
  const [uploads, setUploads] = useState<AttachmentRef[]>(draft?.uploads ?? []);
  const [preview, setPreview] = useState(false);
  const [picking, setPicking] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const hasDraft = !task && (!!input.title.trim() || !!input.body.trim() || uploads.length > 0);

  useEffect(() => {
    if (task) return;
    if (hasDraft) localStorage.setItem(DRAFT_KEY, JSON.stringify({ input, uploads }));
    else localStorage.removeItem(DRAFT_KEY);
  }, [task, hasDraft, input, uploads]);

  const discard = () => {
    localStorage.removeItem(DRAFT_KEY);
    onCancel();
  };

  const presets = projects.find((p) => p.name === input.project)?.presets ?? [];
  const defaultPreset = presets.find((p) => p.is_default)?.name ?? null;
  // undefined: the project's default, which the server resolves on create.
  const presetName = input.sparse_preset === undefined ? defaultPreset : input.sparse_preset;
  const selectedPreset = presets.find((p) => p.name === presetName);

  const byId = new Map(tasks.map((t) => [t.id, t]));
  // Done tasks wouldn't hold anything back, so only open ones are offered.
  const dependable = tasks.filter(
    (t) => t.id !== task?.id && t.status !== "done" && !input.depends_on.includes(t.id),
  );

  const set = <K extends keyof TaskInput>(key: K, value: TaskInput[K]) =>
    setInput((cur) => ({ ...cur, [key]: value }));

  /** Upload `files`; pasted images also get an inline marker at `markerAt`. */
  const addFiles = async (files: File[], markerAt?: number) => {
    try {
      const added = await Promise.all(files.map(uploadFile));
      setUploads((cur) => [...cur, ...added]);
      if (markerAt !== undefined)
        setInput((cur) => ({ ...cur, body: insertAt(cur.body, markerAt, imageMarkers(added)) }));
    } catch (e) {
      setError(String(e));
    }
  };

  const removeUpload = (u: AttachmentRef) => {
    setUploads((cur) => cur.filter((x) => x.id !== u.id));
    setInput((cur) => ({ ...cur, body: withoutMarker(cur.body, u) }));
  };

  const save = async (draft = false) => {
    if (!(input.title.trim() || input.body.trim()) || !input.project) return;
    setSaving(true);
    setError(null);
    try {
      const attachment_ids = uploads.map((u) => u.id);
      // An edit only sends the preset when it changed: resending the name
      // would re-read a preset edited (or deleted) since the task was saved.
      const { sparse_preset, ...rest } = input;
      const saved = task
        ? await editTask(task.id, {
            ...rest,
            ...(sparse_preset !== task.sparse_preset && { sparse_preset }),
            attachment_ids,
          })
        : await createTask({ ...input, attachment_ids, draft });
      if (!task) localStorage.removeItem(DRAFT_KEY);
      onSaved(saved);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      setSaving(false);
    }
  };

  return (
    <div className="modal-overlay">
      <div className="modal-content task-form">
        <h3 className="modal-title">
          {task ? `Edit task #${task.id}` : "New task"}
          <button
            className="picker-step-context task-form-repick"
            title="Change agent or project"
            onClick={() => setPicking(true)}
          >
            {harnesses.length > 1 && (
              <>
                <HarnessIcon name={input.harness} />
                {harnesses.find((h) => h.name === input.harness)?.label ?? input.harness}
                {" · "}
              </>
            )}
            {input.project || "No project"}
            <span className="task-form-repick-hint">Change</span>
          </button>
        </h3>

        <ModelPicker
          harness={harnesses.find((h) => h.name === input.harness) ?? (!input.harness ? harnesses[0] : undefined)}
          model={input.model ?? null}
          onChange={(model) => set("model", model)}
          title="Model for this task"
        />

        <input
          className="task-form-title"
          placeholder="Title (optional: defaults to the description)"
          value={input.title}
          autoFocus
          onChange={(e) => set("title", e.target.value)}
        />

        <div className="task-form-tabs">
          <button className={!preview ? "active" : ""} onClick={() => setPreview(false)}>
            Write
          </button>
          <button className={preview ? "active" : ""} onClick={() => setPreview(true)}>
            Preview
          </button>
        </div>
        {preview ? (
          <div className="task-form-preview">
            {input.body.trim() ? <Markdown text={input.body} breaks /> : <p className="placeholder">Nothing to preview</p>}
          </div>
        ) : (
          <textarea
            className="task-form-body"
            placeholder="What should the agent do? Markdown and ```mermaid diagrams work. Paste images or files to attach them."
            value={input.body}
            rows={8}
            onChange={(e) => set("body", e.target.value)}
            onPaste={(e) => {
              const files = pastedFiles(e);
              if (!files.length) return;
              e.preventDefault();
              addFiles(files, e.currentTarget.selectionStart);
            }}
          />
        )}

        <label className="task-form-check">
          <input
            type="checkbox"
            checked={input.use_worktree}
            onChange={(e) => set("use_worktree", e.target.checked)}
          />
          <span>
            Work in a git worktree
            <small>A fresh branch from the default branch. Leave off for read-only tasks.</small>
          </span>
        </label>

        {input.use_worktree && (presets.length > 0 || input.sparse_preset) && (
          <div className="task-form-sparse">
            <label>
              <span className="task-form-deps-label">Checkout</span>
              <select
                value={presetName ?? ""}
                title="Limit the worktree to a few directories (sparse checkout)"
                onChange={(e) => {
                  if (e.target.value === MANAGE) {
                    window.location.hash = `projects/${encodeURIComponent(input.project)}`;
                    return;
                  }
                  set("sparse_preset", e.target.value || null);
                }}
              >
                <option value="">Full checkout</option>
                {presets.map((p) => (
                  <option key={p.name} value={p.name}>
                    {p.name}
                    {p.is_default ? " ★" : ""}
                  </option>
                ))}
                {presetName && !selectedPreset && (
                  <option value={presetName}>{presetName} (as saved)</option>
                )}
                {!task && <option value={MANAGE}>Manage presets…</option>}
              </select>
            </label>
            <small>
              {selectedPreset
                ? selectedPreset.paths.join(" · ")
                : presetName
                  ? (task?.sparse_paths ?? []).join(" · ")
                  : "Every directory in the repo"}
            </small>
          </div>
        )}

        <label className="task-form-check">
          <input
            type="checkbox"
            checked={input.wait_for_mcp}
            onChange={(e) => set("wait_for_mcp", e.target.checked)}
          />
          <span>
            Wait for MCP
            <small>Wait up to 30 seconds for MCP tools at startup.</small>
          </span>
        </label>

        <label className="task-form-check">
          <input
            type="checkbox"
            checked={input.skip_permissions}
            onChange={(e) => set("skip_permissions", e.target.checked)}
          />
          <span>
            Skip Permissions
            <small>Bypass approval checks and the Codex sandbox for this task.</small>
          </span>
        </label>

        <div className="task-form-deps">
          <span className="task-form-deps-label">Waits for</span>
          {input.depends_on.map((id) => (
            <span key={id} className="task-file-chip">
              #{id} {byId.get(id)?.title ?? ""}
              <button
                title="Remove this dependency"
                onClick={() => set("depends_on", input.depends_on.filter((d) => d !== id))}
              >
                ×
              </button>
            </span>
          ))}
          {dependable.length > 0 && (
            <select
              value=""
              title="This task isn't picked up until every task it waits for is Ready for Review or Done"
              onChange={(e) => e.target.value && set("depends_on", [...input.depends_on, Number(e.target.value)])}
            >
              <option value="">{input.depends_on.length ? "Add another task…" : "Add a task to finish first…"}</option>
              {dependable.map((t) => (
                <option key={t.id} value={t.id}>
                  #{t.id} {t.title}
                </option>
              ))}
            </select>
          )}
          {!dependable.length && !input.depends_on.length && <small>No open tasks to wait for</small>}
        </div>

        <div className="task-form-files">
          {uploads.map((u) => (
            <span key={u.id} className="task-file-chip">
              📎 {u.filename}
              <button onClick={() => removeUpload(u)}>×</button>
            </span>
          ))}
          <label className="task-attach-btn">
            Attach files
            <input type="file" multiple hidden onChange={(e) => addFiles(Array.from(e.target.files ?? []))} />
          </label>
        </div>

        {error && <p className="task-error">{error}</p>}

        <div className="modal-actions task-form-actions">
          {hasDraft && (
            <button className="task-form-discard" title="Clear this form" onClick={discard}>
              Discard
            </button>
          )}
          <button onClick={onCancel}>Cancel</button>
          {!task && (
            <button
              title="Save the task without queueing it for an agent"
              disabled={saving || !(input.title.trim() || input.body.trim()) || !input.project}
              onClick={() => save(true)}
            >
              Save as draft
            </button>
          )}
          <button
            className="primary"
            disabled={saving || !(input.title.trim() || input.body.trim()) || !input.project}
            onClick={() => save()}
          >
            {saving ? "Saving…" : task ? "Save" : "Create task"}
          </button>
        </div>
      </div>
      {picking && (
        <NewSessionPicker
          harnesses={harnesses}
          projects={projects}
          allowNoProject={false}
          onPick={(harness, project) => {
            // `harness` is null only without a harness list: keep the current one.
            setInput((cur) => ({
              ...cur,
              harness: harness ?? cur.harness,
              model: harness && harness !== cur.harness ? null : cur.model,
              project: project ?? cur.project,
              // Another project's presets: start on its default.
              sparse_preset: project && project !== cur.project ? undefined : cur.sparse_preset,
            }));
            setPicking(false);
          }}
          onCancel={() => setPicking(false)}
        />
      )}
    </div>
  );
}
