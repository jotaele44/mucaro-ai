import React, { useState } from "react";
import { api } from "../api.js";

export function Inicio({ composer, recent, onResume, onNavigate, onPendingChange }) {
  const [file, setFile] = useState(null);
  const [removed, setRemoved] = useState(null);
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState("");
  const [error, setError] = useState("");
  function select(next) {
    setFile(next);
    setRemoved(null);
    setError("");
    setStatus("");
    onPendingChange(Boolean(next));
  }
  async function ingest() {
    if (!file || busy) return;
    setBusy(true);
    setError("");
    try {
      const result = await api.ingest(file);
      setStatus(`${file.name} · ${result.chunks_added} fragmentos añadidos a Fuentes.`);
      setFile(null);
      onPendingChange(false);
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }
  return (
    <section className="inicio-desk" lang="es" aria-label="Inicio">
      <div className="inicio-identity">
        <img src="/favicon.png" width="176" height="176" alt="Múcaro de Puerto Rico" />
        <div><h1>Múcaro</h1><p>Tu compañero de escritorio</p></div>
      </div>
      <div className="inicio-panel">
        <h2>¿En qué trabajamos?</h2>
        {composer}
        <label className="secondary-button file-button">Elegir archivo local
          <input className="sr-only" type="file" disabled={busy} onChange={e => {
            const next = e.target.files?.[0];
            if (next) select(next);
            e.target.value = "";
          }} />
        </label>
        {file && <div className="inicio-selection"><strong>{file.name}</strong>
          <button type="button" disabled={busy} onClick={ingest}>{busy ? "Importando…" : "Importar a Fuentes"}</button>
          <button type="button" disabled={busy} onClick={() => { select(null); setRemoved(file); }}>Quitar selección</button>
        </div>}
        {removed && <button type="button" onClick={() => select(removed)}>Deshacer · {removed.name}</button>}
        <p role="status">{status}</p>
        {error && <p role="alert">{error}</p>}
        <nav aria-label="Herramientas locales">
          {[["sources", "Fuentes"], ["gis", "GIS"], ["ocr", "OCR"], ["provenance", "Procedencia"], ["artifacts", "Artefactos"]].map(([id, label]) =>
            <button key={id} onClick={() => onNavigate(id)}>{label}</button>)}
        </nav>
        {recent && <button className="inicio-resume" onClick={() => onResume(recent.conversation_id)}>Continuar · {recent.title}</button>}
      </div>
    </section>
  );
}
