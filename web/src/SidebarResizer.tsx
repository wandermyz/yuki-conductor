/** A drag-to-resize sidebar, shared by every list + detail view (Chat, Tasks, Automations). */
import { clampWidth, MIN_WIDTH } from "./sidebarWidth";
import type { SidebarWidth } from "./sidebarWidth";
import "./SidebarResizer.css";

// Desktop-only drag handle, placed right after the sidebar — or right before
// it, for a pane on the right (`side="right"`), which grows dragging left. The
// width lives in a CSS variable, so the mobile layout's full-width sidebar
// simply ignores it.
export default function SidebarResizer({
  sidebar,
  side = "left",
}: {
  sidebar: SidebarWidth;
  side?: "left" | "right";
}) {
  const { width, defaultWidth, max, setWidth } = sidebar;
  const sign = side === "left" ? 1 : -1;
  const clamp = (w: number) => clampWidth(w, max);
  const onPointerDown = (e: React.PointerEvent<HTMLDivElement>) => {
    e.preventDefault();
    const handle = e.currentTarget;
    handle.setPointerCapture(e.pointerId);
    const startX = e.clientX;
    const startWidth = width;
    document.body.classList.add("sidebar-resizing");
    const move = (ev: PointerEvent) => setWidth(clamp(startWidth + sign * (ev.clientX - startX)));
    const up = () => {
      document.body.classList.remove("sidebar-resizing");
      handle.removeEventListener("pointermove", move);
      handle.removeEventListener("pointerup", up);
      handle.removeEventListener("pointercancel", up);
    };
    handle.addEventListener("pointermove", move);
    handle.addEventListener("pointerup", up);
    handle.addEventListener("pointercancel", up);
  };
  const onKeyDown = (e: React.KeyboardEvent) => {
    const step = e.shiftKey ? 40 : 10;
    if (e.key === "ArrowLeft") setWidth(clamp(width - sign * step));
    else if (e.key === "ArrowRight") setWidth(clamp(width + sign * step));
    else return;
    e.preventDefault();
  };
  return (
    <div
      className="sidebar-resizer"
      role="separator"
      aria-orientation="vertical"
      aria-label="Resize sidebar"
      aria-valuenow={width}
      aria-valuemin={MIN_WIDTH}
      aria-valuemax={max}
      tabIndex={0}
      title="Drag to resize, double-click to reset"
      onPointerDown={onPointerDown}
      onKeyDown={onKeyDown}
      onDoubleClick={() => setWidth(defaultWidth)}
    />
  );
}
