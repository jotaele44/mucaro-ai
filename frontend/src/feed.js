// Derive a renderable view of one work run from its ordered event log.
// Tool state always comes from tool_call / tool_result events (records), never from answer prose.

export const STATE_LABEL = {
  QUEUED: "Queued",
  RUNNING: "Working",
  AWAITING_APPROVAL: "Waiting for your approval",
  AWAITING_INPUT: "Waiting for your answer",
  PAUSED: "Paused",
  COMPLETED: "Done",
  FAILED: "Failed",
  CANCELLED: "Cancelled",
  INTERRUPTED: "Stopped",
};

export const ACTIVE_STATES = new Set(["QUEUED", "RUNNING", "AWAITING_APPROVAL", "AWAITING_INPUT", "PAUSED"]);
export const TERMINAL_STATES = new Set(["COMPLETED", "FAILED", "CANCELLED", "INTERRUPTED"]);

export function deriveRun(run, events) {
  const view = {
    runId: run.run_id,
    conversationId: run.conversation_id,
    prompt: run.prompt,
    attachments: run.attachments || [],
    mode: run.mode,
    state: run.state,
    version: run.version,
    createdAt: run.created_at,
    plan: null,
    route: null,
    agentStep: null,
    calls: new Map(),
    // Subagents the model started inside this run, by number; their actions are in `calls` with `subagent` set.
    subagents: new Map(),
    approvals: [],
    question: null,
    questionResolution: null,
    answer: "",
    citations: [],
    context: null,
    artifacts: [],
    warnings: [],
    error: null,
    final: null,
    // The vector the model proposed at the end of its answer (a record, not an instruction); see nextVectorOptions.js.
    nextVector: null,
    interrupted: null,
    notes: [],
    lastSeq: 0,
  };
  const seen = new Set();
  for (const event of [...events].sort((a,b)=>a.seq-b.seq)) {
    if (Number.isInteger(event.seq)) { if (seen.has(event.seq)) continue; seen.add(event.seq); }
    view.lastSeq = Math.max(view.lastSeq, event.seq);
    const data = event.data || {};
    view.lastActivity = event.type;
    switch (event.type) {
      case "plan":
        view.plan = data;
        break;
      case "route":
        view.route = data;
        break;
      case "agent_step":
        view.agentStep = data;
        break;
      case "subagent": {
        const previous = view.subagents.get(data.n) || { n: data.n, toolCallIds: [] };
        view.subagents.set(data.n, {
          ...previous,
          childId: data.child_id,
          status: data.status === "STARTED" || data.status === "STEP" ? "RUNNING" : data.status,
          task: data.task_preview ?? previous.task,
          step: data.step ?? data.steps ?? previous.step ?? 0,
          maxSteps: data.max_steps ?? previous.maxSteps,
          toolCallIds: [...new Set([...previous.toolCallIds, ...(data.tool_call_ids || [])])],
          answer: data.answer_preview ?? previous.answer,
        });
        break;
      }
      case "tool_call":
      case "retry_requested":
        view.calls.set(data.tool_call_id, { ...view.calls.get(data.tool_call_id), ...data });
        break;
      case "approval_request":
        view.approvals.push(data);
        view.calls.set(data.tool_call_id, { ...view.calls.get(data.tool_call_id), ...data });
        break;
      case "tool_started":
        view.calls.set(data.tool_call_id, { ...view.calls.get(data.tool_call_id), ...data, status: "RUNNING" });
        break;
      case "tool_result":
        view.calls.set(data.tool_call_id, { ...view.calls.get(data.tool_call_id), ...data });
        break;
      case "question":
        view.question = data;
        view.questionResolution = null;
        break;
      case "question_resolved":
        view.questionResolution = data;
        break;
      case "user_note":
        view.notes.push(data.text);
        break;
      case "text_delta":
        view.answer += data.text || "";
        break;
      case "citation":
        view.citations.push(data);
        break;
      case "artifact":
        view.artifacts.push(data);
        break;
      case "warning":
        view.warnings.push(data);
        break;
      case "error":
        view.error = data;
        break;
      case "cancelled":
        view.cancelled = true;
        break;
      case "interrupted":
        view.interrupted = data;
        break;
      case "next_vector":
        view.nextVector = data;
        break;
      case "final":
        view.final = data;
        break;
      case "context":
        view.context = data;
        break;
      default:
        break;
    }
  }
  const decided = new Set(
    [...view.calls.values()].filter((call) => call.status && call.status !== "PENDING_APPROVAL").map((call) => call.tool_call_id),
  );
  view.pendingApprovals = view.state === "AWAITING_APPROVAL" ? view.approvals.filter((row) => !decided.has(row.tool_call_id)) : [];
  view.pendingQuestion = view.state === "AWAITING_INPUT" && view.question && !view.questionResolution ? view.question : null;
  return view;
}

/** The provider that actually answered, from the finished run's own record; null while it runs or when not recorded. */
export function answeringProvider(view) {
  return view?.final?.context_usage?.model?.provider || null;
}

/** A label for an answer no language model wrote (the built-in "mock" answerer), or null when a model may have. */
export function sourceOnlyLabel(view) {
  if (!view?.answer || answeringProvider(view) !== "mock") return null;
  return view.citations?.length > 0
    ? "Not a model reply. No language model answered; this is text quoted from your sources."
    : "Not a model reply. No language model answered; this is a built-in message.";
}

/** What "no sources used" means for this answer. Only an answer known to come from a model is called the model's own. */
export function noSourcesMessage(view) {
  const base = "No sources used: nothing in your local library matched this message";
  const provider = answeringProvider(view);
  if (provider === "mock") return `${base}.`;
  if (!provider) return `${base}, so this reply is not cited.`;
  return `${base}, so this reply is the model's own and is not cited.`;
}

export function toolCounts(calls) {
  const counts = { total: 0, executed: 0, failed: 0, denied: 0, cancelled: 0, running: 0, pending: 0 };
  for (const call of calls.values()) {
    counts.total += 1;
    const status = call.status;
    if (status === "EXECUTED") counts.executed += 1;
    else if (status === "FAILED" || status === "INTERRUPTED") counts.failed += 1;
    else if (status === "DENIED") counts.denied += 1;
    else if (status === "CANCELLED") counts.cancelled += 1;
    else if (status === "RUNNING") counts.running += 1;
    else counts.pending += 1;
  }
  return counts;
}

export function toolSummaryLabel(calls) {
  const c = toolCounts(calls);
  if (!c.total) return "";
  const extras = [
    c.failed && `${c.failed} failed`,
    c.denied && `${c.denied} denied`,
    c.cancelled && `${c.cancelled} cancelled`,
    c.running && `${c.running} running`,
    c.pending && `${c.pending} waiting`,
  ].filter(Boolean);
  const noun = c.total === 1 ? "tool" : "tools";
  return `Used ${c.total} ${noun}${extras.length ? ` (${extras.join(", ")})` : ""}`;
}

export function transcriptText(turns) {
  return turns.map((turn) => `${turn.role === "user" ? "You" : "Mucaro"}: ${turn.content}`).join("\n\n");
}

// A chat's next queued message is started by the service a moment after the run before it ends. A page that
// reads the run list inside that moment sees a queue and nothing running, and no stream would tell it otherwise.
// These two say when that is the case and how long to wait before reading again.
export function queueAwaitingStart(runs) {
  const rows = runs || [];
  return rows.some((run) => run.state === "QUEUED") && !rows.some((run) => run.state !== "QUEUED" && ACTIVE_STATES.has(run.state));
}

/** Milliseconds before re-read number `attempt` (from 0), or null once the page should stop asking (about 30 s). */
export function queueRecheckDelay(attempt) {
  return attempt >= 0 && attempt < 12 ? Math.min(4000, 250 * 2 ** attempt) : null;
}
