import React, { useCallback, useEffect, useState } from "react";
import { api } from "../api.js";
import { STATE_LABEL } from "../feed.js";
import { modelLabel, modelOf } from "./ModelSetup.jsx";

const MODE_LABEL = { plan: "Plan", ask: "Ask first", auto: "Auto (local read-only)" };
const WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"];
const OUTCOME_LABEL = {
  STARTED: "Started",
  ALREADY_STARTED: "Started",
  SKIPPED_BUSY: "Skipped: the chat was still busy",
  MISSED: "Missed: Mucaro was not running",
  FAILED_TO_START: "Could not start",
  CHAT_DELETED: "Paused: its chat was deleted",
};

function when(stamp) {
  if (!stamp) return "—";
  const date = new Date(stamp);
  return Number.isNaN(date.getTime()) ? stamp : date.toLocaleString([], { weekday: "short", hour: "2-digit", minute: "2-digit", month: "short", day: "numeric" });
}

function cadenceFrom(form) {
  if (form.kind === "interval") return { kind: "interval", minutes: Number(form.minutes) };
  if (form.kind === "daily") return { kind: "daily", time: form.time };
  return { kind: "weekly", weekday: form.weekday, time: form.time };
}

const EMPTY = { title: "", prompt: "", mode: "ask", kind: "daily", minutes: 60, time: "08:00", weekday: "monday" };

function NewSchedule({ options, onCreated }) {
  const [form, setForm] = useState(EMPTY);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const set = (key) => (event) => setForm((current) => ({ ...current, [key]: event.target.value }));
  const model = modelOf(options);
  return (
    <form
      className="schedule-form"
      onSubmit={async (event) => {
        event.preventDefault();
        setBusy(true);
        setError(null);
        try {
          const { schedule } = await api.createSchedule({
            title: form.title.trim(),
            prompt: form.prompt.trim(),
            mode: form.mode,
            cadence: cadenceFrom(form),
            options: { top_k: options.top_k, retrieval_strategy: options.retrieval_strategy, ...model },
          });
          setForm(EMPTY);
          onCreated(schedule);
        } catch (err) {
          setError(err);
        } finally {
          setBusy(false);
        }
      }}
    >
      <label className="field">
        <span>Name</span>
        <input value={form.title} maxLength={80} onChange={set("title")} required />
      </label>
      <label className="field">
        <span>Message to send</span>
        <textarea rows={3} value={form.prompt} maxLength={20000} onChange={set("prompt")} required />
      </label>
      <div className="schedule-row">
        <label className="field">
          <span>Repeat</span>
          <select value={form.kind} onChange={set("kind")}>
            <option value="interval">Every few minutes or hours</option>
            <option value="daily">Daily</option>
            <option value="weekly">Weekly</option>
          </select>
        </label>
        {form.kind === "interval" && (
          <label className="field">
            <span>Minutes apart (15 or more)</span>
            <input type="number" min={15} max={10080} step={5} value={form.minutes} onChange={set("minutes")} required />
          </label>
        )}
        {form.kind === "weekly" && (
          <label className="field">
            <span>Day</span>
            <select value={form.weekday} onChange={set("weekday")}>
              {WEEKDAYS.map((day) => <option key={day} value={day}>{day[0].toUpperCase() + day.slice(1)}</option>)}
            </select>
          </label>
        )}
        {form.kind !== "interval" && (
          <label className="field">
            <span>Time (this computer)</span>
            <input type="time" value={form.time} onChange={set("time")} required />
          </label>
        )}
        <label className="field">
          <span>Mode</span>
          <select value={form.mode} onChange={set("mode")}>
            {Object.entries(MODE_LABEL).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </select>
        </label>
      </div>
      <p className="muted small">
        Uses the default model ({modelLabel(model)}). It runs only while Mucaro is running. Anything that needs your approval waits for you.
      </p>
      {error && <p className="error-text small" role="alert">{error.status}: {error.message}</p>}
      <button type="submit" className="secondary-button" disabled={busy || !form.title.trim() || !form.prompt.trim()}>
        Add schedule
      </button>
    </form>
  );
}

// Scheduled tasks (Phase 4a), shown at the top of Background tasks.
export function ScheduledTasks({ options, onOpenConversation, onChanged }) {
  const [rows, setRows] = useState(null);
  const [adding, setAdding] = useState(false);
  const [error, setError] = useState(null);
  const [running, setRunning] = useState(true);
  const [confirming, setConfirming] = useState(null); // a schedule whose Delete was pressed once; its chat stays

  const load = useCallback(async () => {
    try {
      const payload = await api.schedules();
      setRows(payload.schedules);
      setRunning(payload.scheduler_running !== false);
    } catch (err) {
      setError(err);
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  async function act(fn) {
    setError(null);
    try {
      await fn();
      await load();
      onChanged?.(); // Run now starts a run: the run list below is re-read
    } catch (err) {
      setError(err);
    }
  }

  return (
    <section className="scheduled" aria-labelledby="scheduled-title">
      <div className="task-head">
        <h3 id="scheduled-title" className="grow">Scheduled</h3>
        <button type="button" className="ghost-button" aria-expanded={adding} onClick={() => setAdding((open) => !open)}>
          {adding ? "Cancel" : "New schedule"}
        </button>
      </div>
      {!running && <p className="muted small">The scheduler is off on this Mucaro service (MUCARO_AI_SCHEDULER=0), so schedules do not fire on their own.</p>}
      {adding && (
        <NewSchedule
          options={options}
          onCreated={() => {
            setAdding(false);
            load();
          }}
        />
      )}
      {error && <p className="error-text small" role="alert">{error.status}: {error.message}</p>}
      {rows && !rows.length && !adding && <p className="muted small">No schedules. A schedule sends a message to its own chat at the times you choose.</p>}
      {rows && rows.length > 0 && (
        <ul className="task-list" aria-label="Schedules">
          {rows.map((row) => (
            <li key={row.schedule_id} className="task-row">
              <div className="task-head">
                <span className={`status-chip ${row.enabled ? "status-running" : "status-queued"}`}>{row.enabled ? "On" : "Paused"}</span>
                <strong className="grow">{row.title}</strong>
              </div>
              <p className="muted small">
                {row.cadence_label} · {MODE_LABEL[row.mode] || row.mode}
                {row.enabled ? ` · next ${when(row.next_run_at)}` : ""}
                {row.missed_count ? ` · missed ${row.missed_count}` : ""}
              </p>
              {row.last_outcome && (
                <p className="muted small">
                  Last: {OUTCOME_LABEL[row.last_outcome] || row.last_outcome} {when(row.last_fired_at)}
                  {row.last_run_state ? ` · ${STATE_LABEL[row.last_run_state] || row.last_run_state}` : ""}
                </p>
              )}
              <div className="schedule-actions">
                <button type="button" className="ghost-button" onClick={() => onOpenConversation(row.conversation_id)}>
                  Open chat
                </button>
                <button type="button" className="ghost-button" onClick={() => act(() => api.runSchedule(row.schedule_id))} aria-label={`Run ${row.title} now`}>
                  Run now
                </button>
                <button
                  type="button"
                  className="ghost-button"
                  onClick={() => act(() => api.updateSchedule(row.schedule_id, { enabled: !row.enabled }))}
                  aria-label={`${row.enabled ? "Pause" : "Resume"} ${row.title}`}
                >
                  {row.enabled ? "Pause" : "Resume"}
                </button>
                {confirming === row.schedule_id ? (
                  <>
                    <button type="button" className="secondary-button" onClick={() => act(() => api.deleteSchedule(row.schedule_id)).then(() => setConfirming(null))}>
                      Delete schedule
                    </button>
                    <button type="button" className="ghost-button" onClick={() => setConfirming(null)}>
                      Keep
                    </button>
                  </>
                ) : (
                  <button type="button" className="ghost-button" onClick={() => setConfirming(row.schedule_id)} aria-label={`Delete ${row.title}`}>
                    Delete
                  </button>
                )}
              </div>
              {confirming === row.schedule_id && <p className="muted small">The schedule stops. Its chat and past runs stay.</p>}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
