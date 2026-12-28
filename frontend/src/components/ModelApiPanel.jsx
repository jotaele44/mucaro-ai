import React, { useCallback, useEffect, useId, useRef, useState } from "react";
import { api } from "../api.js";
import { copyFailureMessage, copyText } from "../clipboard.js";
import { ConfirmSheet } from "./ConfirmSheet.jsx";
import { modelApiErrorText, modelApiStateText, parsePort, scopeText, whenText } from "../modelApi.js";

/**
 * The model API for other applications: its on/off switch, the addresses to give another program, and its keys.
 * It is off until the person turns it on here, listens on this computer only, and every request needs one of the
 * keys made here. A key is shown once, when it is made.
 */
export function ModelApiPanel({ announce = () => {} }) {
  const [state, setState] = useState(null);
  const [port, setPort] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [name, setName] = useState("");
  const [manage, setManage] = useState(false);
  const [fresh, setFresh] = useState(null); // the key just made: { key, name }
  const [pendingRevoke, setPendingRevoke] = useState(null);
  const id = useId();
  const alive = useRef(true);

  const show = useCallback((next) => {
    if (!alive.current) return;
    setState(next);
    setPort(String(next.port ?? ""));
  }, []);

  useEffect(() => {
    alive.current = true;
    api.modelApi().then(show).catch((err) => alive.current && setError(err));
    return () => {
      alive.current = false;
    };
  }, [show]);

  async function run(action, done) {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      done(await action());
    } catch (err) {
      if (alive.current) setError(err);
    } finally {
      if (alive.current) setBusy(false);
    }
  }

  const typedPort = parsePort(port);
  const portChanged = state && typedPort !== null && typedPort !== state.port;

  function setEnabled(enabled) {
    if (enabled && typedPort === null) {
      setError({ status: "ERROR_MODEL_API_PORT_INVALID" });
      return;
    }
    run(
      () => api.setModelApi(enabled, enabled ? typedPort : undefined),
      (next) => {
        show(next);
        announce(enabled ? `Other applications can now use these models at ${next.address}.` : "Other applications can no longer use these models.");
      },
    );
  }

  function createKey(event) {
    event.preventDefault();
    const label = name.trim();
    if (!label) return;
    run(
      async () => {
        const created = await api.createModelApiKey(label, manage ? ["inference", "manage"] : ["inference"]);
        return { created, next: await api.modelApi() };
      },
      ({ created, next }) => {
        show(next);
        setFresh({ key: created.key, name: created.record?.name || label });
        setName("");
        setManage(false);
        announce(`Key “${label}” made. Copy it now; it cannot be shown again.`);
      },
    );
  }

  async function revoke(key) {
    await api.revokeModelApiKey(key.id);
    const next = await api.modelApi();
    show(next);
    if (fresh?.name === key.name) setFresh(null);
    setPendingRevoke(null);
    announce(`Key “${key.name}” no longer works.`);
  }

  async function copy(text, what) {
    const result = await copyText(text);
    announce(result.ok ? `${what} copied.` : copyFailureMessage(result));
  }

  const keys = state?.keys || [];
  const unavailable = state && !state.available;

  return (
    <fieldset className="panel" data-testid="model-api-panel">
      <legend>Other applications on this computer</legend>
      <p className="muted small">
        An editor, a script or another program on this computer can use the models in the store through Mucaro. It is off until you turn it on, it is
        reachable from this computer only, and every program needs one of the keys below. Programs get the model and nothing else: no sources, memory,
        tools or chats.
      </p>

      {!state && !error && <p className="muted small">Loading…</p>}

      {state && (
        <>
          <label className="switch">
            <input
              type="checkbox"
              checked={state.listening}
              disabled={busy || unavailable}
              onChange={(event) => setEnabled(event.target.checked)}
              data-testid="model-api-switch"
            />
            <span>Let other applications use these models</span>
          </label>
          <p className={`small ${state.error && !state.listening ? "warning-inline" : "muted"}`} role="status" data-testid="model-api-state">
            {modelApiStateText(state)}
          </p>

          {!unavailable && (
            <div className="inline-form">
              <label className="field">
                <span>Port</span>
                <input
                  type="text"
                  inputMode="numeric"
                  autoComplete="off"
                  value={port}
                  onChange={(event) => setPort(event.target.value)}
                  aria-describedby={`${id}-port-hint`}
                  data-testid="model-api-port"
                />
              </label>
              {state.listening && portChanged && (
                <button type="button" className="secondary-button" disabled={busy} onClick={() => setEnabled(true)}>
                  Move to this port
                </button>
              )}
            </div>
          )}
          {!unavailable && (
            <p id={`${id}-port-hint`} className="muted small">
              A number from 1024 to 65535. Change it only if another program already uses this one.
            </p>
          )}

          {state.listening && (
            <ul className="model-list" aria-label="Addresses for other applications" data-testid="model-api-addresses">
              {[
                ["For programs that ask for an OpenAI base URL", state.openai_base_url],
                ["For programs that ask for an Ollama address", state.ollama_base_url],
              ].map(([label, address]) => (
                <li key={address} className="model-row">
                  <div className="model-row-text">
                    <strong>{address}</strong>
                    <span className="muted small">{label}</span>
                  </div>
                  <button type="button" className="secondary-button" onClick={() => copy(address, "Address")} aria-label={`Copy ${address}`}>
                    Copy
                  </button>
                </li>
              ))}
            </ul>
          )}
        </>
      )}

      {error && (
        <p className="error-text" role="alert" data-testid="model-api-error">
          {modelApiErrorText(error)}
        </p>
      )}

      {state && !unavailable && (
        <>
          <h3 className="section-title">Keys</h3>
          {keys.length === 0 && (
            <p className="muted small" data-testid="model-api-no-keys">
              No key yet. A program cannot connect without one.
            </p>
          )}
          {keys.length > 0 && (
            <ul className="model-list" aria-label="Keys" data-testid="model-api-keys">
              {keys.map((key) => (
                <li key={key.id} className="model-row">
                  <div className="model-row-text">
                    <strong>{key.name}</strong>
                    <span className="muted small">
                      {[scopeText(key.scopes), `made ${whenText(key.created_at, "at an unknown time")}`, `last used ${whenText(key.last_used_at)}`].join(" · ")}
                    </span>
                  </div>
                  <button type="button" className="secondary-button" onClick={() => setPendingRevoke(key)} aria-label={`Revoke ${key.name}`}>
                    Revoke
                  </button>
                </li>
              ))}
            </ul>
          )}

          {fresh && (
            <div className="model-pull" data-testid="model-api-new-key">
              <p className="small">
                <strong>Key for “{fresh.name}”.</strong> Copy it now and paste it into the other program as its API key. Mucaro does not keep it and cannot
                show it again.
              </p>
              <p className="small">
                <code data-testid="model-api-new-key-value" style={{ overflowWrap: "anywhere" }}>{fresh.key}</code>
              </p>
              <div className="button-row">
                <button type="button" className="primary-button" onClick={() => copy(fresh.key, "Key")}>
                  Copy key
                </button>
                <button type="button" className="secondary-button" onClick={() => setFresh(null)}>
                  I have copied it
                </button>
              </div>
            </div>
          )}

          <form className="model-pull-form" onSubmit={createKey} aria-label="Make a key">
            <div className="inline-form">
              <label className="field grow">
                <span>Name for a new key (the program that will use it)</span>
                <input
                  type="text"
                  autoComplete="off"
                  maxLength={64}
                  value={name}
                  onChange={(event) => setName(event.target.value)}
                  data-testid="model-api-key-name"
                />
              </label>
              <button type="submit" className="primary-button" disabled={!name.trim() || busy}>
                Make key
              </button>
            </div>
            <label className="switch">
              <input type="checkbox" checked={manage} onChange={(event) => setManage(event.target.checked)} />
              <span>This program may also copy and delete models</span>
            </label>
          </form>
        </>
      )}

      {pendingRevoke && (
        <ConfirmSheet title="Revoke this key?" confirmLabel="Revoke" onConfirm={() => revoke(pendingRevoke)} onClose={() => setPendingRevoke(null)}>
          <p>The program using “{pendingRevoke.name}” will be refused from its next request. This cannot be undone; make a new key if it needs access again.</p>
        </ConfirmSheet>
      )}
    </fieldset>
  );
}
