import React, { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api.js";
import { formatBytes } from "../modelPulls.js";
import { runtimeSnapshot } from "../modelRuntimeStatus.js";

/**
 * What the built-in engine is doing right now: whether it can start, and the model processes it has loaded. This only
 * reads GET /engine/ps; it never starts the engine, loads a model or downloads one. An answer that cannot be read is
 * shown as unknown, not as "nothing loaded". `refreshKey` changes when the store changes; `onRefresh` lets the button
 * reload the list of stored models above it as well.
 */
export function ModelRuntimeStatus({ refreshKey = 0, onRefresh = () => {} }) {
  const [snapshot, setSnapshot] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const serial = useRef(0); // only the newest request may set state

  const refresh = useCallback(async () => {
    const request = ++serial.current;
    setLoading(true);
    setError(null);
    setSnapshot(null);
    try {
      const next = runtimeSnapshot(await api.engineStatus());
      if (!next) throw new Error("INVALID_ENGINE_STATUS");
      if (serial.current === request) setSnapshot(next);
    } catch (err) {
      if (serial.current === request) setError(err);
    } finally {
      if (serial.current === request) setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refresh();
    return () => {
      serial.current++;
    };
  }, [refresh, refreshKey]);

  return (
    <section className="model-runtime-status" data-testid="model-runtime-status" aria-label="Built-in engine status">
      <div className="model-runtime-heading">
        <h3 className="section-title">Built-in engine status</h3>
        <button type="button" className="secondary-button" disabled={loading} onClick={() => { void refresh(); onRefresh(); }}>
          Refresh status
        </button>
      </div>
      <p className="muted small">This only reads the engine's current state. It does not start the engine or download a model.</p>
      {loading && <p role="status" className="muted small">Checking the engine…</p>}
      {error && (
        <p role="alert" className="small warning-inline" data-testid="engine-status-unavailable">
          The engine's status could not be read, so the number of loaded models is unknown. <span className="mono">{error.status || "INVALID_ENGINE_STATUS"}</span>
        </p>
      )}
      {snapshot && (
        <>
          <dl className="facts" data-testid="engine-status-facts">
            <dt>Engine</dt>
            <dd>{snapshot.engineAvailable ? "Can be started" : "Unavailable"}</dd>
            <dt>Running model processes</dt>
            <dd data-testid="engine-active-count">{snapshot.alive}</dd>
            <dt>Registered model processes</dt>
            <dd>{snapshot.registered}</dd>
            <dt>Most models loaded at once</dt>
            <dd>{snapshot.maxLoaded ?? "Not reported"}</dd>
            <dt>Memory budget for models</dt>
            <dd>{snapshot.memoryBudget === null ? "Not reported" : formatBytes(snapshot.memoryBudget)}</dd>
          </dl>
          {!snapshot.engineAvailable && (
            <p className="small warning-inline" data-testid="engine-unavailable-reasons">
              <span className="mono">{snapshot.reasons.join(" · ")}</span>
            </p>
          )}
          {snapshot.rows.length === 0 ? (
            <p className="muted small" data-testid="engine-no-processes">The engine has no model loaded.</p>
          ) : (
            <ul className="model-list" aria-label="Loaded model processes">
              {snapshot.rows.map((row) => (
                <li className="model-row" key={`${row.pid}:${row.startedAt}`}>
                  <div className="model-row-text">
                    <strong>{row.model}</strong>
                    <span className="muted small">
                      {[row.role, formatBytes(row.size), row.contextTokens === null ? null : `context ${row.contextTokens}`].filter(Boolean).join(" · ")}
                    </span>
                    <span className="mono small">{row.digest}</span>
                    <span className="small">Requests in progress: {row.inUse} · Process ID: {row.pid}</span>
                  </div>
                  <span className={`status-chip ${row.alive ? "status-completed" : "status-failed"}`}>{row.alive ? "Running" : "Not running"}</span>
                </li>
              ))}
            </ul>
          )}
          <p className="muted small">A snapshot of this moment. It does not test that a model answers.</p>
        </>
      )}
    </section>
  );
}
