import React, { useCallback, useEffect, useState } from "react";
import { api } from "../../api.js";
import { APPROVAL_STAGES, actionReach } from "../../agentView.js";
import { when } from "./when.js";

// One proposed or past action. The arguments and their SHA-256 are shown as the service recorded them: an approval
// is sent with that digest, and the service refuses it if the arguments changed in the meantime.
function ActionRow({ call, stage, onDecide, busy, onOpenConversation }) {
  const reach = actionReach(call);
  return (
    <li className="task-row" data-testid="agent-approval" data-stage={stage}>
      <div className="task-head">
        <span className={`status-chip status-${String(call.status).toLowerCase()}`}>{APPROVAL_STAGES.find((item) => item.id === stage)?.label}</span>
        <strong className="grow mono">{call.tool_name}</strong>
      </div>
      <p className="muted small">
        {call.conversation_title ? `${call.conversation_title} · ` : ""}
        proposed by {call.requested_by || "unknown"} {when(call.created_at)}
        {reach ? ` · ${reach}` : ""}
        {call.executed_at ? ` · ran ${when(call.executed_at)}` : ""}
      </p>
      {call.reason && <p className="small">{call.reason}</p>}
      <details className="approval-details">
        <summary>Exact arguments</summary>
        <pre className="mono small">{JSON.stringify(call.arguments ?? {}, null, 2)}</pre>
        <p className="muted small mono">sha256 {call.arguments_sha256}</p>
      </details>
      <div className="schedule-actions">
        {stage === "proposed" && (
          <>
            <button type="button" className="primary-button" disabled={busy} onClick={() => onDecide(call, true)} aria-label={`Approve ${call.tool_name}`}>Approve</button>
            <button type="button" className="secondary-button" disabled={busy} onClick={() => onDecide(call, false)} aria-label={`Decline ${call.tool_name}`}>Decline</button>
          </>
        )}
        {call.conversation_id && call.conversation_exists && (
          <button type="button" className="ghost-button" onClick={() => onOpenConversation(call.conversation_id)}>Open chat</button>
        )}
      </div>
    </li>
  );
}

// Everything waiting for the person, and what became of earlier decisions. Approving here is the same request the
// chat sends; this page adds no way to approve and no standing permission.
export function AgentApprovals({ revision, onChanged, onOpenConversation, announce }) {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      setData(await api.agentApprovals());
    } catch (err) {
      setError(err);
    }
  }, []);

  useEffect(() => {
    load();
  }, [load, revision]);

  async function decide(call, approve) {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      await (approve ? api.approveTool : api.denyTool)(call.tool_call_id, call.arguments_sha256);
      announce?.(approve ? `Approved ${call.tool_name}.` : `Declined ${call.tool_name}.`);
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
      await load();
      onChanged?.();
    }
  }

  if (!data && !error) return <p className="muted">Loading…</p>;
  const chainOk = data?.audit_chain?.status === "TOOL_AUDIT_CHAIN_OK";
  const waiting = data ? data.proposed.length + data.questions.length + data.entries.length : 0;
  return (
    <div className="agent-approvals">
      {error && <p className="error-card" role="alert">{error.status}: {error.message}</p>}
      {data && (
        <>
          <p className={chainOk ? "muted small" : "error-text small"} data-testid="agent-audit-chain">
            {chainOk
              ? `Audit record intact (${data.audit_chain.chained_event_count} chained ${data.audit_chain.chained_event_count === 1 ? "entry" : "entries"}). “Verified” means an action's execution is confirmed in it.`
              : "The audit record did not pass its integrity check, so no action is shown as verified."}
          </p>
          {!waiting && <p className="muted">Nothing is waiting for your decision.</p>}
          {data.questions.length > 0 && (
            <section aria-labelledby="agent-questions">
              <h2 id="agent-questions" className="section-title">Questions for you ({data.questions.length})</h2>
              <ul className="task-list">
                {data.questions.map((row) => (
                  <li key={row.interaction_id} className="task-row">
                    <p>{row.question}</p>
                    <p className="muted small">{row.conversation_title} · asked {when(row.created_at)}</p>
                    <button type="button" className="ghost-button" onClick={() => onOpenConversation(row.conversation_id)}>Answer in chat</button>
                  </li>
                ))}
              </ul>
            </section>
          )}
          {data.entries.length > 0 && (
            <section aria-labelledby="agent-entries">
              <h2 id="agent-entries" className="section-title">Plans waiting for your go-ahead ({data.entries.length})</h2>
              <ul className="task-list">
                {data.entries.map((row) => (
                  <li key={row.artifact_id} className="task-row">
                    <p>{row.title || (row.mode === "PLAN" ? "Plan" : "Goal")}</p>
                    <p className="muted small">{row.conversation_title}</p>
                    <button type="button" className="ghost-button" onClick={() => onOpenConversation(row.conversation_id)}>Review in chat</button>
                  </li>
                ))}
              </ul>
            </section>
          )}
          {APPROVAL_STAGES.map((stage) => {
            const rows = data[stage.id] || [];
            if (!rows.length) return null;
            return (
              <section key={stage.id} aria-labelledby={`agent-stage-${stage.id}`}>
                <h2 id={`agent-stage-${stage.id}`} className="section-title">{stage.label} ({rows.length})</h2>
                <p className="muted small">{stage.hint}</p>
                <ul className="task-list">
                  {rows.map((call) => <ActionRow key={call.tool_call_id} call={call} stage={stage.id} onDecide={decide} busy={busy} onOpenConversation={onOpenConversation} />)}
                </ul>
              </section>
            );
          })}
        </>
      )}
    </div>
  );
}
