import React, { useEffect, useState } from "react";
import { api } from "../api.js";

const STATUS_TEXT = {
  SPEECH_SERVER_NOT_SET: "Not set up: no speech-to-text server.",
  SPEECH_REMOTE_NOT_ALLOWED: "The server is on another computer and is not allowed yet.",
  LIVE_MODE_DISABLED: "The server is on another computer, and live mode is off on this Mucaro service (MUCARO_AI_LIVE_MODE=1).",
};

/**
 * Voice input settings (Phase 3b): an OpenAI-compatible /audio/transcriptions server, such as a local Whisper server.
 * The API key is write-only: the page learns only whether one is saved. A server on another computer receives the
 * recordings, so it needs the same explicit consent as a remote model.
 */
export function VoiceSettings({ announce }) {
  const [saved, setSaved] = useState(null);
  const [status, setStatus] = useState(null);
  const [baseUrl, setBaseUrl] = useState("");
  const [model, setModel] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [allowRemote, setAllowRemote] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);

  function apply(settings) {
    const speech = settings?.speech || {};
    setSaved(speech);
    setBaseUrl(speech.base_url || "");
    setModel(speech.model || "");
    setAllowRemote(speech.allow_remote === true);
  }

  useEffect(() => {
    let alive = true;
    Promise.all([api.models(), api.speech()])
      .then(([models, speech]) => {
        if (!alive) return;
        apply(models.settings);
        setStatus(speech);
      })
      .catch((err) => alive && setError(err));
    return () => {
      alive = false;
    };
  }, []);

  async function save(update) {
    setBusy(true);
    setError(null);
    try {
      const result = await api.saveModelSettings({ speech: update });
      apply(result.settings);
      setApiKey("");
      setStatus(await api.speech());
      announce?.("Voice input settings saved.");
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  }

  return (
    <fieldset className="panel" aria-describedby="voice-help">
      <legend>Voice input</legend>
      <p id="voice-help" className="muted small">
        The microphone button in the message box sends your recording to a speech-to-text server and puts the text in the box for you to
        check before sending. Use any server with an OpenAI-compatible <code>/audio/transcriptions</code> endpoint, such as a local Whisper
        server. Recordings are not stored. Browsers allow the microphone only on localhost or an https address.
      </p>
      {status && (
        <p className="small" data-testid="voice-status">
          {status.ready ? `Ready (${status.locality === "remote" ? "server on another computer" : "server on this computer"}).` : STATUS_TEXT[status.reason] || status.reason}
        </p>
      )}
      {error && <p className="error-text small" role="alert">{error.status}: {error.message}</p>}
      <form
        className="voice-form"
        onSubmit={(event) => {
          event.preventDefault();
          const update = { base_url: baseUrl.trim(), model: model.trim(), allow_remote: allowRemote };
          if (apiKey.trim()) update.api_key = apiKey.trim();
          save(update);
        }}
      >
        <label className="field">
          <span>Server address</span>
          <input type="url" inputMode="url" autoComplete="off" placeholder="http://127.0.0.1:8080/v1" value={baseUrl} onChange={(event) => setBaseUrl(event.target.value)} />
        </label>
        <label className="field">
          <span>Model</span>
          <input autoComplete="off" placeholder="whisper-1" value={model} onChange={(event) => setModel(event.target.value)} />
        </label>
        <label className="field">
          <span>API key {saved?.api_key_configured ? "(one is saved; leave empty to keep it)" : "(optional)"}</span>
          <input type="password" autoComplete="off" value={apiKey} onChange={(event) => setApiKey(event.target.value)} />
        </label>
        <label className="switch">
          <input type="checkbox" checked={allowRemote} onChange={(event) => setAllowRemote(event.target.checked)} />
          <span>Allow a server on another computer. Your recordings are sent to it.</span>
        </label>
        <div className="inline-form">
          <button type="submit" className="secondary-button" disabled={busy}>
            Save voice input
          </button>
          {saved?.api_key_configured && (
            <button type="button" className="ghost-button" disabled={busy} onClick={() => save({ api_key: "" })}>
              Remove saved key
            </button>
          )}
        </div>
      </form>
    </fieldset>
  );
}
