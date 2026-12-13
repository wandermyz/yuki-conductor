import type { AttachmentRef } from "../chat/api";
import type { TaskInput } from "./api";

/** A new task in progress survives Cancel, a dismissed dialog and a reload. */
export const DRAFT_KEY = "task-draft";

export interface Draft {
  input: TaskInput;
  uploads: AttachmentRef[];
}

export function loadDraft(): Draft | null {
  try {
    const raw = localStorage.getItem(DRAFT_KEY);
    return raw ? (JSON.parse(raw) as Draft) : null;
  } catch {
    return null;
  }
}

/** A comment being written on a task, kept per task so it survives
 *  switching tasks and a reload. */
export interface CommentDraft {
  text: string;
  quoteId: number | null;
  uploads: AttachmentRef[];
}

const commentKey = (taskId: number) => `task-comment-draft:${taskId}`;

export function loadCommentDraft(taskId: number): CommentDraft | null {
  try {
    const raw = localStorage.getItem(commentKey(taskId));
    return raw ? (JSON.parse(raw) as CommentDraft) : null;
  } catch {
    return null;
  }
}

/** Store the draft, or forget it once there's nothing left to send. */
export function saveCommentDraft(taskId: number, d: CommentDraft): void {
  try {
    if (d.text.trim() || d.uploads.length) localStorage.setItem(commentKey(taskId), JSON.stringify(d));
    else localStorage.removeItem(commentKey(taskId));
  } catch {
    // Storage full or unavailable: the draft just won't outlive this view.
  }
}
