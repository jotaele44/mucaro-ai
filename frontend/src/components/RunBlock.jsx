import {ResponseIndicator} from "./ResponseIndicator.jsx";
import React, { useEffect, useState } from "react";
import { api, dataUrlOf } from "../api.js";
import { STATE_LABEL, TERMINAL_STATES, toolSummaryLabel } from "../feed.js";
import { answerRecords } from "../files.js";
import { EditableMessage } from "./MessageActions.jsx";
import { Sheet } from "./Sheet.jsx";
import { DiffView, Json, ToolResult } from "./results/ToolResult.jsx";

// Plain-language notices for the attachment flags an answer can carry.
const ATTACHMENT_NOTICES = {
  WARN_ATTACHMENTS_ONLY: "Based on the attached files, not on sources in your library, so this reply is not cited.",
  WARN_ATTACHMENT_IMAGE_NOT_SENT: "An attached image was not sent: this chat's model is not set up to read images. Turn that on under Model if it can.",
  WARN_ATTACHMENT_TRUNCATED: "An attached file was too long for this model, so only its first part was included.",
  WARN_ATTACHMENT_UNREADABLE: "No text could be read from an attached file, so it was not included.",
};

const OUTCOME_TEXT = {
  ACTIONS_COMPLETED: "Actions finished. Open the tool summary for each result.",
  PLAN_ONLY: "Plan only: nothing was executed.",
  STOPPED_BY_USER_CHOICE: "Stopped at your choice; nothing else ran.",
  QUESTION_DISMISSED: "The question was dismissed, so no further actions ran.",
  CANCELLED_BEFORE_START: "Cancelled before it started.",
};

function ApprovalCard({ request, onDecided, announce }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);

  async function decide(allow) {
    setBusy(true);
    setError(null);
    try {
      if (allow) await api.approveTool(request.tool_call_id, request.arguments_sha256);
      else await api.denyTool(request.tool_call_id, request.arguments_sha256);
      announce(`${allow ? "Allowed" : "Denied"} ${request.tool_name}.`);
      onDecided();
    } catch (err) {
      setError(`${err.status}: ${err.message}`);
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="card approval-card" aria-label={`Permission request for ${request.tool_name}`}>
      <p className="card-kicker">
        {request.subagent
          ? `Subagent ${request.subagent} wants to run an action`
          : request.requested_by === "model"
            ? "The model wants to run an action"
            : "Permission needed"}
      </p>
      <h3 className="card-title">{request.tool_name}</h3>
      <details open>
        <summary>Arguments</summary>
        <Arguments value={request.arguments} />
        <p className="muted small">Argument digest {request.arguments_sha256?.slice(0, 12)}… — your decision applies to exactly these arguments, once.</p>
      </details>
      {error && <p className="error-text" role="alert">{error}</p>}
      <div className="button-row">
        <button type="button" className="secondary-button" disabled={busy} onClick={() => decide(false)}>
          Deny
        </button>
        <button type="button" className="primary-button" disabled={busy} onClick={() => decide(true)}>
          Allow once
        </button>
      </div>
    </section>
  );
}

function QuestionCard({ question, onAnswered, announce }) {
  const [choice, setChoice] = useState(null);
  const [other, setOther] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const usingOther = choice === "__other__";
  const valid = choice && (!usingOther || other.trim());

  async function submit(event) {
    event.preventDefault();
    if (!valid || busy) return;
    setBusy(true);
    setError(null);
    try {
      const payload = usingOther
        ? { freeform_text: other.trim(), expected_version: question.version }
        : { option_id: choice, expected_version: question.version };
      await api.resolveInteraction(question.interaction_id, payload);
      announce("Answer submitted.");
      onAnswered();
    } catch (err) {
      setError(`${err.status}: ${err.message}`);
      setBusy(false);
    }
  }

  return (
    <form className="card question-card" onSubmit={submit} aria-label="Question from Mucaro">
      <fieldset disabled={busy}>
        <legend className="card-title">{question.question}</legend>
        {question.options.map((option) => (
          <label key={option.option_id} className={`option ${choice === option.option_id ? "selected" : ""}`}>
            <input type="radio" name={`q-${question.interaction_id}`} value={option.option_id} checked={choice === option.option_id} onChange={() => setChoice(option.option_id)} />
            <span>
              <strong>{option.label}</strong>
              {option.consequence && <span className="muted small block">{option.consequence}</span>}
            </span>
          </label>
        ))}
        {question.allow_freeform && (
          <label className={`option ${usingOther ? "selected" : ""}`}>
            <input type="radio" name={`q-${question.interaction_id}`} value="__other__" checked={usingOther} onChange={() => setChoice("__other__")} />
            <span className="grow">
              <strong>Other</strong>
              {usingOther && (
                <textarea className="other-input" aria-label="Your answer" value={other} onChange={(event) => setOther(event.target.value)} rows={2} />
              )}
            </span>
          </label>
        )}
      </fieldset>
      {error && <p className="error-text" role="alert">{error}</p>}
      <div className="button-row">
        <button type="submit" className="primary-button" disabled={!valid || busy}>
          {busy ? "Submitting…" : "Submit"}
        </button>
      </div>
    </form>
  );
}

/** Tool arguments, with a patch shown as a diff instead of an escaped string. */
function Arguments({ value }) {
  const { patch, ...rest } = value || {};
  if (typeof patch !== "string") return <Json value={value} />;
  return (
    <>
      <DiffView patch={patch} />
      {Object.keys(rest).length > 0 && <Json value={rest} />}
    </>
  );
}

/** A file a message carried: its picture for an image, otherwise its name. The file itself stays on the service. */
function SentAttachment({ conversationId, attachment }) {
  const [preview, setPreview] = useState(null);
  useEffect(() => {
    if (attachment.kind !== "image" || !conversationId) return undefined;
    let gone = false;
    api
      .attachmentImage(conversationId, attachment.attachment_id)
      .then(dataUrlOf)
      .then((url) => !gone && setPreview(url))
      .catch(() => {});
    return () => {
      gone = true;
    };
  }, [conversationId, attachment.attachment_id, attachment.kind]);
  return (
    <li className="attachment-chip">
      {preview ? <img src={preview} alt="" className="attachment-thumb" /> : <span className="attachment-kind" aria-hidden="true">{attachment.kind === "image" ? "img" : attachment.kind === "pdf" ? "pdf" : "doc"}</span>}
      <span className="attachment-name">{attachment.name}</span>
    </li>
  );
}

function ToolDrawer({ calls, onClose }) {
  return (
    <Sheet title="Tool activity" onClose={onClose}>
      <p className="muted small">States come from the tool call records, not from the assistant's text.</p>
      <ul className="tool-list">
        {[...calls.values()].map((call) => (
          <li key={call.tool_call_id} className="tool-row">
            <div className="tool-row-head">
              <span className={`status-chip status-${(call.status || "PENDING").toLowerCase()}`}>{call.status || "PENDING"}</span>
              <strong>{call.tool_name}</strong>
              {call.subagent && <span className="muted small">subagent {call.subagent}</span>}
              {call.retry_of && <span className="muted small">retry of {call.retry_of.slice(0, 16)}…</span>}
            </div>
            <details>
              <summary>Input</summary>
              <Arguments value={call.arguments} />
            </details>
            {call.error && (
              <p className="error-text">
                {call.error.category}: {call.error.status} {call.error.detail || ""}
              </p>
            )}
            {call.result && <ToolResult toolName={call.tool_name} result={call.result} status={call.result_status} />}
          </li>
        ))}
      </ul>
    </Sheet>
  );
}

const SUBAGENT_STATUS = { RUNNING: "Working", FINISHED: "Done", STOPPED: "Stopped", INTERRUPTED: "Stopped" };

/** Subagents the model started in this run: their task, their own actions and what they reported back. */
function Subagents({ subagents, calls }) {
  if (!subagents.size) return null;
  return (
    <ul className="subagent-list" aria-label="Subagents">
      {[...subagents.values()].map((child) => {
        const own = [...calls.values()].filter((call) => call.subagent === child.n);
        const status = child.status || "RUNNING";
        return (
          <li key={child.n} className="subagent">
            <details>
              <summary>
                <span className={`status-chip status-${status === "FINISHED" ? "completed" : status === "RUNNING" ? "running" : "interrupted"}`}>
                  {SUBAGENT_STATUS[status] || status}
                </span>
                <strong>Subagent {child.n}</strong>
                <span className="subagent-task">{child.task}</span>
              </summary>
              <p className="muted small">
                {plural(child.step || 0, "step", "steps")} · {plural(own.length, "action", "actions")}, each asked like any other
              </p>
              {own.length > 0 && (
                <ul className="subagent-calls">
                  {own.map((call) => (
                    <li key={call.tool_call_id}>
                      <span className={`status-chip status-${(call.status || "PENDING").toLowerCase()}`}>{call.status || "PENDING"}</span> {call.tool_name}
                    </li>
                  ))}
                </ul>
              )}
              {child.answer && (
                <div className="subagent-answer">
                  <p className="muted small">Reported back to the model (not yet checked against sources):</p>
                  <p>{child.answer}</p>
                </div>
              )}
            </details>
          </li>
        );
      })}
    </ul>
  );
}

function hostOf(url) {
  try {
    return new URL(url).hostname;
  } catch {
    return url;
  }
}

function plural(count, one, many) {
  return `${count} ${count === 1 ? one : many}`;
}

// What an answer used besides sources: saved memory, kept across chats, and this chat's own earlier messages,
// used only here. Counts only; the memories themselves are listed in the Memory workspace (INV-021).
function AnswerContext({ context, onOpenMemory }) {
  if (!context) return null;
  const memories = Number(context.memory_context_count || 0);
  const turns = Number(context.conversation_context_turn_count || 0);
  if (!memories && !turns) return null;
  return (
    <p className="muted small answer-context" data-testid="answer-context">
      Also used:{" "}
      {memories > 0 &&
        (onOpenMemory ? (
          <button type="button" className="link-button" onClick={onOpenMemory}>
            {plural(memories, "saved memory", "saved memories")}
          </button>
        ) : (
          plural(memories, "saved memory", "saved memories")
        ))}
      {memories > 0 && turns > 0 && " · "}
      {turns > 0 && `${plural(turns, "earlier message", "earlier messages")} from this chat`}
    </p>
  );
}

function Citations({ citations, onOpenCitation }) {
  if (!citations.length) return null;
  return (
    <div className="citations" aria-label="Citations">
      {citations.map((citation) => (
        <button
          key={`${citation.chunk_id}-${citation.citation_order}`}
          type="button"
          className="citation-chip"
          onClick={() => onOpenCitation(citation)}
        >
          {/* The name comes from this content so it starts with the visible text (WCAG 2.5.3, label in name);
              the full source is added for screen readers only. */}
          [{citation.citation_order}] {citation.source_url ? hostOf(citation.source_url) : citation.source_id.slice(0, 14)}
          <span className="sr-only">, open citation from {citation.source_url || citation.source_id}</span>
          {citation.trust === "UNTRUSTED_CONTENT" && <span className="sr-only"> (untrusted content)</span>}
        </button>
      ))}
    </div>
  );
}

export function RunBlock({ view, onChanged, onOpenCitation, onOpenMemory, onOpenAgent, announce, messageEdits = {}, onEditMessage }) {
  const [toolsOpen, setToolsOpen] = useState(false);
  const toolLabel = toolSummaryLabel(view.calls);
  const planSteps = view.plan?.steps || [];
  const userMessageKey = `run:${view.runId}:user`;
  const assistantMessageKey = `run:${view.runId}:assistant`;
  const userEdit = messageEdits[userMessageKey];
  const assistantEdit = messageEdits[assistantMessageKey];
  // Save and Share appear once the answer is complete, never on text that is still streaming.
  const answerFile =
    view.answer && TERMINAL_STATES.has(view.state)
      ? { title: String(userEdit?.content ?? view.vectorLabel ?? view.prompt ?? ""), citations: view.citations, records: answerRecords(view.artifacts) }
      : null;

  const userMessage = (
    <EditableMessage
      text={String(userEdit?.content ?? view.prompt ?? "")}
      revision={Number(userEdit?.revision || 0)}
      edited={Boolean(userEdit)}
      onSave={(content, revision) => onEditMessage(userMessageKey, content, revision)}
      announce={announce}
    >
      {view.mode !== "ask" && <span className="mode-tag">{view.mode}</span>}
    </EditableMessage>
  );

  return (
    <article className="run" aria-busy={view.state === "RUNNING"} data-state={view.state}>
      <div className="bubble user-bubble">
        {view.vectorLabel && !userEdit ? (
          <details className="vector-line">
            <summary>
              <span className="sr-only">Next vector: </span>{view.vectorLabel}
            </summary>
            {userMessage}
          </details>
        ) : userMessage}
        {view.attachments.length > 0 && (
          <ul className="attachment-list sent" aria-label="Files attached to this message">
            {view.attachments.map((row) => (
              <SentAttachment key={row.attachment_id} conversationId={view.conversationId} attachment={row} />
            ))}
          </ul>
        )}
      </div>

      <div className="assistant-block">
        <div className="run-status">
          <span className={`status-chip status-${view.state.toLowerCase()}`}>{STATE_LABEL[view.state] || view.state}</span>
          {view.agentStep && !view.final && (
            <span className="muted small">Step {view.agentStep.step} of {view.agentStep.max_steps}</span>
          )}
          {view.state === "PAUSED" && onOpenAgent && (
            <button type="button" className="ghost-button" onClick={onOpenAgent}>Resume in Mucarito Agent</button>
          )}
          {(planSteps.length > 0 || view.route) && (
            <details className="plan-details">
              <summary>Plan · {planSteps.length} step{planSteps.length === 1 ? "" : "s"}</summary>
              <ol>
                {planSteps.map((step, index) => (
                  <li key={index}>
                    {step.step}
                    {step.tool && step.requires_approval && <span className="muted small"> — needs approval</span>}
                  </li>
                ))}
              </ol>
              {view.route && (
                <p className="muted small">
                  Model: {view.route.selected_provider || "none"}
                  {view.route.selected_provider && view.route.selected_model ? ` · ${view.route.selected_model}` : ""} ({view.route.selection_reason || view.route.status})
                  {view.route.detail && <span className="block">{view.route.detail}</span>}
                </p>
              )}
            </details>
          )}
        </div>

        {toolLabel && (
          <button type="button" className="tool-summary" onClick={() => setToolsOpen(true)} aria-haspopup="dialog">
            {toolLabel}
          </button>
        )}

        <Subagents subagents={view.subagents} calls={view.calls} />

        {view.pendingApprovals.map((request) => (
          <ApprovalCard key={request.tool_call_id} request={request} onDecided={onChanged} announce={announce} />
        ))}

        {view.pendingQuestion && <QuestionCard question={view.pendingQuestion} onAnswered={onChanged} announce={announce} />}
        {view.question && view.questionResolution && (
          <p className="receipt">
            <span className="muted">{view.question.question}</span>
            <br />
            You chose:{" "}
            <strong>
              {view.questionResolution.freeform_text ||
                view.question.options.find((option) => option.option_id === view.questionResolution.option_id)?.label ||
                view.questionResolution.status}
            </strong>
          </p>
        )}

        {view.answer && (
          <div className="bubble assistant-bubble">
            <EditableMessage
              text={String(assistantEdit?.content ?? view.answer ?? "")}
              revision={Number(assistantEdit?.revision || 0)}
              edited={Boolean(assistantEdit)}
              onSave={(content, revision) => onEditMessage(assistantMessageKey, content, revision)}
              announce={announce}
              allowReadAloud
              file={answerFile}
            />
          </div>
        )}
        <ResponseIndicator view={view} />
        <Citations citations={view.citations} onOpenCitation={onOpenCitation} />
        {view.answer && <AnswerContext context={view.context} onOpenMemory={onOpenMemory} />}

        {view.warnings.map((warning, index) => (
          <p key={index} className="notice" role="note">
            {warning.category === "UNTRUSTED_CONTENT"
              ? "Some sources contain instruction-like text. It was treated as data only and nothing was executed."
              : warning.status === "NOTE_CHAT_BOUND_TO_CLONED_REPOSITORY"
                ? `This chat now works on the cloned repository at ${warning.detail}.`
                : ATTACHMENT_NOTICES[warning.status]
                ? ATTACHMENT_NOTICES[warning.status]
                : warning.status === "WARN_NO_SOURCES_USED"
                ? "No sources used: nothing in your local library matched this message, so this reply is the model's own and is not cited."
                : warning.status === "WARN_NARRATION_CONTRADICTS_RECORDS"
                ? `Check the actions above: this answer describes ${(warning.conflicts || []).map((item) => String(item.claim || "").toLowerCase().replace(/_/g, " ")).join(", ") || "actions"} that the records do not show as done. The action records are what happened.`
                : warning.status === "WARN_NEXT_VECTOR_NOT_OFFERED"
                ? `The next vector in this answer is not offered as a one-tap option (${warning.detail}). You can still read it above and choose another step.`
                : `${warning.status}${warning.detail ? `: ${warning.detail}` : ""}`}
          </p>
        ))}
        {view.error && (
          <p className="error-card" role="alert">
            <strong>{view.error.category}</strong> — {view.error.status}
            {view.error.detail && view.error.detail !== view.error.status ? `: ${view.error.detail}` : ""}
          </p>
        )}
        {view.interrupted && (
          <p className="notice">
            Stopped ({view.interrupted.reason}).
            {view.interrupted.in_flight_at_stop?.length > 0 && " An action was already running when you stopped; its result is recorded in Tool activity."}
          </p>
        )}
        {view.final && !view.answer && view.final.outcome !== "ANSWERED" && (
          <p className="outcome">{OUTCOME_TEXT[view.final.outcome] || `Outcome: ${view.final.outcome}`}</p>
        )}
      </div>
      {toolsOpen && <ToolDrawer calls={view.calls} onClose={() => setToolsOpen(false)} />}
    </article>
  );
}
