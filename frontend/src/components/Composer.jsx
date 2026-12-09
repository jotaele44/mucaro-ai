import React, { useEffect, useRef, useState } from "react";
import { dataUrlOf } from "../api.js";

const MODE_LABEL = { plan: "Plan", ask: "Ask first", auto: "Auto (local read-only)" };

// Touch keyboards have no Shift+Enter, so on a coarse pointer Return adds a line and the Send button submits;
// otherwise a stray Return would send a half-typed prompt and multi-line prompts would be impossible.
const touchKeyboard = () => typeof window !== "undefined" && window.matchMedia?.("(pointer: coarse)").matches === true;

// Message composer (F05/F06): empty send disabled, Enter sends on a hardware keyboard (Shift+Enter for a new line,
// Cmd/Ctrl+Enter always sends), IME composition never submits, and the draft survives sheets and reloads per conversation.
function QueuedItem({ run, onCancel, onEdit }) {
  const [editing, setEditing] = useState(false);
  const [value, setValue] = useState(run.prompt_preview);
  const [error, setError] = useState(null);
  if (editing) {
    return (
      <li>
        <form
          className="inline-form grow"
          onSubmit={async (event) => {
            event.preventDefault();
            try {
              await onEdit(run, value.trim());
              setEditing(false);
            } catch (err) {
              setError(`${err.status}: ${err.message}`);
            }
          }}
        >
          <label className="field grow">
            <span className="sr-only">Edit queued message</span>
            <input value={value} onChange={(event) => setValue(event.target.value)} />
          </label>
          <button type="submit" className="secondary-button" disabled={!value.trim()}>Save</button>
          <button type="button" className="ghost-button" onClick={() => setEditing(false)}>Cancel edit</button>
        </form>
        {error && <p className="error-text small" role="alert">{error}</p>}
      </li>
    );
  }
  return (
    <li>
      <span className="grow">
        <span className="muted small">Queued:</span> {run.prompt_preview}
      </span>
      <button type="button" className="ghost-button" onClick={() => setEditing(true)} aria-label={`Edit queued message ${run.prompt_preview}`}>
        Edit
      </button>
      <button type="button" className="ghost-button" onClick={() => onCancel(run.run_id)} aria-label={`Cancel queued message ${run.prompt_preview}`}>
        Cancel
      </button>
    </li>
  );
}

// What the service accepts as an attachment; it checks the bytes itself, so this only guides the file picker.
const ATTACH_ACCEPT = "image/png,image/jpeg,image/gif,image/webp,application/pdf,.txt,.md,.csv,.json,.html,.docx,.eml,.py,.js,.ts,.jsx,.tsx,.css,.sql,.yaml,.yml,.toml,.xml,.sh,.log";
const MAX_FILES = 10;
const MAX_FILE_BYTES = 20 * 1024 * 1024;
const MAX_IMAGE_BYTES = 7 * 1024 * 1024;

function fileSize(bytes) {
  return bytes >= 1024 * 1024 ? `${(bytes / (1024 * 1024)).toFixed(1)} MB` : `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

/** A file waiting to be sent: a small picture for images, a name and size for everything else. */
function PendingFile({ file, onRemove }) {
  const [preview, setPreview] = useState(null);
  useEffect(() => {
    if (!file.type.startsWith("image/")) return undefined;
    let gone = false;
    // A data URL, not a blob: URL, because the page's content policy allows images only from itself and data:.
    dataUrlOf(file).then((url) => !gone && setPreview(url)).catch(() => {});
    return () => {
      gone = true;
    };
  }, [file]);
  return (
    <li className="attachment-chip">
      {preview ? <img src={preview} alt="" className="attachment-thumb" /> : <span className="attachment-kind" aria-hidden="true">{(file.name.split(".").pop() || "file").slice(0, 4)}</span>}
      <span className="attachment-name">{file.name}</span>
      <span className="muted small">{fileSize(file.size)}</span>
      <button type="button" className="icon-button" onClick={onRemove} aria-label={`Remove ${file.name}`}>
        ×
      </button>
    </li>
  );
}

export function Composer({ conversationId, modes, mode, onModeChange, onSend, onStop, activeRun, queued, onCancelQueued, onEditQueued, disabled }) {
  const storageKey = `mucaro.draft.${conversationId || "new"}`;
  const [text, setText] = useState(() => {
    try {
      return window.localStorage.getItem(storageKey) || "";
    } catch {
      return "";
    }
  });
  const [menuOpen, setMenuOpen] = useState(false);
  const [sending, setSending] = useState(false);
  const [files, setFiles] = useState([]);
  const [fileNote, setFileNote] = useState(null);
  const area = useRef(null);
  const picker = useRef(null);

  // Files belong to the message being written in this conversation, not to the next one opened.
  useEffect(() => {
    setFiles([]);
    setFileNote(null);
  }, [storageKey]);

  function addFiles(list) {
    const incoming = Array.from(list || []);
    if (!incoming.length) return;
    const refused = [];
    const accepted = [];
    for (const file of incoming) {
      const limit = file.type.startsWith("image/") ? MAX_IMAGE_BYTES : MAX_FILE_BYTES;
      if (file.size === 0) refused.push(`${file.name} is empty`);
      else if (file.size > limit) refused.push(`${file.name} is larger than ${fileSize(limit)}`);
      else accepted.push(file);
    }
    setFiles((current) => {
      const merged = [...current, ...accepted];
      if (merged.length > MAX_FILES) refused.push(`a message can carry up to ${MAX_FILES} files`);
      setFileNote(refused.length ? `Not attached: ${refused.join("; ")}.` : null);
      return merged.slice(0, MAX_FILES);
    });
  }

  useEffect(() => {
    try {
      setText(window.localStorage.getItem(storageKey) || "");
    } catch {
      setText("");
    }
  }, [storageKey]);

  useEffect(() => {
    try {
      if (text) window.localStorage.setItem(storageKey, text);
      else window.localStorage.removeItem(storageKey);
    } catch {
      /* ignore storage failures */
    }
  }, [storageKey, text]);

  useEffect(() => {
    const node = area.current;
    if (!node) return;
    node.style.height = "auto";
    node.style.height = `${Math.min(node.scrollHeight, 240)}px`;
  }, [text]);

  async function send() {
    // A message needs words; with only files attached, say so plainly for the reader of the transcript.
    const prompt = text.trim() || (files.length ? `See the attached file${files.length === 1 ? "" : "s"}.` : "");
    if (!prompt || sending || disabled) return;
    setSending(true);
    try {
      await onSend(prompt, files);
      setText("");
      setFiles([]);
      setFileNote(null);
    } finally {
      setSending(false);
      area.current?.focus();
    }
  }

  function onKeyDown(event) {
    if (event.key !== "Enter" || event.nativeEvent.isComposing || event.keyCode === 229) return;
    if (event.metaKey || event.ctrlKey) {
      event.preventDefault();
      send();
      return;
    }
    if (event.shiftKey || touchKeyboard()) return; // the browser inserts the newline
    event.preventDefault();
    send();
  }

  const touch = touchKeyboard();
  const empty = !text.trim() && !files.length;
  return (
    <div className="composer">
      {queued.length > 0 && (
        <ul className="queue" aria-label="Queued messages">
          {queued.map((run) => (
            <QueuedItem key={run.run_id} run={run} onCancel={onCancelQueued} onEdit={onEditQueued} />
          ))}
        </ul>
      )}
      <div
        className="composer-box"
        onDragOver={(event) => {
          if (event.dataTransfer?.types?.includes("Files")) event.preventDefault();
        }}
        onDrop={(event) => {
          if (!event.dataTransfer?.files?.length) return;
          event.preventDefault();
          addFiles(event.dataTransfer.files);
        }}
      >
        {files.length > 0 && (
          <ul className="attachment-list" aria-label="Files attached to this message">
            {files.map((file, index) => (
              <PendingFile key={`${file.name}-${file.size}-${index}`} file={file} onRemove={() => setFiles((current) => current.filter((_, at) => at !== index))} />
            ))}
          </ul>
        )}
        {fileNote && <p className="error-text small" role="alert">{fileNote}</p>}
        <label htmlFor="composer-input" className="sr-only">
          Message Mucaro
        </label>
        <textarea
          id="composer-input"
          ref={area}
          rows={1}
          value={text}
          placeholder={activeRun ? "Message will be queued until the current turn finishes" : touch ? "Ask a question or type a /command…" : "Ask a question, or type /status, /fetch <url>…"}
          enterKeyHint={touch ? "enter" : "send"}
          onChange={(event) => setText(event.target.value)}
          onKeyDown={onKeyDown}
          onPaste={(event) => {
            // A pasted picture is attached; pasted text is left to the browser.
            const pasted = Array.from(event.clipboardData?.files || []);
            if (!pasted.length) return;
            event.preventDefault();
            addFiles(pasted);
          }}
          disabled={disabled}
        />
        <div className="composer-controls">
          <input
            ref={picker}
            type="file"
            multiple
            accept={ATTACH_ACCEPT}
            className="sr-only"
            tabIndex={-1}
            aria-hidden="true"
            onChange={(event) => {
              addFiles(event.target.files);
              event.target.value = ""; // the same file can be chosen again after removing it
            }}
          />
          <button type="button" className="icon-button attach-button" onClick={() => picker.current?.click()} disabled={disabled || files.length >= MAX_FILES} aria-label="Attach files">
            +
          </button>
          <div className="mode-picker">
            <button type="button" className="mode-chip" aria-haspopup="listbox" aria-expanded={menuOpen} onClick={() => setMenuOpen((open) => !open)}>
              Mode: {MODE_LABEL[mode] || mode}
            </button>
            {menuOpen && (
              <ul className="mode-menu" role="listbox" aria-label="Execution mode">
                {(modes?.modes || []).map((row) => (
                  <li key={row.mode}>
                    <button
                      type="button"
                      role="option"
                      aria-selected={row.mode === mode}
                      onClick={() => {
                        onModeChange(row.mode);
                        setMenuOpen(false);
                        area.current?.focus();
                      }}
                    >
                      <strong>{MODE_LABEL[row.mode] || row.mode}</strong>
                      <span className="muted small block">{row.description}</span>
                    </button>
                  </li>
                ))}
              </ul>
            )}
          </div>
          {activeRun && (
            <button type="button" className="secondary-button" onClick={onStop} aria-label="Stop the current turn">
              Stop
            </button>
          )}
          <button type="button" className="primary-button" onClick={send} disabled={empty || sending || disabled} aria-label={activeRun ? "Queue message" : "Send message"}>
            {activeRun ? "Queue" : "Send"}
          </button>
        </div>
      </div>
    </div>
  );
}
