import React, { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../../api.js";
import { groupRuns, readAllEvents, readRuns, runActions, runFacts, runProgress } from "../../agentView.js";
import { STATE_LABEL } from "../../feed.js";
import { when } from "./when.js";

const ACTION = { pause: api.pauseRun, resume: api.resumeRun, stop: api.stopRun, retry: api.retryRun };
const DONE = { pause: "Pause requested.", resume: "Task resumed.", stop: "Task stopped.", retry: "Task sent again. Its actions will ask for approval again." };

// The run's own event log: what it planned, proposed, ran and was told, in order. Pauses, resumes, approvals and
// results are all here, which makes this the task's checkpoint record and its receipts.
export function Transcript({ runId }) {
  const [events, setEvents] = useState(null);
  const [complete, setComplete] = useState(true);
  useEffect(() => {
    let live = true;
    readAllEvents((after, limit) => api.runEvents(runId, after, limit))
      .then((record) => {
        if (!live) return;
        setEvents(record.events);
        setComplete(record.complete);
      })
      .catch(() => live && setEvents([]));
    return () => {
      live = false;
    };
  }, [runId]);
  if (!events) return <p className="muted small">Loading record…</p>;
  if (!events.length) return <p className="muted small">No events recorded.</p>;
  return (
    <>
    <ol className="transcript" aria-label="Task record">
      {events.filter((event) => event.type !== "text_delta").map((event) => (
        <li key={event.seq}>
          <span className="mono small">#{event.seq}</span> <strong>{event.type}</strong>{" "}
          <span className="muted small">
            {event.type === "subagent" ? `subagent ${event.data.n}: ${String(event.data.status).toLowerCase()} · ` : ""}
            {event.data.subagent ? `subagent ${event.data.subagent} · ` : ""}
            {event.type === "subagent" ? "" : event.data.tool_name || event.data.status || event.data.outcome || event.data.reason || event.data.from || event.data.to || ""}
            {event.data.arguments_sha256 ? ` · sha256 ${String(event.data.arguments_sha256).slice(0, 12)}…` : ""}
          </span>
        </li>
      ))}
    </ol>
    {!complete && <p className="muted small">This record is longer than shown here; open the chat for the rest.</p>}
    </>
  );
}

export function TaskRow({ run, onChanged, onOpenConversation, announce }) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(null);
  const [error, setError] = useState(null);
  const progress = runProgress(run);
  const facts = runFacts(run);

  async function act(id) {
    if (busy) return;
    setBusy(id);
    setError(null);
    try {
      await ACTION[id](run.run_id);
      announce?.(DONE[id]);
    } catch (err) {
      setError(err);
    } finally {
      setBusy(null);
      onChanged?.();
    }
  }

  return (
    <li className="task-row" data-testid="agent-task" data-state={run.state}>
      <div className="task-head">
        <span className={`status-chip status-${run.state.toLowerCase()}`}>{STATE_LABEL[run.state] || run.state}</span>
        <span className="grow task-prompt">{run.prompt_preview || "(no text)"}</span>
      </div>
      <p className="muted small">
        {run.conversation_title ? `${run.conversation_title} · ` : ""}
        {when(run.finished_at || run.started_at || run.created_at)}
        {facts.length ? ` · ${facts.join(" · ")}` : ""}
      </p>
      {progress && (
        <div className="task-progress">
          <progress max={progress.total} value={progress.done} aria-label={progress.label} />
          <span className="muted small">{progress.label}</span>
        </div>
      )}
      {run.subagents?.length > 0 && (
        <ul className="task-subagents" aria-label="Subagents of this task">
          {run.subagents.map((child) => (
            <li key={child.n} className="muted small">
              Subagent {child.n}: {(child.status || "RUNNING").toLowerCase()} · {child.steps} step{child.steps === 1 ? "" : "s"} · {child.tool_calls} action{child.tool_calls === 1 ? "" : "s"}
            </li>
          ))}
        </ul>
      )}
      {error && <p className="error-text small" role="alert">{error.status}: {error.message}</p>}
      <div className="schedule-actions">
        {runActions(run).map((action) => (
          <button key={action.id} type="button" className={action.id === "stop" ? "ghost-button danger-text" : "ghost-button"} disabled={busy !== null} onClick={() => act(action.id)}>
            {action.label}
          </button>
        ))}
        {run.conversation_exists !== false && (
          <button type="button" className="ghost-button" onClick={() => onOpenConversation(run.conversation_id)}>Open chat</button>
        )}
        <button type="button" className="ghost-button" aria-expanded={open} onClick={() => setOpen((value) => !value)}>
          {open ? "Hide record" : "View record"}
        </button>
      </div>
      {open && <Transcript runId={run.run_id} />}
    </li>
  );
}

// Every task, grouped by where it stands. The list is the service's run history; nothing here is kept in the browser.
export function AgentTasks({ revision, onChanged, onOpenConversation, announce }) {
  const [runs, setRuns] = useState(null);
  const [next, setNext] = useState(null);
  const [error, setError] = useState(null);

  const held = useRef(0); // how many tasks are on screen, so a refresh re-reads that range and not just the first page

  // Reads from the newest task down to at least `atLeast` tasks. A refresh keeps every page the person loaded.
  const load = useCallback(async (atLeast) => {
    try {
      const result = await readRuns((before) => api.workRuns(before), atLeast);
      held.current = result.runs.length;
      setRuns(result.runs);
      setNext(result.next);
      setError(null);
    } catch (err) {
      setError(err);
    }
  }, []);

  useEffect(() => {
    load(Math.max(held.current, 1));
  }, [load, revision]);

  const groups = groupRuns(runs);
  return (
    <div className="agent-tasks">
      {error && <p className="error-text" role="alert">{error.status}: {error.message}</p>}
      {!runs && !error && <p className="muted">Loading…</p>}
      {runs && !runs.length && <p className="muted">No tasks yet. A message sent in a chat, or a schedule, becomes a task here.</p>}
      {groups.map((group) => (
        <section key={group.id} aria-labelledby={`agent-tasks-${group.id}`}>
          <h2 id={`agent-tasks-${group.id}`} className="section-title">{group.label} <span className="muted">({group.runs.length})</span></h2>
          <ul className="task-list">
            {group.runs.map((run) => <TaskRow key={run.run_id} run={run} onChanged={onChanged} onOpenConversation={onOpenConversation} announce={announce} />)}
          </ul>
        </section>
      ))}
      {next && <button type="button" className="secondary-button" onClick={() => load(held.current + 1)}>Load older tasks</button>}
    </div>
  );
}
