import test from "node:test";
import assert from "node:assert/strict";
import {
  AGENT_TABS, APPROVAL_STAGES, OPEN_STATES, TASK_GROUPS, actionReach, agentBadge, agentStateLabel, approvalStage,
  attentionLines, agentPulse, groupRuns, readAllEvents, readRuns, runActions, runFacts, runProgress,
} from "../src/agentView.js";
import { ACTIVE_STATES, STATE_LABEL, TERMINAL_STATES } from "../src/feed.js";

const run = (state, extra = {}) => ({ run_id: `r-${state}`, state, event_count: 3, tool_summary: { total: 0, by_status: {} }, ...extra });
const ids = (actions) => actions.map((action) => action.id);

test("the workspace has the six agent sections, in order", () => {
  assert.deepEqual(AGENT_TABS.map((tab) => tab.label), ["Overview", "Tasks", "Projects", "Automations", "Approvals", "Activity"]);
});

test("every run state the app knows belongs to exactly one task group", () => {
  const grouped = TASK_GROUPS.flatMap((group) => group.states);
  assert.equal(new Set(grouped).size, grouped.length, "a state is listed twice");
  assert.deepEqual([...grouped].sort(), [...ACTIVE_STATES, ...TERMINAL_STATES].sort());
  assert.deepEqual([...OPEN_STATES].sort(), [...ACTIVE_STATES].sort());
  for (const state of grouped) assert.ok(STATE_LABEL[state], `${state} has a label`);
});

test("runs are grouped, waiting first, and empty groups are omitted", () => {
  const groups = groupRuns([run("COMPLETED"), run("PAUSED"), run("AWAITING_APPROVAL"), run("FAILED"), run("INTERRUPTED")]);
  assert.deepEqual(groups.map((group) => [group.id, group.runs.length]), [["waiting", 1], ["paused", 1], ["failed", 2], ["completed", 1]]);
  assert.deepEqual(groupRuns([]), []);
  assert.deepEqual(groupRuns(null), []);
});

test("each state offers only the controls the service accepts", () => {
  assert.deepEqual(ids(runActions(run("RUNNING"))), ["pause", "stop"]);
  assert.deepEqual(ids(runActions(run("AWAITING_APPROVAL"))), ["pause", "stop"]);
  assert.deepEqual(ids(runActions(run("AWAITING_INPUT"))), ["pause", "stop"]);
  assert.deepEqual(ids(runActions(run("PAUSED"))), ["resume", "stop"]);
  assert.deepEqual(runActions(run("QUEUED")), [{ id: "stop", label: "Cancel" }]);
  for (const state of ["FAILED", "INTERRUPTED", "CANCELLED"]) assert.deepEqual(ids(runActions(run(state))), ["retry"]);
  assert.deepEqual(runActions(run("COMPLETED")), []);
  assert.deepEqual(runActions(null), []);
});

test("a pause that was asked for can be withdrawn while the step in flight finishes", () => {
  const pending = run("RUNNING", { pause_requested: true });
  assert.deepEqual(runActions(pending), [{ id: "resume", label: "Keep going" }, { id: "stop", label: "Stop" }]);
  assert.ok(runFacts(pending).includes("pausing after this step"));
});

test("progress counts finished actions and is never estimated", () => {
  assert.equal(runProgress(run("RUNNING")), null);
  const progress = runProgress(run("RUNNING", { tool_summary: { total: 3, by_status: { EXECUTED: 1, DENIED: 1, PENDING_APPROVAL: 1 } } }));
  assert.deepEqual(progress, { done: 2, total: 3, label: "2 of 3 actions finished" });
  assert.equal(runProgress(run("COMPLETED", { tool_summary: { total: 1, by_status: { EXECUTED: 1 } } })).label, "1 of 1 action finished");
});

test("task facts come from the run's records", () => {
  const facts = runFacts(run("PAUSED", { paused_from: "AWAITING_APPROVAL", retry_of: "r0" }));
  assert.deepEqual(facts, ["was waiting for your approval", "retry of an earlier task", "3 events"]);
  const failed = runFacts(run("FAILED", {
    started_at: "2026-12-01T10:00:00Z", finished_at: "2026-12-01T10:00:02.500Z", event_count: 1,
    tool_summary: { total: 2, by_status: { FAILED: 1, DENIED: 1 } }, error: { category: "TOOL_FAILED" },
  }));
  assert.deepEqual(failed, ["2.5 s", "1 failed", "1 declined", "1 event", "TOOL_FAILED"]);
});

test("the sidebar badge appears only when something needs the person", () => {
  assert.equal(agentBadge(null), null);
  assert.equal(agentBadge({ attention_total: 0 }), null);
  assert.deepEqual(agentBadge({ attention_total: 1 }), { count: 1, label: "1 item needs you" });
  assert.equal(agentBadge({ attention_total: 4 }).label, "4 items need you");
  assert.equal(agentStateLabel("NEEDS_YOU"), "Needs you");
  assert.equal(agentStateLabel(undefined), "Idle");
});

test("attention is itemised in plain words", () => {
  assert.deepEqual(attentionLines({ attention: {} }), []);
  assert.deepEqual(attentionLines({ attention: { approvals: 2, questions: 1, entries: 0, failed_recent: 1, schedule_trouble: 3 } }), [
    "2 actions wait for your approval",
    "1 question waits for your answer",
    "1 recent task failed",
    "3 schedules could not start their last run",
  ]);
});

test("an executed action is called verified only when the service confirmed it", () => {
  assert.deepEqual(APPROVAL_STAGES.map((stage) => stage.id), ["proposed", "authorized", "executed", "verified", "closed"]);
  assert.equal(approvalStage({ status: "PENDING_APPROVAL" }), "proposed");
  assert.equal(approvalStage({ status: "APPROVED" }), "authorized");
  assert.equal(approvalStage({ status: "RUNNING" }), "authorized");
  assert.equal(approvalStage({ status: "EXECUTED", verified: false }), "executed");
  assert.equal(approvalStage({ status: "EXECUTED" }), "executed");
  assert.equal(approvalStage({ status: "EXECUTED", verified: true }), "verified");
  // A flag alone proves nothing: only an executed action can be verified.
  assert.equal(approvalStage({ status: "PENDING_APPROVAL", verified: true }), "proposed");
  for (const status of ["DENIED", "CANCELLED", "FAILED", "INTERRUPTED"]) assert.equal(approvalStage({ status }), "closed");
});

test("an action's reach is described from the service's flags", () => {
  assert.equal(actionReach({ mutates_state: true, network: "none" }), "changes data");
  assert.equal(actionReach({ mutates_state: false, network: "public" }), "read-only · network: public");
  assert.equal(actionReach({ mutates_state: null }), "");
});

test("a task record is read to its end, page by page", async () => {
  const all = Array.from({ length: 7 }, (_, index) => ({ seq: index + 1, type: index === 6 ? "final" : "text_delta" }));
  const asked = [];
  const fetchPage = async (after, limit) => {
    asked.push(after);
    return { run: { run_id: "r1" }, events: all.filter((event) => event.seq > after).slice(0, limit) };
  };
  const record = await readAllEvents(fetchPage, 3);
  assert.deepEqual(asked, [0, 3, 6]);
  assert.deepEqual(record.events.map((event) => event.seq), [1, 2, 3, 4, 5, 6, 7]);
  assert.equal(record.events.at(-1).type, "final");
  assert.equal(record.complete, true);
  assert.equal(record.run.run_id, "r1");
  // An exact multiple of the page size needs one more, empty, page to know it ended.
  const even = await readAllEvents(async (after, limit) => ({ events: all.slice(0, 6).filter((event) => event.seq > after).slice(0, limit) }), 3);
  assert.equal(even.events.length, 6);
  assert.equal(even.complete, true);
  // The page cap is reported, never passed off as the end of the record.
  const capped = await readAllEvents(fetchPage, 3, 2);
  assert.deepEqual([capped.events.length, capped.complete], [6, false]);
  assert.deepEqual(await readAllEvents(async () => ({ events: [] })), { run: null, events: [], complete: true });
});

test("a refresh re-reads every task page already loaded", async () => {
  const pages = { start: { runs: ["a", "b"], next_before_seq: 20 }, 20: { runs: ["c", "d"], next_before_seq: 10 }, 10: { runs: ["e"], next_before_seq: null } };
  const fetchPage = async (before) => pages[before ?? "start"];
  assert.deepEqual(await readRuns(fetchPage, 1), { runs: ["a", "b"], next: 20 });
  assert.deepEqual(await readRuns(fetchPage, 3), { runs: ["a", "b", "c", "d"], next: 10 }); // "load older": one more than held
  assert.deepEqual(await readRuns(fetchPage, 4), { runs: ["a", "b", "c", "d"], next: 10 }); // a refresh of four held tasks
  assert.deepEqual(await readRuns(fetchPage, 99), { runs: ["a", "b", "c", "d", "e"], next: null });
});

test("the agent's pulse moves when work starts or finishes, even if it reads idle both times", () => {
  const idle = { agent_state: "IDLE", counts: { COMPLETED: 1 }, attention: { approvals: 0 } };
  assert.equal(agentPulse(null), "");
  assert.equal(agentPulse(idle), agentPulse({ ...idle, active: ["ignored"] }));
  assert.notEqual(agentPulse(idle), agentPulse({ ...idle, counts: { COMPLETED: 2 } }));
  assert.notEqual(agentPulse(idle), agentPulse({ ...idle, attention: { approvals: 1 } }));
});
