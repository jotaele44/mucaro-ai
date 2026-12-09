// In-tab notifications (Phase 4a): when a chat finishes or starts waiting on the person while this tab is in the
// background, the browser shows a notification. Pure functions decide what to announce from two readings of the
// thread activity; the browser API is touched only by the small helpers at the end. Nothing here sends a message,
// approves anything or leaves this computer.

const WAITING_TEXT = { AWAITING_APPROVAL: "needs your approval", AWAITING_INPUT: "has a question for you" };
const FINISHED_TEXT = { COMPLETED: "finished", FAILED: "failed", INTERRUPTED: "stopped" };
export const NOTIFY_KEY = "mucaro.notifications";
// While nothing is busy, activity is still read this often so a scheduled run is noticed when it starts.
export const IDLE_ACTIVITY_POLL_MS = 30000;

/**
 * What changed between the rows the page already shows and a fresh activity map, as notifications.
 * A chat that starts waiting on the person, or whose newest finished run changed, gets one; nothing else does.
 * `titles` names chats the rows do not list yet (a chat a schedule just started).
 */
export function notificationsFor(rows, activity, titles = {}) {
  const byId = new Map((rows || []).map((row) => [row.conversation_id, row]));
  const notes = [];
  for (const [id, fresh] of Object.entries(activity && typeof activity === "object" ? activity : {})) {
    if (!fresh || typeof fresh !== "object") continue;
    const row = byId.get(id);
    const before = row?.activity || {};
    const title = row?.title || titles?.[id] || "A chat";
    if (WAITING_TEXT[fresh.state] && before.state !== fresh.state) {
      notes.push({ conversationId: id, tag: `${id}:${fresh.state}`, title, body: `${title} ${WAITING_TEXT[fresh.state]}.` });
      continue;
    }
    const finished = fresh.last_finished_run_id;
    if (finished && finished !== before.last_finished_run_id && FINISHED_TEXT[fresh.last_finished_state]) {
      notes.push({ conversationId: id, tag: `${id}:${finished}`, title, body: `${title} ${FINISHED_TEXT[fresh.last_finished_state]}.` });
    }
  }
  return notes;
}

/** "unsupported", "insecure", "denied", "off" or "on". */
export function notificationState() {
  if (typeof window === "undefined" || typeof window.Notification === "undefined") return "unsupported";
  if (!window.isSecureContext) return "insecure";
  if (window.Notification.permission === "denied") return "denied";
  let wanted = false;
  try {
    wanted = window.localStorage.getItem(NOTIFY_KEY) === "on";
  } catch {
    wanted = false;
  }
  return wanted && window.Notification.permission === "granted" ? "on" : "off";
}

export async function enableNotifications() {
  if (notificationState() === "unsupported" || notificationState() === "insecure") return notificationState();
  const permission = window.Notification.permission === "granted" ? "granted" : await window.Notification.requestPermission();
  try {
    if (permission === "granted") window.localStorage.setItem(NOTIFY_KEY, "on");
  } catch {
    /* the browser keeps no setting; notifications stay off after a reload */
  }
  return notificationState();
}

export function disableNotifications() {
  try {
    window.localStorage.setItem(NOTIFY_KEY, "off");
  } catch {
    /* nothing stored, nothing to turn off */
  }
  return notificationState();
}

/** Show the notes as browser notifications; a click brings this tab forward and opens the chat. */
export function showNotifications(notes, onOpen) {
  if (notificationState() !== "on") return 0;
  let shown = 0;
  for (const note of notes) {
    try {
      const notice = new window.Notification("Mucaro", { body: note.body, tag: note.tag });
      notice.onclick = () => {
        window.focus();
        onOpen(note.conversationId);
        notice.close();
      };
      shown += 1;
    } catch {
      /* some browsers allow notifications only from a service worker; nothing more to do in a tab */
    }
  }
  return shown;
}
