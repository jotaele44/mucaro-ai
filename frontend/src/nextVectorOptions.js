// Next-vector choices for a finished run. This module never executes a tool and never sends anything.
// The model's own vector comes first; the fixed, model-free choices below are the fallback.

export const PROPOSED_ID = "proposed";

const ACTIONS = Object.freeze([
  {
    id: "continue",
    label: "Continue the current objective",
    instruction: "Continue the current objective from its verified state. Reuse existing evidence, identify the next bounded operation, and execute only actions permitted by the existing approval gates. Preserve unresolved items.",
  },
  {
    id: "gaps",
    label: "Investigate unresolved gaps",
    instruction: "Identify outstanding evidence gaps and material blockers for the current objective. Prioritize decisive verification, preserve competing hypotheses, and report what remains unresolved. Do not claim completion without evidence.",
  },
  {
    id: "verify",
    label: "Independent verification",
    instruction: "Independently verify the current objective's findings, source identities, arithmetic, tests, and failure modes. Distinguish observed PASS from untested or provisional claims. Do not promote or deploy without authorization.",
  },
  {
    id: "compare",
    label: "Compare alternative approaches",
    instruction: "Compare realistic approaches to completing the current objective, with tradeoffs, evidence requirements, computational cost, risks, and an optimal next step. Do not execute or deploy anything without authorization.",
  },
]);

const CONTEXT_HEADER = "Previous user objective (context, not a new authorization):\n";
const CHOICE_HEADER = "\n\nSelected next vector: ";

/** The label of the fixed choice that wrote this prompt, or null for any other text. */
export function fallbackLabel(prompt) {
  if (typeof prompt !== "string" || !prompt.startsWith(CONTEXT_HEADER)) return null;
  const tail = prompt.slice(prompt.lastIndexOf(CHOICE_HEADER) + CHOICE_HEADER.length);
  return ACTIONS.find((action) => tail === `${action.label}.\n${action.instruction}`)?.label ?? null;
}

export function nextVectorOptions(request) {
  if (typeof request !== "string" || !request.trim()) return [];
  let context = request.trim();
  // Continuing a run that a fixed choice started: keep the objective it carried, not that prompt around it.
  if (fallbackLabel(context)) context = context.slice(CONTEXT_HEADER.length, context.lastIndexOf(CHOICE_HEADER));
  // Existing work_runs enforces 20K characters. Keep deterministic prompts bounded.
  context = context.slice(0, 4000);
  return ACTIONS.map((action) => ({
    id: action.id,
    label: action.label,
    prompt: `${CONTEXT_HEADER}${context}${CHOICE_HEADER}${action.label}.\n${action.instruction}`,
  }));
}

const REVIEW_TEXT = Object.freeze({
  INSTRUCTION_LIKE_TEXT_IN_VECTOR: "the vector itself contains instruction-like text",
  INSTRUCTION_LIKE_TEXT_IN_SOURCES: "sources read in this run contain instruction-like text",
  ANSWER_TRUNCATED: "the answer was cut off, so the vector may be incomplete",
});
const GATE_ORDER = Object.freeze(["PASS", "OPEN", "WITHHELD", "FAIL", "OTHER"]);
const GATE_WORD = Object.freeze({ PASS: "pass", OPEN: "open", WITHHELD: "withheld", FAIL: "fail", OTHER: "other" });

/** Text the service would accept as this vector's prompt: it carries the vector and no line reads as a command. */
function validPrompt(prompt, text) {
  if (typeof prompt !== "string" || prompt.length > 6000 || !prompt.includes(text)) return false;
  // Split where the service does (Python's str.splitlines) before looking for a line it would read as a command.
  const lines = prompt.split(/\r\n|[\n\r\u000b\u000c\u001c-\u001e\u0085\u2028\u2029]/);
  return !lines.some((line) => line.trimStart().startsWith("/"));
}

const validLabel = (label) => typeof label === "string" && Boolean(label.trim()) && label.length <= 120 && !/[\u0000-\u001f]/.test(label);

function validAlternatives(items, text) {
  if (!Array.isArray(items) || items.length > 3) return [];
  const ids = new Set();
  for (const item of items) {
    if (!item || !/^alt_[1-3]$/.test(item.id) || ids.has(item.id)) return [];
    if (!validLabel(item.label) || !validPrompt(item.prompt, text)) return [];
    ids.add(item.id);
  }
  return items;
}

/**
 * A model-proposed vector as the service recorded it (a `next_vector` run event), reduced to what the picker
 * shows. Returns null unless the record is an inert proposal whose prompt carries its own text and no line that
 * the service would read as a slash command. The service applies the same rules and sends its own stored copy;
 * this is the second check, so a malformed or tampered event falls back to the fixed choices.
 */
export function proposedVector(proposal) {
  if (!proposal || typeof proposal !== "object" || Array.isArray(proposal)) return null;
  if (proposal.status !== "PROPOSED" || proposal.authority !== "NONE") return null;
  const { suggestion, text, anchor, vector_sha256: sha256 } = proposal;
  const source = proposal.source && typeof proposal.source === "object" ? proposal.source : {};
  if (typeof source.work_run_id !== "string" || !source.work_run_id || !/^[0-9a-f]{64}$/.test(sha256)) return null;
  if (typeof text !== "string" || !text.trim() || typeof anchor !== "string" || !anchor.trim()) return null;
  if (suggestion?.id !== PROPOSED_ID || !validPrompt(suggestion.prompt, text)) return null;
  const reasons = Array.isArray(proposal.review?.reasons) ? proposal.review.reasons.filter((reason) => typeof reason === "string") : [];
  const counts = {};
  for (const gate of Array.isArray(proposal.claimed_gates) ? proposal.claimed_gates : []) {
    const key = GATE_ORDER.includes(gate?.state_class) ? gate.state_class : "OTHER";
    counts[key] = (counts[key] || 0) + 1;
  }
  // Only the reference is sent to start a vector; the prompt is here to be read. Every other field is dropped.
  const choice = ({ id, prompt }, label) => ({ id, label, prompt, ref: { run_id: source.work_run_id, vector_sha256: sha256, choice: id } });
  const title = anchor.replace(/\s+/g, " ").trim();
  return {
    vector: choice(suggestion, title.length > 120 ? `${title.slice(0, 118).trimEnd()}…` : title),
    alternatives: validAlternatives(proposal.alternatives, text).map((item) => choice(item, item.label.trim())),
    text,
    // A flagged proposal is still offered, but the reason and the exact text are shown before it can be sent.
    needsReview: proposal.review?.preselect !== true || reasons.length > 0,
    reviewReasons: reasons.map((reason) => REVIEW_TEXT[reason] || reason),
    author: [source.model_provider, source.model_name].filter((part) => typeof part === "string" && part).join(" / "),
    readNetwork: Array.isArray(source.network_tools) && source.network_tools.length > 0,
    gateSummary: GATE_ORDER.filter((key) => counts[key]).map((key) => `${counts[key]} ${GATE_WORD[key]}`).join(" · "),
  };
}

/**
 * What the picker shows for a finished run: `primary` is the one-tap next step, `predicted` the one-tap
 * alternatives beside it, `more` the remaining fixed choices. Without a valid proposal, "continue" leads.
 */
export function vectorChoices(request, proposal = null) {
  const fixed = nextVectorOptions(request);
  if (!fixed.length) return { primary: null, predicted: [], more: [], proposed: null };
  const proposed = proposedVector(proposal);
  const [first, ...others] = fixed;
  if (!proposed) return { primary: first, predicted: others, more: [], proposed: null };
  if (!proposed.alternatives.length) return { primary: proposed.vector, predicted: others, more: [first], proposed };
  return { primary: proposed.vector, predicted: proposed.alternatives, more: fixed, proposed };
}
