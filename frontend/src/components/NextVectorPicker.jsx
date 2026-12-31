import React, { useEffect, useMemo, useRef, useState } from "react";
import { copyFailureMessage, copyText } from "../clipboard.js";
import { vectorChoices } from "../nextVectorOptions.js";

const newKey = () =>
  typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
    ? crypto.randomUUID()
    : `${Date.now()}-${Math.random().toString(16).slice(2)}`;

/**
 * One-tap next steps under a finished reply: the vector the model wrote is the main button and its predicted
 * alternatives sit beside it. A tap sends that one step, ask-first; nothing is sent without a tap.
 *
 * `proposal` is the finished run's `next_vector` event, if it produced one. A flagged proposal takes a second,
 * separate tap, after its reason and exact text are on screen. The parent gives each finished run its own key.
 */
export function NextVectorPicker({ request, proposal = null, onStart, announce, disabled = false }) {
  const { primary, predicted, more, proposed } = useMemo(() => vectorChoices(request, proposal), [request, proposal]);
  const [sending, setSending] = useState(null);
  const [review, setReview] = useState(null);
  const [error, setError] = useState(null);
  const [copied, setCopied] = useState(false);
  const submitting = useRef(false);
  const pendingRetry = useRef(null);
  const copiedTimer = useRef(null);
  useEffect(() => () => clearTimeout(copiedTimer.current), []);

  if (!primary) return null;
  const blocked = Boolean(sending) || disabled;

  async function start(choice) {
    if (submitting.current || disabled) return;
    submitting.current = true; // set at once: a second click in the same task must not send again
    setSending(choice.id);
    setError(null);
    // A retry of the same choice after a lost reply keeps its key, so the service returns the first run.
    if (pendingRetry.current?.id !== choice.id) pendingRetry.current = { id: choice.id, key: newKey() };
    try {
      await onStart(choice, pendingRetry.current.key);
    } catch (err) {
      setError(err?.message || "The next step could not be started.");
    } finally {
      submitting.current = false;
      setSending(null);
    }
  }

  function tap(choice) {
    if (choice.ref && proposed.needsReview) setReview(choice);
    else start(choice);
  }

  async function copyVector() {
    const result = await copyText(proposed.text);
    announce?.(result.ok ? "Vector copied to clipboard." : copyFailureMessage(result));
    if (!result.ok) return;
    setCopied(true);
    clearTimeout(copiedTimer.current);
    copiedTimer.current = setTimeout(() => setCopied(false), 1500);
  }

  const chip = (choice) => (
    <button key={choice.id} type="button" className="next-vector-chip" disabled={blocked} onClick={() => tap(choice)}>
      {sending === choice.id ? "Starting…" : choice.label}
    </button>
  );

  return (
    <section className="next-vector-picker" aria-label="Suggested next steps">
      <button type="button" className="primary-button next-vector-run" disabled={blocked || review?.id === primary.id} onClick={() => tap(primary)}>
        <span>{sending === primary.id ? "Starting…" : proposed ? "Run next vector" : "Continue"}</span>
        <span className="next-vector-label">{primary.label}</span>
      </button>
      {review && (
        <div className="notice next-vector-review" role="alert">
          <p>
            Read this vector before running it{proposed.reviewReasons.length > 0 && `: ${proposed.reviewReasons.join("; ")}`}.
          </p>
          <pre className="next-vector-prompt" tabIndex={0} aria-label="Exact prompt that will be sent">{review.prompt}</pre>
          <div className="next-vector-chips">
            <button type="button" className="primary-button" disabled={blocked} onClick={() => start(review)}>Run it anyway</button>
            <button type="button" className="ghost-button" disabled={blocked} onClick={() => setReview(null)}>Cancel</button>
          </div>
        </div>
      )}
      <div className="next-vector-chips" role="group" aria-label="Other next steps">{predicted.map(chip)}</div>
      <details className="next-vector-more">
        <summary>More options</summary>
        {more.length > 0 && <div className="next-vector-chips">{more.map(chip)}</div>}
        {proposed && (
          <p className="muted small">
            The model wrote this vector at the end of its answer{proposed.author ? ` (${proposed.author})` : ""}. It is a proposal, not an
            authorization: actions still ask first.
            {proposed.readNetwork && " This run read web content, so the vector reflects the model's reading of it."}
            {proposed.gateSummary && ` Gates as the model states them, not verified: ${proposed.gateSummary}.`}
          </p>
        )}
        {proposed && (
          <button type="button" className="ghost-button" onClick={copyVector}>{copied ? "Vector copied" : "Copy vector"}</button>
        )}
        {[primary, ...predicted, ...more].map((choice) => (
          <details key={choice.id} className="next-vector-exact">
            <summary>Exact prompt: {choice.label}</summary>
            <pre className="next-vector-prompt" tabIndex={0}>{choice.prompt}</pre>
          </details>
        ))}
      </details>
      {error && <p className="error-text small" role="alert">{error}</p>}
    </section>
  );
}
