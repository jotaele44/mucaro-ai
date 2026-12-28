import React, { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../../api.js";
import { AGENT_TABS, agentPulse, agentStateLabel, attentionLines } from "../../agentView.js";
import { ScheduledTasks } from "../ScheduledTasks.jsx";
import { AgentActivity } from "./AgentActivity.jsx";
import { AgentApprovals } from "./AgentApprovals.jsx";
import { AgentProjects } from "./AgentProjects.jsx";
import { AgentTasks, TaskRow } from "./AgentTasks.jsx";
import { when } from "./when.js";

const REFRESH_MS = 4000;

// Mucarito Agent: the place for work that outlives one reply. It shows what the service's own records say about
// runs, schedules, projects and approvals. It shares the chat's model, memory, tools and permission rules, and
// it runs nothing by itself: every action that changes something still waits for the person's approval.
export function AgentWorkspace({ options, announce, reconnect = 0, appPulse = "", onOpenConversation, onAttentionChanged }) {
  const [tab, setTab] = useState("overview");
  const [overview, setOverview] = useState(null);
  const [error, setError] = useState(null);
  // Bumped after any change made here, so the section on screen reads its data again.
  const [revision, setRevision] = useState(0);
  const tabRefs = useRef({});

  const load = useCallback(async () => {
    try {
      const payload = await api.agentOverview();
      setOverview((current) => (current && JSON.stringify(current) === JSON.stringify(payload) ? current : payload));
      setError(null);
    } catch (err) {
      setError(err);
    }
  }, []);

  // `appPulse` changes when the app's own slow poll sees the agent's counts move, which is how work started by a
  // schedule reaches a workspace that was idle and so not polling for itself.
  useEffect(() => {
    load();
  }, [load, revision, reconnect, appPulse]);

  // While something is working or waiting, keep the picture current; an idle agent is not polled.
  const live = overview ? overview.agent_state !== "IDLE" : false;
  useEffect(() => {
    if (!live) return undefined;
    const timer = window.setInterval(() => {
      if (!document.hidden) load();
    }, REFRESH_MS);
    return () => window.clearInterval(timer);
  }, [live, load]);

  const changed = useCallback(() => {
    setRevision((count) => count + 1);
    onAttentionChanged?.();
  }, [onAttentionChanged]);

  // Tabs follow the ARIA pattern: arrows move between tabs, Home and End jump, and only the current tab is in the tab order.
  function onTabKey(event) {
    const index = AGENT_TABS.findIndex((item) => item.id === tab);
    const last = AGENT_TABS.length - 1;
    const target = { ArrowRight: index === last ? 0 : index + 1, ArrowLeft: index === 0 ? last : index - 1, Home: 0, End: last }[event.key];
    if (target === undefined) return;
    event.preventDefault();
    const next = AGENT_TABS[target].id;
    setTab(next);
    tabRefs.current[next]?.focus();
  }

  // The sections re-read their data when the person changes something here (revision) and whenever the service's
  // own picture changes underneath them: a run moving on, an approval being used (pulse). Without the second, a
  // list read just after Retry or Approve would keep showing the moment before the run caught up.
  const pulse = agentPulse(overview);
  const stamp = `${revision}:${pulse}`;
  const counts = overview?.counts || {};
  const tabCount = {
    tasks: (counts.RUNNING || 0) + (counts.QUEUED || 0) + (counts.PAUSED || 0) + (counts.AWAITING_APPROVAL || 0) + (counts.AWAITING_INPUT || 0),
    approvals: overview ? overview.attention.approvals + overview.attention.questions + overview.attention.entries : 0,
  };

  return (
    <section className="workspace agent-workspace" aria-labelledby="agent-title">
      <header className="workspace-header agent-header">
        <div className="agent-title-row">
          <h1 id="agent-title">Mucarito Agent</h1>
          {/* Where the companion lands on this page. Reserved and empty until the companion layer is mounted. */}
          <span className="companion-perch" data-companion-perch="agent" aria-hidden="true" />
          {overview && (
            <span className={`status-chip agent-state agent-state-${overview.agent_state.toLowerCase()}`} data-testid="agent-state">
              {agentStateLabel(overview.agent_state)}
            </span>
          )}
        </div>
        <p className="muted small">
          Longer work, schedules and approvals. Tasks run only while Múcaro AI is running on this computer, and anything that changes data waits for your approval.
        </p>
      </header>
      <div className="agent-tabs" role="tablist" aria-label="Mucarito Agent sections" onKeyDown={onTabKey}>
        {AGENT_TABS.map((item) => (
          <button
            key={item.id}
            type="button"
            role="tab"
            id={`agent-tab-${item.id}`}
            ref={(node) => { tabRefs.current[item.id] = node; }}
            aria-selected={tab === item.id}
            aria-controls={`agent-panel-${item.id}`}
            tabIndex={tab === item.id ? 0 : -1}
            onClick={() => setTab(item.id)}
          >
            {item.label}
            {tabCount[item.id] > 0 && <span className="tab-count" aria-label={`${tabCount[item.id]} open`}>{tabCount[item.id]}</span>}
          </button>
        ))}
      </div>
      {error && <p className="error-card" role="alert">{error.status}: {error.message}</p>}
      <div className="agent-panel" role="tabpanel" id={`agent-panel-${tab}`} aria-labelledby={`agent-tab-${tab}`} tabIndex={0}>
        {tab === "overview" && <Overview overview={overview} onOpenTab={setTab} onOpenConversation={onOpenConversation} onChanged={changed} announce={announce} />}
        {tab === "tasks" && <AgentTasks revision={stamp} onChanged={changed} onOpenConversation={onOpenConversation} announce={announce} />}
        {tab === "projects" && <AgentProjects onOpenConversation={onOpenConversation} announce={announce} />}
        {tab === "automations" && (
          <>
            <p className="muted small">
              A schedule sends its prompt to its own chat at the times you choose. Its mode is its permission: a scheduled run can propose actions, and each one still waits for you.
            </p>
            <ScheduledTasks options={options} onChanged={changed} onOpenConversation={onOpenConversation} />
          </>
        )}
        {tab === "approvals" && <AgentApprovals revision={stamp} onChanged={changed} onOpenConversation={onOpenConversation} announce={announce} />}
        {tab === "activity" && <AgentActivity revision={stamp} onOpenConversation={onOpenConversation} />}
      </div>
    </section>
  );
}

function Overview({ overview, onOpenTab, onOpenConversation, onChanged, announce }) {
  if (!overview) return <p className="muted">Loading…</p>;
  const needs = attentionLines(overview);
  return (
    <div className="agent-overview">
      <section aria-labelledby="agent-attention">
        <h2 id="agent-attention" className="section-title">Needs your attention</h2>
        {needs.length ? (
          <>
            <ul className="agent-attention" data-testid="agent-attention">
              {needs.map((line) => <li key={line}>{line}</li>)}
            </ul>
            <button type="button" className="secondary-button" onClick={() => onOpenTab(overview.attention.approvals + overview.attention.questions + overview.attention.entries ? "approvals" : "tasks")}>
              Review
            </button>
          </>
        ) : (
          <p className="muted small">Nothing is waiting on you.</p>
        )}
      </section>
      <section aria-labelledby="agent-active">
        <h2 id="agent-active" className="section-title">Current work</h2>
        {overview.active.length ? (
          <ul className="task-list" aria-label="Current tasks">
            {overview.active.map((run) => <TaskRow key={run.run_id} run={run} onChanged={onChanged} onOpenConversation={onOpenConversation} announce={announce} />)}
          </ul>
        ) : (
          <p className="muted small">No task is running, queued or paused. Start one from a chat or a schedule.</p>
        )}
      </section>
      <section aria-labelledby="agent-upcoming">
        <h2 id="agent-upcoming" className="section-title">Upcoming schedules</h2>
        {!overview.scheduler_running && <p className="muted small">The scheduler is off on this Múcaro AI service, so schedules do not fire on their own.</p>}
        {overview.upcoming.length ? (
          <ul className="task-list" aria-label="Upcoming schedules">
            {overview.upcoming.map((row) => (
              <li key={row.schedule_id} className="task-row">
                <div className="task-head">
                  <strong className="grow">{row.title}</strong>
                  <span className="muted small">{when(row.next_run_at)}</span>
                </div>
                <p className="muted small">{row.cadence_label}{row.missed_count ? ` · missed ${row.missed_count}` : ""}</p>
              </li>
            ))}
          </ul>
        ) : (
          <p className="muted small">{overview.schedule_count ? "No schedule is switched on." : "No schedules yet."}</p>
        )}
        <button type="button" className="ghost-button" onClick={() => onOpenTab("automations")}>Manage automations</button>
      </section>
      <section aria-labelledby="agent-recent">
        <h2 id="agent-recent" className="section-title">Recently finished</h2>
        {overview.recent.length ? (
          <ul className="task-list" aria-label="Recently finished tasks">
            {overview.recent.map((run) => <TaskRow key={run.run_id} run={run} onChanged={onChanged} onOpenConversation={onOpenConversation} announce={announce} />)}
          </ul>
        ) : (
          <p className="muted small">Nothing has finished yet.</p>
        )}
      </section>
    </div>
  );
}
