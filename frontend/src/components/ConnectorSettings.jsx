import React, { useEffect, useState } from "react";
import { api } from "../api.js";

const REASON_TEXT = {
  CONNECTOR_DISABLED: "Switched off.",
  CONNECTOR_REMOTE_NOT_ALLOWED: "On another computer and not allowed yet.",
  LIVE_MODE_DISABLED: "On another computer, and live mode is off on this Mucaro service (MUCARO_AI_LIVE_MODE=1).",
};

const EMPTY_FORM = { name: "", transport: "stdio", command: "", url: "", apiKey: "", confirm: false, allowRemote: false };

/**
 * Connectors (Phase 4b): MCP servers whose tools a chat's model may propose. A local server is a command this computer
 * runs; a network server is a URL. Saving runs nothing: the tool list is read only when the person presses Refresh, and
 * every call a model proposes asks first. A command must be confirmed, a server on another computer must be allowed,
 * and the API key is write-only.
 */
export function ConnectorSettings({ announce }) {
  const [state, setState] = useState(null);
  const [form, setForm] = useState(EMPTY_FORM);
  const [busy, setBusy] = useState(null);
  const [error, setError] = useState(null);
  const [confirmingDelete, setConfirmingDelete] = useState(null);

  async function load() {
    try {
      setState(await api.connectors());
    } catch (err) {
      setError(err);
    }
  }

  useEffect(() => {
    load();
  }, []);

  async function act(key, action, message) {
    setBusy(key);
    setError(null);
    try {
      await action();
      await load();
      if (message) announce?.(message);
      return true;
    } catch (err) {
      setError(err);
      return false;
    } finally {
      setBusy(null);
    }
  }

  const set = (field) => (event) => setForm({ ...form, [field]: event.target.type === "checkbox" ? event.target.checked : event.target.value });

  async function add(event) {
    event.preventDefault();
    const payload = { name: form.name.trim(), transport: form.transport };
    if (form.transport === "stdio") {
      payload.command = form.command.trim();
      payload.confirm_command = form.confirm;
    } else {
      payload.url = form.url.trim();
      payload.allow_remote = form.allowRemote;
      if (form.apiKey.trim()) payload.api_key = form.apiKey.trim();
    }
    if (await act("add", () => api.createConnector(payload), `Connector ${payload.name || "added"} saved. Refresh it to read its tools.`)) {
      setForm(EMPTY_FORM);
    }
  }

  const rows = state?.connectors || [];
  return (
    <fieldset className="panel" aria-describedby="connectors-help">
      <legend>Connectors</legend>
      <p id="connectors-help" className="muted small">
        Connect MCP servers so a chat's model can propose using their tools. Switch them on per chat from the chat's Model button.
        Every call asks you first, and what a server returns is treated as untrusted. Saving a connector runs nothing; Refresh reads its tools.
      </p>
      {error && <p className="error-text small" role="alert">{error.status}: {error.message}</p>}

      {rows.length > 0 && (
        <ul className="connector-list">
          {rows.map((row) => (
            <li key={row.server_id} className="connector-row" data-testid={`connector-${row.server_id}`}>
              <div className="connector-head">
                <strong>{row.name}</strong>
                <span className={`status-chip ${row.ready ? "status-completed" : "status-failed"}`}>{row.ready ? "Ready" : "Not ready"}</span>
              </div>
              <p className="small muted connector-target">
                {row.transport === "stdio" ? <code>{(row.command || []).join(" ")}</code> : <code>{row.url}</code>}
                {row.api_key_configured ? " · key saved" : ""}
              </p>
              {!row.ready && <p className="small">{REASON_TEXT[row.reason] || row.reason}</p>}
              <p className="small">
                {row.tools_refreshed_at
                  ? `${row.tools.length} ${row.tools.length === 1 ? "tool" : "tools"}${row.tools_dropped ? ` (${row.tools_dropped} skipped: unusable name or schema)` : ""}`
                  : "Tools not read yet."}
              </p>
              {row.tools.length > 0 && (
                <details className="connector-tools">
                  <summary className="small">Show tools</summary>
                  <ul className="small">
                    {row.tools.map((tool) => (
                      <li key={tool.name}>
                        <code>{tool.name}</code> {tool.description}
                      </li>
                    ))}
                  </ul>
                </details>
              )}
              <div className="inline-form">
                <button type="button" className="secondary-button" disabled={busy !== null || !row.ready}
                  onClick={() => act(`refresh-${row.server_id}`, () => api.refreshConnector(row.server_id), `${row.name}: tools read.`)}>
                  {busy === `refresh-${row.server_id}` ? "Reading tools…" : "Refresh tools"}
                </button>
                <button type="button" className="ghost-button" disabled={busy !== null}
                  onClick={() => act(`toggle-${row.server_id}`, () => api.updateConnector(row.server_id, { enabled: !row.enabled }), `${row.name} switched ${row.enabled ? "off" : "on"}.`)}>
                  {row.enabled ? "Switch off" : "Switch on"}
                </button>
                {row.transport === "http" && row.locality === "remote" && (
                  <button type="button" className="ghost-button" disabled={busy !== null}
                    onClick={() => act(`remote-${row.server_id}`, () => api.updateConnector(row.server_id, { allow_remote: !row.allow_remote }), null)}>
                    {row.allow_remote ? "Disallow other computer" : "Allow other computer"}
                  </button>
                )}
                {confirmingDelete === row.server_id ? (
                  <>
                    <button type="button" className="secondary-button" disabled={busy !== null}
                      onClick={() => act(`delete-${row.server_id}`, () => api.deleteConnector(row.server_id), `${row.name} removed.`).then(() => setConfirmingDelete(null))}>
                      Remove connector
                    </button>
                    <button type="button" className="ghost-button" onClick={() => setConfirmingDelete(null)}>Keep</button>
                  </>
                ) : (
                  <button type="button" className="ghost-button" onClick={() => setConfirmingDelete(row.server_id)} aria-label={`Remove ${row.name}`}>
                    Remove
                  </button>
                )}
              </div>
            </li>
          ))}
        </ul>
      )}

      <form className="voice-form connector-form" onSubmit={add} aria-label="Add a connector">
        <label className="field">
          <span>Name</span>
          <input autoComplete="off" required maxLength={60} placeholder="Notes" value={form.name} onChange={set("name")} />
        </label>
        <label className="field">
          <span>Kind</span>
          <select value={form.transport} onChange={set("transport")}>
            <option value="stdio">A program on this computer (stdio)</option>
            <option value="http">A server address (Streamable HTTP)</option>
          </select>
        </label>
        {form.transport === "stdio" ? (
          <>
            <label className="field">
              <span>Command</span>
              <input autoComplete="off" spellCheck={false} placeholder="npx -y @modelcontextprotocol/server-filesystem /path/to/folder" value={form.command} onChange={set("command")} />
            </label>
            <label className="switch">
              <input type="checkbox" checked={form.confirm} onChange={set("confirm")} />
              <span>I trust this program. Mucaro may run this command on this computer when I refresh its tools or approve a call.</span>
            </label>
          </>
        ) : (
          <>
            <label className="field">
              <span>Server address</span>
              <input type="url" inputMode="url" autoComplete="off" placeholder="http://127.0.0.1:8000/mcp" value={form.url} onChange={set("url")} />
            </label>
            <label className="field">
              <span>API key (optional)</span>
              <input type="password" autoComplete="off" value={form.apiKey} onChange={set("apiKey")} />
            </label>
            <label className="switch">
              <input type="checkbox" checked={form.allowRemote} onChange={set("allowRemote")} />
              <span>Allow a server on another computer. The arguments of each call you approve are sent to it.</span>
            </label>
          </>
        )}
        <div className="inline-form">
          <button type="submit" className="secondary-button" disabled={busy !== null || (form.transport === "stdio" && !form.confirm)}>
            Add connector
          </button>
        </div>
      </form>
    </fieldset>
  );
}
