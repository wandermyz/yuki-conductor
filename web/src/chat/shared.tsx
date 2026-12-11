/** Pieces the chat and the taskboard both draw. */
import { useState } from "react";
import type { MouseEvent } from "react";
import { createPortal } from "react-dom";
import type { HarnessInfo, ModelOption, Project, RecentSetup, StreamStep } from "./api";
import { HARNESS_ICONS } from "./harnessIcons";

export function HarnessIcon({ name }: { name: string | null }) {
  const [failed, setFailed] = useState<string>();
  if (name && failed === name) return <span className="chat-list-harness">{name}</span>;
  const src = name ? HARNESS_ICONS[name] ?? `/api/harnesses/${encodeURIComponent(name)}/icon` : undefined;
  return src ? <img className="harness-icon" src={src} onError={() => { if (name) setFailed(name); }} alt="" aria-hidden="true" /> : null;
}

/**
 * The two-step "which agent, which project" modal that starts a conversation
 * or a task. The agent step is skipped when only one harness is available.
 *
 * Rendered into `document.body`, so it looks the same wherever it's opened
 * rather than picking up the host view's styles (e.g. `.tasks-view button`).
 */
export function NewSessionPicker({
  harnesses,
  projects,
  allowNoProject,
  defaultDir,
  onPick,
  onCancel,
}: {
  harnesses: HarnessInfo[];
  projects: Project[];
  /** Offer "No project" (the default working directory) as a choice. */
  allowNoProject: boolean;
  /** Where "No project" runs, shown under it; a generic label until known. */
  defaultDir?: string | null;
  /** `harness` is null only when no harness list is known; the server picks its default. */
  onPick: (harness: string | null, project: string | null) => void;
  onCancel: () => void;
}) {
  const [chosen, setChosen] = useState<string | null>(null);
  // Derived rather than stored, so a harness list that arrives after the
  // picker opened still decides whether there is anything to ask.
  const single = harnesses.length <= 1;
  const harness = single ? (harnesses[0]?.name ?? null) : chosen;
  const label = harnesses.find((h) => h.name === harness)?.label ?? harness;

  return createPortal(
    <div className="modal-overlay" onClick={onCancel}>
      <div className="modal-content project-picker" onClick={(e) => e.stopPropagation()}>
        {!single && chosen === null ? (
          <>
            <h3 className="modal-title">Select Agent</h3>
            <ul className="project-picker-list">
              {harnesses.map((h) => (
                <li key={h.name}>
                  <button className="project-picker-item harness-picker-item" onClick={() => setChosen(h.name)}>
                    <HarnessIcon name={h.name} />
                    <span className="harness-picker-text">
                      <span className="project-picker-name">{h.label}</span>
                      <span className="project-picker-path">{h.name}</span>
                    </span>
                  </button>
                </li>
              ))}
            </ul>
            <div className="modal-actions">
              <button className="modal-close-btn" onClick={onCancel}>Cancel</button>
            </div>
          </>
        ) : (
          <>
            <h3 className="modal-title">
              Select Project
              {!single && (
                <span className="picker-step-context">
                  <HarnessIcon name={harness} />
                  {label}
                </span>
              )}
            </h3>
            <ul className="project-picker-list">
              {allowNoProject && (
                <li>
                  <button className="project-picker-item" onClick={() => onPick(harness, null)}>
                    <span className="project-picker-name">No project</span>
                    <span className="project-picker-path">{defaultDir || "Default working directory"}</span>
                  </button>
                </li>
              )}
              {projects.map((p) => (
                <li key={p.name}>
                  <button className="project-picker-item" onClick={() => onPick(harness, p.name)}>
                    <span className="project-picker-name">{p.name}</span>
                    <span className="project-picker-path">{p.path}</span>
                  </button>
                </li>
              ))}
              {!allowNoProject && projects.length === 0 && (
                <li className="placeholder">No projects — add one in Projects</li>
              )}
            </ul>
            <div className="modal-actions">
              {!single && (
                <button className="modal-close-btn" onClick={() => setChosen(null)}>Back</button>
              )}
              <button className="modal-close-btn" onClick={onCancel}>Cancel</button>
            </div>
          </>
        )}
      </div>
    </div>,
    document.body,
  );
}

/**
 * The "Recent" button beside "+ New": a menu of the last few (agent, project,
 * model) combinations, one click to start with one instead of going through
 * `NewSessionPicker`. Setups this machine can no longer run (a disabled
 * harness, a removed project or model alias) are left out.
 *
 * The menu is a portal positioned under the button, for the same reason the
 * picker is one: the host view's button styles don't leak into it.
 */
/** Matches `.recent-setups-menu`'s width in chat.css. */
const RECENT_MENU_WIDTH = 300;

export function RecentSetupsButton({
  load,
  harnesses,
  projects,
  allowNoProject,
  onPick,
  className,
}: {
  load: () => Promise<RecentSetup[]>;
  harnesses: HarnessInfo[];
  projects: Project[];
  allowNoProject: boolean;
  onPick: (setup: RecentSetup) => void;
  className?: string;
}) {
  const [anchor, setAnchor] = useState<DOMRect | null>(null);
  const [setups, setSetups] = useState<RecentSetup[] | null>(null);

  const open = (e: MouseEvent<HTMLButtonElement>) => {
    setAnchor(e.currentTarget.getBoundingClientRect());
    setSetups(null);
    load()
      .then(setSetups)
      .catch((err) => {
        console.error(err);
        setSetups([]);
      });
  };
  const close = () => setAnchor(null);

  const usable = (setups ?? []).filter((s) => {
    const h = harnesses.find((x) => x.name === s.harness);
    if (harnesses.length > 0 && !h) return false;
    if (s.project === null ? !allowNoProject : !projects.some((p) => p.name === s.project)) return false;
    return !s.model || !h || h.models.some((m) => m.id === s.model);
  });

  return (
    <>
      <button className={className} onClick={anchor ? close : open} title="Start with a recent agent, project and model">
        Recent
      </button>
      {anchor &&
        createPortal(
          <div className="recent-setups-overlay" onClick={close}>
            <div
              className="recent-setups-menu"
              style={{
                top: anchor.bottom + 4,
                // Under the button, kept on screen at either edge.
                left: Math.max(8, Math.min(anchor.left, window.innerWidth - RECENT_MENU_WIDTH - 8)),
              }}
              onClick={(e) => e.stopPropagation()}
            >
              {setups === null ? (
                <div className="recent-setups-empty">Loading…</div>
              ) : usable.length === 0 ? (
                <div className="recent-setups-empty">Nothing recent yet</div>
              ) : (
                usable.map((s) => {
                  const h = harnesses.find((x) => x.name === s.harness);
                  const modelId = s.model ?? h?.default_model ?? null;
                  const modelLabel = h?.models.find((m) => m.id === modelId)?.label ?? modelId;
                  return (
                    <button
                      key={`${s.harness}|${s.project ?? ""}|${s.model ?? ""}`}
                      className="project-picker-item harness-picker-item"
                      onClick={() => {
                        close();
                        onPick(s);
                      }}
                    >
                      <HarnessIcon name={s.harness} />
                      <span className="harness-picker-text">
                        <span className="project-picker-name">{s.project ?? "No project"}</span>
                        <span className="project-picker-path">
                          {h?.label ?? s.harness}
                          {modelLabel && ` · ${modelLabel}${s.model ? "" : " (default)"}`}
                        </span>
                      </span>
                    </button>
                  );
                })
              )}
            </div>
          </div>,
          document.body,
        )}
    </>
  );
}

const STEP_ICONS: Record<StreamStep["kind"], string> = {
  init: "●",
  text: "✎",
  thinking: "…",
  tool_use: "▸",
  tool_result: "↳",
};

/** How many trailing steps stay visible; older ones collapse away. */
const VISIBLE_STEPS = 8;

/** A step's whole text: the label is a one-line cut of it. A tool result's
 *  label is all the backend keeps, so expanding it just unwraps the line. */
function fullText(step: StreamStep): string {
  const { name, summary, text } = step.detail;
  if ((step.kind === "text" || step.kind === "thinking") && typeof text === "string") return text;
  if (step.kind === "tool_use" && typeof name === "string" && typeof summary === "string") {
    return summary ? `${name}(${summary})` : name;
  }
  return step.label;
}

export function StepList({
  steps,
  running,
  agent,
}: {
  steps: StreamStep[];
  running: boolean;
  agent: string;
}) {
  const [showAll, setShowAll] = useState(false);
  const [expanded, setExpanded] = useState<Set<number>>(new Set());
  const visible = showAll ? steps : steps.slice(-VISIBLE_STEPS);
  const hidden = steps.length - visible.length;
  const toggle = (seq: number) =>
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(seq)) next.delete(seq);
      else next.add(seq);
      return next;
    });
  return (
    <div className={running ? "step-list" : "step-list step-list-done"}>
      {hidden > 0 && (
        <div className="step-hidden" role="button" onClick={() => setShowAll(true)}>
          …{hidden} earlier step{hidden === 1 ? "" : "s"}
        </div>
      )}
      {visible.map((s) => {
        const open = expanded.has(s.seq);
        return (
          <div
            key={s.seq}
            className={`step step-${s.kind}${open ? " step-open" : ""}`}
            role="button"
            title={open ? "Collapse" : "Expand"}
            onClick={() => {
              // Don't collapse a step while the user is selecting text in it.
              if (!window.getSelection()?.isCollapsed) return;
              toggle(s.seq);
            }}
          >
            <span className="step-icon">{STEP_ICONS[s.kind] ?? "·"}</span>
            <span className="step-label">{open ? fullText(s) : s.label}</span>
          </div>
        );
      })}
      {running && <div className="responding-shimmer">{agent} is responding…</div>}
    </div>
  );
}

/** Picks the model a conversation's next turns run on. Hidden when the
 * harness offers no choice. Null model: the harness's default. */
export function ModelPicker({
  harness,
  model,
  onChange,
  title = "Model for the next message",
}: {
  title?: string;
  harness: HarnessInfo | undefined;
  model: string | null;
  onChange: (model: string | null) => void;
}) {
  if (!harness || harness.models.length === 0) return null;
  const options: ModelOption[] = [...harness.models].sort(
    (a, b) => Number(b.id === harness.default_model) - Number(a.id === harness.default_model),
  );
  const unavailable = model && !options.some((o) => o.id === model);
  if (unavailable) options.push({ id: model, label: `${model} (unavailable)` });
  return (
    <select
      className="chat-model-picker"
      value={model ?? harness.default_model ?? ""}
      onChange={(e) => onChange(e.target.value === harness.default_model ? null : e.target.value)}
      title={title}
      aria-label="Model"
    >
      {options.map((o) => (
        <option key={o.id} value={o.id} disabled={Boolean(unavailable && o.id === model)}>
          {o.label}
        </option>
      ))}
    </select>
  );
}
