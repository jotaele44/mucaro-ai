import React, { useEffect, useState } from "react";
import { api } from "../../api.js";
import { readAllEvents } from "../../agentView.js";
import { STATE_LABEL } from "../../feed.js";
import { Transcript } from "./AgentTasks.jsx";
import { when } from "./when.js";

const RECENT_RUNS = 10;
const AUDIT_ROWS = 40;
const RECOVERY = { retry_requested: "an action was retried", resumed: "resumed after a pause", interrupted: "interrupted and kept for review" };

// What one run's record says about itself: the model that answered, the sources it cited, and anything that went wrong.
function digest(events) {
  const facts = { model: null, sources: [], errors: [], recoveries: [] };
  for (const event of events) {
    const data = event.data || {};
    if (event.type === "route" && data.selected_provider) facts.model = [data.selected_provider, data.selected_model].filter(Boolean).join(" · ");
    else if (event.type === "citation") facts.sources.push(data.title || data.source_name || data.source_id || data.chunk_id || "source");
    else if (event.type === "error") facts.errors.push(data.category || data.status || "error");
    else if (RECOVERY[event.type]) facts.recoveries.push(RECOVERY[event.type]);
  }
  facts.sources = [...new Set(facts.sources)];
  return facts;
}

// A chronological account, newest first: recent tasks with the model, sources and errors their records hold, then
// the tool audit log as written.
export function AgentActivity({ revision, onOpenConversation }) {
  const [rows, setRows] = useState(null);
  const [audit, setAudit] = useState(null);
  const [error, setError] = useState(null);
  const [open, setOpen] = useState(null);

  useEffect(() => {
    let live = true;
    (async () => {
      try {
        const [page, log] = await Promise.all([api.workRuns(null), api.toolAudit()]);
        const recent = page.runs.slice(0, RECENT_RUNS);
        const records = await Promise.all(recent.map((run) => readAllEvents((after, limit) => api.runEvents(run.run_id, after, limit)).then((record) => record.events).catch(() => [])));
        if (!live) return;
        setRows(recent.map((run, index) => ({ run, facts: digest(records[index]) })));
        setAudit([...(log.events || [])].reverse().slice(0, AUDIT_ROWS));
      } catch (err) {
        if (live) setError(err);
      }
    })();
    return () => {
      live = false;
    };
  }, [revision]);

  if (error) return <p className="error-card" role="alert">{error.status}: {error.message}</p>;
  if (!rows) return <p className="muted">Loading…</p>;
  return (
    <div className="agent-activity">
      <section aria-labelledby="agent-activity-runs">
        <h2 id="agent-activity-runs" className="section-title">Recent tasks</h2>
        {!rows.length && <p className="muted small">No activity yet.</p>}
        <ol className="task-list">
          {rows.map(({ run, facts }) => (
            <li key={run.run_id} className="task-row" data-testid="agent-activity-run">
              <div className="task-head">
                <span className="muted small">{when(run.finished_at || run.started_at || run.created_at)}</span>
                <span className={`status-chip status-${run.state.toLowerCase()}`}>{STATE_LABEL[run.state] || run.state}</span>
                <span className="grow task-prompt">{run.prompt_preview || "(no text)"}</span>
              </div>
              <dl className="facts">
                <dt>Model</dt>
                <dd>{facts.model || "not recorded"}</dd>
                <dt>Tools</dt>
                <dd>{run.tool_summary.total ? `${run.tool_summary.total} proposed · ${run.tool_summary.by_status.EXECUTED || 0} ran` : "none"}</dd>
                <dt>Sources cited</dt>
                <dd>{facts.sources.length ? facts.sources.join(", ") : "none"}</dd>
                {(facts.errors.length > 0 || run.error) && (
                  <>
                    <dt>Errors</dt>
                    <dd className="error-text">{[...new Set([...facts.errors, run.error?.category].filter(Boolean))].join(", ")}</dd>
                  </>
                )}
                {facts.recoveries.length > 0 && (
                  <>
                    <dt>Recovery</dt>
                    <dd>{[...new Set(facts.recoveries)].join(", ")}</dd>
                  </>
                )}
              </dl>
              <div className="schedule-actions">
                <button type="button" className="ghost-button" onClick={() => onOpenConversation(run.conversation_id)}>Open chat</button>
                <button type="button" className="ghost-button" aria-expanded={open === run.run_id} onClick={() => setOpen(open === run.run_id ? null : run.run_id)}>
                  {open === run.run_id ? "Hide record" : "View record"}
                </button>
              </div>
              {open === run.run_id && <Transcript runId={run.run_id} />}
            </li>
          ))}
        </ol>
      </section>
      <section aria-labelledby="agent-activity-audit">
        <h2 id="agent-activity-audit" className="section-title">Tool audit log</h2>
        {!audit.length && <p className="muted small">No tool has been proposed yet.</p>}
        <ol className="transcript" aria-label="Tool audit log, newest first">
          {audit.map((event) => (
            <li key={event.event_id}>
              <span className="muted small">{when(event.created_at)}</span> <strong>{event.event}</strong>{" "}
              <span className="mono small">{event.tool_name}</span>
              <span className="muted small">{event.actor ? ` · ${event.actor}` : ""}</span>
            </li>
          ))}
        </ol>
      </section>
    </div>
  );
}
