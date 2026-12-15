import React, { useCallback, useEffect, useId, useRef, useState } from "react";
import { api, streamPullEvents } from "../api.js";
import { ConfirmSheet } from "./ConfirmSheet.jsx";
import { useOnline } from "../online.js";
import { applyPullEvent, formatBytes, isFinished, originText, pullErrorText, pullPercent, pullStateText } from "../modelPulls.js";

const RECONNECT_MS = 2000;
const RECONNECT_TRIES = 15;
const wait = (ms, signal) =>
  new Promise((resolve) => {
    const timer = setTimeout(resolve, ms);
    signal.addEventListener("abort", () => { clearTimeout(timer); resolve(); }, { once: true });
  });

/**
 * Mucaro's own model store: what is in it, removing a model, and downloading one from Hugging Face. A download starts
 * only when the person asks for it here (or with `mucaro pull`); the file is checked against its published checksum
 * before it becomes usable. `onChanged` tells the model chooser to reload its list.
 */
export function ModelStore({ announce: announceProp = () => {}, onChanged: onChangedProp = () => {} }) {
  // The callbacks are read through refs so a parent that passes new functions on each render does not restart the
  // download being followed.
  const callbacks = useRef({ announce: announceProp, onChanged: onChangedProp });
  callbacks.current = { announce: announceProp, onChanged: onChangedProp };
  const announce = useCallback((text) => callbacks.current.announce(text), []);
  const onChanged = useCallback(() => callbacks.current.onChanged(), []);
  const [models, setModels] = useState(null);
  const [unreadable, setUnreadable] = useState([]);
  const [partials, setPartials] = useState([]);
  const [pull, setPull] = useState(null);
  const [lostTrack, setLostTrack] = useState(false);
  const [source, setSource] = useState("");
  const [name, setName] = useState("");
  const [replace, setReplace] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [pendingRemoval, setPendingRemoval] = useState(null);
  const [confirmDiscard, setConfirmDiscard] = useState(false);
  const online = useOnline();
  const id = useId();
  const following = useRef(null); // { id, controller } of the download being followed
  const alive = useRef(true);

  const refresh = useCallback(async () => {
    const [store, jobs] = await Promise.all([api.engineModels(), api.pulls()]);
    if (!alive.current) return null;
    setModels(store.models || []);
    setUnreadable(store.unreadable || []);
    setPartials(jobs.partials || []);
    return jobs.pulls || [];
  }, []);

  // Follow one download to its end. The event stream is re-opened if it drops; the job itself is the source of truth,
  // so after every drop the job is read again before deciding whether there is anything left to follow.
  const follow = useCallback(
    async (job) => {
      if (following.current?.id === job.id) return;
      following.current?.controller.abort();
      const controller = new AbortController();
      following.current = { id: job.id, controller };
      let current = job;
      let failures = 0;
      setLostTrack(false);
      while (alive.current && !controller.signal.aborted && !isFinished(current)) {
        try {
          const end = await streamPullEvents(job.id, current.last_seq || 0, (event) => {
            current = applyPullEvent(current, event);
            failures = 0;
            if (alive.current && !controller.signal.aborted) setPull(current);
          }, controller.signal);
          if (end?.state) current = { ...current, state: end.state };
        } catch {
          /* dropped connection: fall through to reading the job again */
        }
        if (controller.signal.aborted || !alive.current) return;
        try {
          const jobs = await api.pulls();
          const fresh = (jobs.pulls || []).find((row) => row.id === job.id);
          if (fresh) current = { ...fresh, last_seq: current.last_seq || 0, retry: isFinished(fresh) ? null : current.retry };
          else current = { ...current, state: "FAILED", error: { status: "ERROR_MODEL_PULL_JOB_NOT_FOUND", detail: "" } };
          failures = 0;
          if (alive.current) {
            setPull(current);
            setPartials(jobs.partials || []);
          }
        } catch {
          failures += 1;
          if (failures >= RECONNECT_TRIES) {
            if (alive.current) setLostTrack(true);
            break;
          }
        }
        if (!isFinished(current)) await wait(RECONNECT_MS, controller.signal);
      }
      if (following.current?.controller === controller) following.current = null;
      if (!alive.current || controller.signal.aborted || !isFinished(current)) return;
      if (current.state === "COMPLETED") {
        announce(`Download finished. ${current.ref || "The model"} is ready to use.`);
        onChanged();
      } else if (current.state === "CANCELLED") announce("Download cancelled. The partial file is kept.");
      else announce("The download failed.");
      refresh().catch(() => {});
    },
    [announce, onChanged, refresh],
  );

  useEffect(() => {
    alive.current = true;
    refresh()
      .then((jobs) => {
        // A download started before this page was opened (or from the command line) is picked up and followed.
        const running = (jobs || []).find((row) => !isFinished(row));
        if (running) {
          setPull(running);
          follow(running);
        }
      })
      .catch((err) => alive.current && setError(err));
    return () => {
      alive.current = false;
      following.current?.controller.abort();
      following.current = null;
    };
  }, [refresh, follow]);

  const running = Boolean(pull) && !isFinished(pull);

  async function start(event) {
    event.preventDefault();
    const text = source.trim();
    if (!text || busy || running) return;
    setBusy(true);
    setError(null);
    try {
      const result = await api.pullModel(text, { name: name.trim() || null, replace });
      if (!alive.current) return;
      setPull(result.pull);
      announce("Download started.");
      follow(result.pull);
    } catch (err) {
      if (alive.current) setError(err);
    } finally {
      if (alive.current) setBusy(false);
    }
  }

  async function cancel() {
    if (!pull || busy) return;
    setBusy(true);
    setError(null);
    try {
      await api.cancelPull(pull.id);
      announce("Stopping the download…");
    } catch (err) {
      if (alive.current) setError(err);
    } finally {
      if (alive.current) setBusy(false);
    }
  }

  async function remove(ref) {
    await api.removeEngineModel(ref);
    announce(`Removed ${ref}.`);
    onChanged();
    await refresh();
  }

  async function discard() {
    const result = await api.discardPartials();
    announce(`Deleted ${result.removed} partial download${result.removed === 1 ? "" : "s"} (${formatBytes(result.bytes_freed)}).`);
    await refresh();
  }

  const percent = pull ? pullPercent(pull) : null;
  const partialBytes = partials.reduce((sum, row) => sum + (Number(row.received_bytes) || 0), 0);

  return (
    <fieldset className="panel" data-testid="model-store">
      <legend>Models on this device</legend>
      <p className="muted small">
        Models kept in Mucaro's own store, for the built-in engine. A model runs on this computer; nothing you ask it leaves this device.
      </p>

      {models === null && !error && <p className="muted small">Loading…</p>}
      {models?.length === 0 && <p className="muted small" data-testid="model-store-empty">No model in the store yet. Download one below, or add a file you already have with “mucaro engine import”.</p>}
      {models?.length > 0 && (
        <ul className="model-list" aria-label="Models in the store">
          {models.map((model) => (
            <li key={model.ref} className="model-row">
              <div className="model-row-text">
                <strong>{model.ref}</strong>
                <span className="muted small">
                  {[formatBytes(model.size), model.architecture, model.context_length ? `context ${model.context_length}` : null, originText(model.origin_kind)].filter(Boolean).join(" · ")}
                </span>
                {!model.complete && <span className="small danger-text">Its file is missing from the store. Remove it and download it again.</span>}
              </div>
              <button type="button" className="secondary-button" onClick={() => setPendingRemoval(model)} aria-label={`Remove ${model.ref}`}>
                Remove
              </button>
            </li>
          ))}
        </ul>
      )}
      {unreadable.length > 0 && (
        <p className="small warning-inline">
          {unreadable.length} model record{unreadable.length === 1 ? "" : "s"} in the store could not be read: {unreadable.map((row) => row.manifest).join(", ")}.
        </p>
      )}

      <form className="model-pull-form" onSubmit={start} aria-label="Download a model">
        <label className="field">
          <span>Download from Hugging Face</span>
          <input
            type="text"
            autoComplete="off"
            autoCapitalize="none"
            spellCheck={false}
            placeholder="hf.co/owner/repository:Q4_K_M"
            aria-describedby={`${id}-hint`}
            value={source}
            onChange={(event) => setSource(event.target.value)}
          />
        </label>
        <p id={`${id}-hint`} className="muted small">
          The repository must hold GGUF files. After the colon, give a file name or a quantization label when it holds more than one. The file is
          checked against the checksum Hugging Face publishes before it can be used. This is the only time Mucaro contacts Hugging Face.
        </p>
        <div className="inline-form">
          <label className="field grow">
            <span>Name in the store (optional)</span>
            <input type="text" autoComplete="off" autoCapitalize="none" spellCheck={false} value={name} onChange={(event) => setName(event.target.value)} />
          </label>
          <button type="submit" className="primary-button" disabled={!source.trim() || busy || running || !online}>
            Download
          </button>
        </div>
        <label className="switch">
          <input type="checkbox" checked={replace} onChange={(event) => setReplace(event.target.checked)} />
          <span>Replace a model that already has this name</span>
        </label>
        {!online && <p className="small warning-inline">This device is offline. A download needs a network connection.</p>}
      </form>

      {error && (
        <p className="error-text" role="alert" data-testid="model-store-error">
          {pullErrorText(error)}
        </p>
      )}

      {pull && (
        <div className="model-pull" data-testid="model-pull" data-state={pull.state}>
          <p className="small model-pull-title">
            <strong>{pull.filename || pull.source}</strong>
            {pull.repo && pull.filename ? <span className="muted"> from {pull.repo}</span> : null}
          </p>
          {running && (
            <progress className="model-pull-bar" max={100} value={percent ?? undefined} aria-label="Download progress">
              {percent === null ? "" : `${percent}%`}
            </progress>
          )}
          <p className={`small ${pull.state === "FAILED" ? "danger-text" : ""}`} role="status" data-testid="model-pull-status">
            {running && percent !== null ? `${percent}% · ` : ""}
            {pullStateText(pull)}
          </p>
          {lostTrack && running && <p className="small warning-inline">Mucaro's local service stopped answering, so this progress may be out of date.</p>}
          <div className="button-row">
            {running ? (
              <button type="button" className="secondary-button" onClick={cancel} disabled={busy}>
                Cancel download
              </button>
            ) : (
              <button type="button" className="secondary-button" onClick={() => setPull(null)}>
                Dismiss
              </button>
            )}
          </div>
        </div>
      )}

      {partials.length > 0 && !running && (
        <div className="model-partials" data-testid="model-partials">
          <p className="small muted">
            {partials.length} unfinished download{partials.length === 1 ? "" : "s"} kept on disk ({formatBytes(partialBytes)}):{" "}
            {partials.map((row) => row.filename || row.repo || "unknown file").join(", ")}. Start the same download again to continue it.
          </p>
          <button type="button" className="secondary-button" onClick={() => setConfirmDiscard(true)}>
            Delete partial downloads
          </button>
        </div>
      )}

      {pendingRemoval && (
        <ConfirmSheet title="Remove this model?" confirmLabel="Remove permanently" onConfirm={() => remove(pendingRemoval.ref)} onClose={() => setPendingRemoval(null)}>
          <p>
            “{pendingRemoval.ref}” ({formatBytes(pendingRemoval.size)}) will be deleted from this device. Chats that use it will say the model is not in the store
            until you download it again.
          </p>
        </ConfirmSheet>
      )}
      {confirmDiscard && (
        <ConfirmSheet title="Delete partial downloads?" confirmLabel="Delete" onConfirm={discard} onClose={() => setConfirmDiscard(false)}>
          <p>{formatBytes(partialBytes)} of unfinished downloads will be deleted. A download started again later begins from zero.</p>
        </ConfirmSheet>
      )}
    </fieldset>
  );
}
