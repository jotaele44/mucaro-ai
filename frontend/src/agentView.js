// View model for the Mucarito Agent workspace. Pure functions over what the service returns (/agent/overview,
// /agent/approvals, /work-runs): how tasks are grouped, which controls a task offers, and how an approval's
// stage is named. Nothing here decides, starts or approves anything.

export const AGENT_TABS = [
  { id: "overview", label: "Overview" },
  { id: "tasks", label: "Tasks" },
  { id: "projects", label: "Projects" },
  { id: "automations", label: "Automations" },
  { id: "approvals", label: "Approvals" },
  { id: "activity", label: "Activity" },
];

// Every run state belongs to exactly one group, in the order the Tasks tab lists them.
export const TASK_GROUPS = [
  { id: "waiting", label: "Waiting on you", states: ["AWAITING_APPROVAL", "AWAITING_INPUT"] },
  { id: "active", label: "Active", states: ["RUNNING"] },
  { id: "paused", label: "Paused", states: ["PAUSED"] },
  { id: "queued", label: "Queued", states: ["QUEUED"] },
  { id: "failed", label: "Failed or stopped", states: ["FAILED", "INTERRUPTED"] },
  { id: "completed", label: "Completed", states: ["COMPLETED"] },
  { id: "cancelled", label: "Cancelled", states: ["CANCELLED"] },
];

export const OPEN_STATES = ["AWAITING_APPROVAL", "AWAITING_INPUT", "RUNNING", "PAUSED", "QUEUED"];
const RETRYABLE = new Set(["FAILED", "INTERRUPTED", "CANCELLED"]);
const PAUSABLE = new Set(["RUNNING", "AWAITING_APPROVAL", "AWAITING_INPUT"]);

/** Runs sorted into the task groups; empty groups are left out. */
export function groupRuns(runs) {
  const list = runs || [];
  return TASK_GROUPS.map((group) => ({ ...group, runs: list.filter((run) => group.states.includes(run.state)) })).filter((group) => group.runs.length);
}

/**
 * The controls one task offers, matching what the service accepts: a queued task can only be cancelled, a working
 * or waiting task can be paused or stopped, a paused one resumed or stopped, and a failed, stopped or cancelled
 * one sent again. A pause already asked for is shown as pending and can be withdrawn.
 */
export function runActions(run) {
  const state = run?.state;
  const actions = [];
  if (state === "PAUSED") actions.push({ id: "resume", label: "Resume" });
  else if (state === "RUNNING" && run.pause_requested) actions.push({ id: "resume", label: "Keep going" });
  else if (PAUSABLE.has(state)) actions.push({ id: "pause", label: "Pause" });
  if (state === "QUEUED") actions.push({ id: "stop", label: "Cancel" });
  else if (state === "PAUSED" || PAUSABLE.has(state)) actions.push({ id: "stop", label: "Stop" });
  if (RETRYABLE.has(state)) actions.push({ id: "retry", label: "Retry" });
  return actions;
}

/**
 * Progress as the records show it: how many proposed actions have finished, never an estimate. Null when the
 * task proposed no action (a plain answer has no countable steps).
 */
export function runProgress(run) {
  const summary = run?.tool_summary;
  const total = summary?.total || 0;
  if (!total) return null;
  const by = summary.by_status || {};
  const done = (by.EXECUTED || 0) + (by.FAILED || 0) + (by.DENIED || 0) + (by.CANCELLED || 0) + (by.INTERRUPTED || 0);
  return { done: Math.min(done, total), total, label: `${Math.min(done, total)} of ${total} action${total === 1 ? "" : "s"} finished` };
}

/** One line under a task: timing and counts taken from its records. */
export function runFacts(run) {
  const facts = [];
  if (run.state === "RUNNING" && run.pause_requested) facts.push("pausing after this step");
  if (run.state === "PAUSED" && run.paused_from && run.paused_from !== "RUNNING") {
    facts.push(run.paused_from === "AWAITING_APPROVAL" ? "was waiting for your approval" : "was waiting for your answer");
  }
  if (run.retry_of) facts.push("retry of an earlier task");
  const seconds = duration(run.started_at, run.finished_at);
  if (seconds != null) facts.push(`${seconds.toFixed(1)} s`);
  const by = run.tool_summary?.by_status || {};
  if (by.FAILED) facts.push(`${by.FAILED} failed`);
  if (by.DENIED) facts.push(`${by.DENIED} declined`);
  facts.push(`${run.event_count || 0} event${run.event_count === 1 ? "" : "s"}`);
  if (run.error?.category) facts.push(run.error.category);
  return facts;
}

export function duration(start, end) {
  if (!start || !end) return null;
  const ms = new Date(end) - new Date(start);
  return Number.isFinite(ms) && ms >= 0 ? ms / 1000 : null;
}

const AGENT_STATE_LABEL = { NEEDS_YOU: "Needs you", WORKING: "Working", PAUSED: "Paused", IDLE: "Idle" };
export const agentStateLabel = (state) => AGENT_STATE_LABEL[state] || "Idle";

/**
 * The count on the sidebar entry: things only the person can move forward (approvals, questions, plans waiting
 * for a go-ahead) plus recent failures and schedules in trouble. Zero hides the badge.
 */
export function agentBadge(overview) {
  const total = Number(overview?.attention_total) || 0;
  if (total <= 0) return null;
  return { count: total, label: total === 1 ? "1 item needs you" : `${total} items need you` };
}

/** What needs the person, as short lines for the Overview; empty when nothing does. */
export function attentionLines(overview) {
  const attention = overview?.attention || {};
  const line = (count, one, many) => (count ? [count === 1 ? one : many.replace("{n}", count)] : []);
  return [
    ...line(attention.approvals, "1 action waits for your approval", "{n} actions wait for your approval"),
    ...line(attention.questions, "1 question waits for your answer", "{n} questions wait for your answer"),
    ...line(attention.entries, "1 plan waits for your go-ahead", "{n} plans wait for your go-ahead"),
    ...line(attention.failed_recent, "1 recent task failed", "{n} recent tasks failed"),
    ...line(attention.schedule_trouble, "1 schedule could not start its last run", "{n} schedules could not start their last run"),
  ];
}

// Proposed -> authorized -> executed -> verified. "Verified" is shown only when the service confirmed the action
// in its hash-chained audit record; an executed action without that stays "Executed".
export const APPROVAL_STAGES = [
  { id: "proposed", label: "Proposed", hint: "Waiting for your decision. Nothing runs until you approve." },
  { id: "authorized", label: "Authorized", hint: "Approved by you; not finished yet." },
  { id: "executed", label: "Executed", hint: "Ran, but the audit record could not confirm it." },
  { id: "verified", label: "Verified", hint: "Ran, and the tamper-evident audit record confirms it." },
  { id: "closed", label: "Declined or not run", hint: "Declined, cancelled, failed or interrupted." },
];

export function approvalStage(call) {
  if (!call) return null;
  if (call.status === "PENDING_APPROVAL") return "proposed";
  if (call.status === "APPROVED" || call.status === "RUNNING") return "authorized";
  if (call.status === "EXECUTED") return call.verified ? "verified" : "executed";
  return "closed";
}

/** A short, plain description of what an action touches, from the service's own flags. */
export function actionReach(call) {
  const parts = [];
  if (call?.mutates_state === true) parts.push("changes data");
  else if (call?.mutates_state === false) parts.push("read-only");
  if (call?.network && call.network !== "none") parts.push(`network: ${call.network}`);
  return parts.join(" · ");
}

// The service returns a run's events one page at a time. A record shown as complete must be complete, so the
// pages are followed by sequence number until a short one comes back.
export const EVENT_PAGE = 500;

export async function readAllEvents(fetchPage, pageSize = EVENT_PAGE, maxPages = 40) {
  const events = [];
  let run = null;
  let after = 0;
  let complete = false;
  for (let page = 0; page < maxPages && !complete; page += 1) {
    const payload = await fetchPage(after, pageSize);
    const rows = payload?.events || [];
    run = payload?.run ?? run;
    events.push(...rows);
    complete = rows.length < pageSize;
    if (rows.length) after = rows[rows.length - 1].seq;
  }
  // `complete` is false only when the page cap stopped the read; the caller says so instead of implying the end.
  return { run, events, complete };
}

/**
 * Task pages from the newest down, until at least `atLeast` tasks are held or the history ends. A refresh passes
 * the number already on screen, so older pages the person loaded stay loaded.
 */
export async function readRuns(fetchPage, atLeast = 1) {
  const runs = [];
  let next = null;
  do {
    const page = await fetchPage(next);
    runs.push(...(page?.runs || []));
    next = page?.next_before_seq ?? null;
  } while (next && runs.length < atLeast);
  return { runs, next };
}

/** A short fingerprint of the agent's state: equal while nothing started, finished or began waiting. */
export function agentPulse(overview) {
  return overview ? JSON.stringify([overview.agent_state, overview.counts, overview.attention]) : "";
}
