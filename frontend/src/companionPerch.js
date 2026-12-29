// Where Mucarito perches. The slots are the reserved [data-companion-perch] boxes: "chat" beside the brand in the
// sidebar, "bar" beside the brand in the top bar, and "agent" in the Mucarito Agent header. Pure functions; the
// flight itself belongs to companion/controller.js.

/** The perches to try for a view, best first. Home has its own large owl, so it has none. */
export function perchOrder({ view, mobile, sidebarOpen }) {
  if (view === "home") return [];
  // On a phone the sidebar covers the whole page, so the owl stays with the page's own brand.
  const brand = sidebarOpen && !mobile ? ["chat", "bar"] : ["bar"];
  return view === "agent" ? ["agent", ...brand] : brand;
}

/** True while a slot is laid out and its middle is inside every box that clips it (a scrolled-away slot is not a perch). */
export function perchVisible(slot, clips) {
  if (!slot || !slot.width || !slot.height) return false;
  const x = slot.left + slot.width / 2;
  const y = slot.top + slot.height / 2;
  return clips.every((clip) => x >= clip.left && x <= clip.right && y >= clip.top && y <= clip.bottom);
}

/** The owl's mood away from a chat, from what the agent reports. */
export function agentMood(overview) {
  return { NEEDS_YOU: "notify", WORKING: "working" }[overview?.agent_state] || "idle";
}

/** The owl's mood on the Chat page. `working` is a confirmed server run (companion/response-work.mjs). */
export function chatMood({ error, working, runState, waiting, ended }) {
  if (error) return "failed";
  if (working) return "working";
  if (runState) return runState === "RUNNING" ? "waiting" : "notify";
  if (waiting) return "waiting";
  return ended || "idle";
}
