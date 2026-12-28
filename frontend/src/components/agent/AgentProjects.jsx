import React, { useCallback, useEffect, useState } from "react";
import { api } from "../../api.js";
import { STATE_LABEL } from "../../feed.js";
import { ConfirmSheet } from "../ConfirmSheet.jsx";
import { when } from "./when.js";

const MAX_INSTRUCTIONS = 1800;

function Links({ label, kind, ids, candidates, nameOf, onLink, onOpen }) {
  const [pick, setPick] = useState("");
  const free = candidates.filter((row) => !ids.includes(row.id));
  return (
    <section className="project-links">
      <h3 className="section-title">{label}</h3>
      {!ids.length && <p className="muted small">None linked.</p>}
      <ul className="task-list">
        {ids.map((id) => (
          <li key={id} className="task-head project-link">
            <span className="grow">{nameOf(id)}</span>
            {onOpen && <button type="button" className="ghost-button" onClick={() => onOpen(id)}>Open</button>}
            <button type="button" className="ghost-button" aria-label={`Unlink ${nameOf(id)}`} onClick={() => onLink(kind, id, false)}>Unlink</button>
          </li>
        ))}
      </ul>
      {free.length > 0 && (
        <div className="inline-form">
          <label className="field grow">
            <span>Add {kind === "conversation" ? "a chat" : "a schedule"}</span>
            <select value={pick} onChange={(event) => setPick(event.target.value)}>
              <option value="">Choose…</option>
              {free.map((row) => <option key={row.id} value={row.id}>{row.name}</option>)}
            </select>
          </label>
          <button type="button" className="secondary-button" disabled={!pick} onClick={() => { onLink(kind, pick, true); setPick(""); }}>Link</button>
        </div>
      )}
    </section>
  );
}

function ProjectDetail({ project, chats, schedules, onSaved, onDeleted, onOpenConversation, announce }) {
  const [name, setName] = useState(project.name);
  const [instructions, setInstructions] = useState(project.instructions || "");
  const [remote, setRemote] = useState(project.repo?.remote_repo || "");
  const [root, setRoot] = useState(project.repo?.repo_root || "");
  const [runs, setRuns] = useState(null);
  const [error, setError] = useState(null);
  const [confirming, setConfirming] = useState(false);
  const id = project.project_id;

  useEffect(() => {
    let live = true;
    api.projectRuns(id).then((payload) => live && setRuns(payload.runs)).catch(() => live && setRuns([]));
    return () => {
      live = false;
    };
  }, [id, project.conversation_ids.length]);

  async function run(fn, done) {
    setError(null);
    try {
      await fn();
      await onSaved();
      if (done) announce?.(done);
    } catch (err) {
      setError(err);
    }
  }

  const save = (event) => {
    event.preventDefault();
    run(() => api.updateProject(id, { name, instructions, repo: remote.trim() || root.trim() ? { repo_root: root.trim(), remote_repo: remote.trim() || null } : null }), "Project saved.");
  };
  const link = (kind, itemId, linked) => run(() => api.linkProject(id, kind, itemId, linked), linked ? "Linked." : "Unlinked.");
  const chatName = (chatId) => chats.find((row) => row.id === chatId)?.name || "A chat that was deleted";
  const scheduleName = (scheduleId) => schedules.find((row) => row.id === scheduleId)?.name || "A schedule that was deleted";

  return (
    <div className="project-detail" data-testid="agent-project-detail">
      {error && <p className="error-card" role="alert">{error.status}: {error.message}</p>}
      <form className="project-form" onSubmit={save}>
        <label className="field">
          <span>Name</span>
          <input value={name} maxLength={80} required onChange={(event) => setName(event.target.value)} />
        </label>
        <label className="field">
          <span>Instructions</span>
          <textarea rows={4} maxLength={MAX_INSTRUCTIONS} value={instructions} onChange={(event) => setInstructions(event.target.value)} />
        </label>
        <p className="muted small">
          Given to the model in this project's chats, the same way saved memory is: as context, within the same size limit. Instructions never approve an action.
        </p>
        <div className="inline-form">
          <label className="field grow">
            <span>Repository on GitHub (owner/name)</span>
            <input value={remote} maxLength={200} placeholder="owner/name" onChange={(event) => setRemote(event.target.value)} />
          </label>
          <label className="field grow">
            <span>Folder on this computer</span>
            <input value={root} maxLength={2000} onChange={(event) => setRoot(event.target.value)} />
          </label>
        </div>
        <p className="muted small">Kept for reference. Each chat still uses its own repository setting.</p>
        <div className="schedule-actions">
          <button type="submit" className="primary-button" disabled={!name.trim()}>Save project</button>
          <button type="button" className="ghost-button danger-text" onClick={() => setConfirming(true)}>Delete project…</button>
        </div>
      </form>
      <Links label="Chats" kind="conversation" ids={project.conversation_ids} candidates={chats} nameOf={chatName} onLink={link} onOpen={onOpenConversation} />
      <Links label="Schedules" kind="schedule" ids={project.schedule_ids} candidates={schedules} nameOf={scheduleName} onLink={link} />
      <section>
        <h3 className="section-title">Task history</h3>
        {!runs && <p className="muted small">Loading…</p>}
        {runs && !runs.length && <p className="muted small">No tasks yet in this project's chats.</p>}
        <ul className="task-list">
          {(runs || []).map((item) => (
            <li key={item.run_id} className="task-row">
              <div className="task-head">
                <span className={`status-chip status-${item.state.toLowerCase()}`}>{STATE_LABEL[item.state] || item.state}</span>
                <span className="grow task-prompt">{item.prompt_preview}</span>
              </div>
              <p className="muted small">{chatName(item.conversation_id)} · {when(item.finished_at || item.started_at || item.created_at)}</p>
            </li>
          ))}
        </ul>
      </section>
      {confirming && (
        <ConfirmSheet title="Delete project?" confirmLabel="Delete project" onClose={() => setConfirming(false)} onConfirm={async () => { await api.deleteProject(id); await onDeleted(); }}>
          <p>Only the project is removed. Its chats, schedules, tasks and sources stay.</p>
        </ConfirmSheet>
      )}
    </div>
  );
}

// Projects: a name, instructions and a set of chats and schedules that belong together. A project keeps no tasks
// and no memory of its own; its history is the task history of its chats.
export function AgentProjects({ onOpenConversation, announce }) {
  const [projects, setProjects] = useState(null);
  const [chats, setChats] = useState([]);
  const [schedules, setSchedules] = useState([]);
  const [selected, setSelected] = useState(null);
  const [name, setName] = useState("");
  const [error, setError] = useState(null);

  const load = useCallback(async () => {
    try {
      const [list, conversations, scheduled] = await Promise.all([api.projects(), api.conversations(), api.schedules()]);
      setProjects(list.projects);
      setChats((conversations.conversations || []).map((row) => ({ id: row.conversation_id, name: row.title })));
      setSchedules((scheduled.schedules || []).map((row) => ({ id: row.schedule_id, name: row.title })));
      setError(null);
    } catch (err) {
      setError(err);
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  async function create(event) {
    event.preventDefault();
    if (!name.trim()) return;
    try {
      const created = await api.createProject({ name: name.trim() });
      setName("");
      await load();
      setSelected(created.project.project_id);
      announce?.("Project created.");
    } catch (err) {
      setError(err);
    }
  }

  const current = projects?.find((row) => row.project_id === selected) || null;
  return (
    <div className="agent-projects">
      {error && <p className="error-card" role="alert">{error.status}: {error.message}</p>}
      <form className="inline-form" onSubmit={create}>
        <label className="field grow">
          <span>New project</span>
          <input value={name} maxLength={80} placeholder="Project name" onChange={(event) => setName(event.target.value)} />
        </label>
        <button type="submit" className="secondary-button" disabled={!name.trim()}>Create project</button>
      </form>
      {!projects && !error && <p className="muted">Loading…</p>}
      {projects && !projects.length && <p className="muted">No projects yet. A project groups the chats and schedules of one ongoing piece of work and gives them shared instructions.</p>}
      {projects && projects.length > 0 && (
        <ul className="task-list" aria-label="Projects">
          {projects.map((row) => (
            <li key={row.project_id} className="task-row">
              <button type="button" className="project-row" aria-expanded={selected === row.project_id} onClick={() => setSelected(selected === row.project_id ? null : row.project_id)}>
                <strong>{row.name}</strong>
                <span className="muted small">
                  {row.conversation_ids.length} chat{row.conversation_ids.length === 1 ? "" : "s"} · {row.schedule_ids.length} schedule{row.schedule_ids.length === 1 ? "" : "s"}
                  {row.instructions ? " · has instructions" : ""}
                </span>
              </button>
              {current?.project_id === row.project_id && (
                <ProjectDetail
                  key={row.project_id}
                  project={current}
                  chats={chats}
                  schedules={schedules}
                  onSaved={load}
                  onDeleted={async () => { setSelected(null); await load(); announce?.("Project deleted. Its chats and schedules were kept."); }}
                  onOpenConversation={onOpenConversation}
                  announce={announce}
                />
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
