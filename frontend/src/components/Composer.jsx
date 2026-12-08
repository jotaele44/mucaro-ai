import React, { useEffect, useMemo, useRef, useState } from "react";
import { activeToken, applySuggestion, directiveLabel, draftDirective, suggestionsFor } from "../composerShorthand.js";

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

export function Composer({ conversationId, modes, palette, mode, onModeChange, onSend, onStop, activeRun, queued, onCancelQueued, onEditQueued, disabled }) {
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
  const [caret, setCaret] = useState(null);
  const [highlight, setHighlight] = useState(0);
  const [dismissedAt, setDismissedAt] = useState(null);
  const area = useRef(null);
  const token = caret === null ? null : activeToken(text, caret);
  const suggestions = useMemo(() => (token && dismissedAt !== token.start ? suggestionsFor(palette, token) : []), [palette, token?.trigger, token?.query, token?.start, dismissedAt]);
  const directive = draftDirective(text);

  useEffect(() => setHighlight(0), [token?.trigger, token?.query]);

  function choose(suggestion) {
    const next = applySuggestion(text, token, suggestion);
    setText(next.text);
    setCaret(next.caret);
    requestAnimationFrame(() => {
      const node = area.current;
      if (!node) return;
      node.focus();
      node.setSelectionRange(next.caret, next.caret);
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
    const prompt = text.trim();
    if (!prompt || sending || disabled) return;
    setSending(true);
    try {
      await onSend(prompt);
      setText("");
    } finally {
      setSending(false);
      area.current?.focus();
    }
  }

  function onKeyDown(event) {
    if (suggestions.length && !event.nativeEvent.isComposing) {
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        const step = event.key === "ArrowDown" ? 1 : -1;
        setHighlight((current) => (current + step + suggestions.length) % suggestions.length);
        return;
      }
      if (event.key === "Tab" || (event.key === "Enter" && !event.shiftKey && !event.metaKey && !event.ctrlKey)) {
        event.preventDefault();
        choose(suggestions[Math.min(highlight, suggestions.length - 1)]);
        return;
      }
      if (event.key === "Escape") {
        event.preventDefault();
        setDismissedAt(token.start);
        return;
      }
    }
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
  const empty = !text.trim();
  return (
    <div className="composer">
      {queued.length > 0 && (
        <ul className="queue" aria-label="Queued messages">
          {queued.map((run) => (
            <QueuedItem key={run.run_id} run={run} onCancel={onCancelQueued} onEdit={onEditQueued} />
          ))}
        </ul>
      )}
      <div className="composer-box">
        <label htmlFor="composer-input" className="sr-only">
          Message Mucaro
        </label>
        <textarea
          id="composer-input"
          ref={area}
          rows={1}
          value={text}
          placeholder={activeRun ? "Message will be queued until the current turn finishes" : touch ? "Ask, /skill, @plugin or PLAN / RUN AUTO…" : "Ask a question · / for commands and skills · @ for plugins · PLAN, RUN AUTO, MAX on their own line"}
          enterKeyHint={touch ? "enter" : "send"}
          onChange={(event) => {
            setText(event.target.value);
            setCaret(event.target.selectionStart);
          }}
          onSelect={(event) => setCaret(event.target.selectionStart)}
          onBlur={() => setCaret(null)}
          onKeyDown={onKeyDown}
          disabled={disabled}
          role="combobox"
          aria-autocomplete="list"
          aria-expanded={suggestions.length > 0}
          aria-controls="composer-suggestions"
          aria-activedescendant={suggestions.length ? `composer-suggestion-${highlight}` : undefined}
        />
        {suggestions.length > 0 && (
          <ul id="composer-suggestions" className="composer-suggestions" role="listbox" aria-label={token.trigger === "@" ? "Plugins" : "Commands and skills"}>
            {suggestions.map((row, index) => (
              <li
                key={`${row.kind}:${row.value}`}
                id={`composer-suggestion-${index}`}
                role="option"
                aria-selected={index === highlight}
                className={index === highlight ? "active" : undefined}
                onMouseDown={(event) => {
                  event.preventDefault(); // keep the caret in the textarea
                  choose(row);
                }}
                onMouseEnter={() => setHighlight(index)}
              >
                <code>{row.value}</code>
                <span className="suggestion-kind">{row.kind}</span>
                {row.detail && <span className="muted small block">{row.detail}</span>}
              </li>
            ))}
          </ul>
        )}
        {directive && (
          <p className={directive.error ? "directive-chip error-text small" : "directive-chip small"} role="status">
            {directiveLabel(directive, mode)}
          </p>
        )}
        <div className="composer-controls">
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
