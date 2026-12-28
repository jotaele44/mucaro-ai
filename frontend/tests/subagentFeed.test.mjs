import test from "node:test";
import assert from "node:assert/strict";
import { deriveRun } from "../src/feed.js";

const run = { run_id: "r1", conversation_id: "c1", prompt: "count sources", mode: "ask", state: "AWAITING_APPROVAL", version: 3 };
let seq = 0;
const event = (type, data) => ({ seq: ++seq, type, data });

test("subagent events build one entry per subagent, and its actions keep their subagent label", () => {
  const view = deriveRun(run, [
    event("tool_call", { tool_call_id: "t1", tool_name: "agent.delegate", status: "EXECUTED", requested_by: "model" }),
    event("subagent", { child_id: "s1", n: 1, status: "STARTED", task_preview: "Count the sources." }),
    event("tool_call", { tool_call_id: "t2", tool_name: "source_library.status", status: "PENDING_APPROVAL", requested_by: "model", subagent: 1 }),
    event("subagent", { child_id: "s1", n: 1, status: "STEP", step: 1, max_steps: 6, tool_call_ids: ["t2"] }),
    event("approval_request", { tool_call_id: "t2", tool_name: "source_library.status", status: "PENDING_APPROVAL", subagent: 1 }),
  ]);
  const child = view.subagents.get(1);
  assert.equal(child.status, "RUNNING");
  assert.equal(child.task, "Count the sources.");
  assert.equal(child.step, 1);
  assert.deepEqual(child.toolCallIds, ["t2"]);
  assert.equal(view.pendingApprovals[0].subagent, 1);
  assert.equal(view.calls.get("t2").subagent, 1);
});

test("a finished subagent keeps its task and shows what it reported back", () => {
  const view = deriveRun({ ...run, state: "COMPLETED" }, [
    event("subagent", { child_id: "s1", n: 1, status: "STARTED", task_preview: "Read the note." }),
    event("subagent", { child_id: "s1", n: 1, status: "FINISHED", steps: 2, tool_call_ids: ["t2"], answer_preview: "One source." }),
    event("subagent", { child_id: "s2", n: 2, status: "STARTED", task_preview: "Second task." }),
    event("subagent", { child_id: "s2", n: 2, status: "INTERRUPTED", steps: 0, tool_call_ids: [] }),
  ]);
  assert.deepEqual([...view.subagents.keys()], [1, 2]);
  assert.equal(view.subagents.get(1).status, "FINISHED");
  assert.equal(view.subagents.get(1).task, "Read the note.");
  assert.equal(view.subagents.get(1).answer, "One source.");
  assert.equal(view.subagents.get(1).step, 2);
  assert.equal(view.subagents.get(2).status, "INTERRUPTED");
});
