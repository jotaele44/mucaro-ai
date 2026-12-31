import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, streamRunEvents } from "../api.js";
import { copyFailureMessage, copyText } from "../clipboard.js";
import { ACTIVE_STATES, deriveRun, queueAwaitingStart, queueRecheckDelay, transcriptText } from "../feed.js";
import { Composer } from "./Composer.jsx";
import { ConfirmSheet } from "./ConfirmSheet.jsx";
import { EvidencePanel } from "./EvidencePanel.jsx";
import { ExecutionEntryCard } from "./ExecutionEntryCard.jsx";
import { NextVectorPicker } from "./NextVectorPicker.jsx";
import { EditableMessage } from "./MessageActions.jsx";
import { ModelSetup, modelLabel, modelOf } from "./ModelSetup.jsx";
import { RepoSetup, repoLabel } from "./RepoSetup.jsx";
import { RunBlock } from "./RunBlock.jsx";
import { Sheet } from "./Sheet.jsx";
import { isDeviceOnline } from "../online.js";
import { chatMood } from "../companionPerch.js";
import { responseWorking } from "../companion/response-work.mjs";

// A stream route that keeps failing is retried with backoff, then paused until the user (or a reconnect) resumes it.
const MAX_STREAM_RETRIES = 10;
const RESULT_MOOD_MS = 2200;
const bump = (map, key) => map.set(key, (map.get(key) || 0) + 1);

function ConversationMenu({ conversation, onRename, onDelete, announce }) {
  const [open, setOpen] = useState(false);
  const [dialog, setDialog] = useState(null);
  const [title, setTitle] = useState(conversation?.title || "");
  const [renaming, setRenaming] = useState(false);
  const [renameError, setRenameError] = useState(null);

  async function submitRename(event) {
    event.preventDefault();
    const next = title.trim();
    if (!next || renaming) return;
    setRenaming(true);
    setRenameError(null);
    try {
      await onRename(next);
      setDialog(null);
    } catch (err) {
      setRenameError(`${err?.status || "ERROR"}: ${err?.message || "The conversation could not be renamed."}`);
    } finally {
      setRenaming(false);
    }
  }

  async function copyTranscript() {
    setOpen(false);
    const result = await copyText(transcriptText(conversation?.turns || []));
    announce(result.ok ? "Transcript copied." : copyFailureMessage(result));
  }

  return (
    <div className="menu-wrap">
      <button type="button" className="icon-button" aria-haspopup="menu" aria-expanded={open} aria-label="Conversation menu" onClick={() => setOpen((value) => !value)}>
        ⋯
      </button>
      {open && (
        <ul className="menu" role="menu">
          <li role="none"><button role="menuitem" type="button" onClick={() => { setOpen(false); setTitle(conversation?.title || ""); setRenameError(null); setDialog("rename"); }}>Rename</button></li>
          <li role="none"><button role="menuitem" type="button" onClick={copyTranscript}>Copy transcript</button></li>
          <li role="none"><button role="menuitem" type="button" className="danger-text" onClick={() => { setOpen(false); setDialog("delete"); }}>Delete…</button></li>
        </ul>
      )}
      {dialog === "rename" && (
        <Sheet title="Rename conversation" onClose={() => setDialog(null)} side="center">
          <form onSubmit={submitRename}>
            <label className="field">
              <span>Title</span>
              <input data-autofocus value={title} onChange={(event) => setTitle(event.target.value)} maxLength={120} />
            </label>
            {renameError && (
              <p className="error-text" role="alert">
                {renameError}
              </p>
            )}
            <div className="button-row">
              <button type="button" className="secondary-button" onClick={() => setDialog(null)}>Cancel</button>
              <button type="submit" className="primary-button" disabled={!title.trim() || renaming}>{renaming ? "Saving…" : "Save"}</button>
            </div>
          </form>
        </Sheet>
      )}
      {dialog === "delete" && (
        <ConfirmSheet title="Delete conversation?" confirmLabel="Delete permanently" onConfirm={onDelete} onClose={() => setDialog(null)}>
          <p>This permanently deletes the conversation and its transcript from the computer that runs Mucaro. Sources, memory and receipts are kept. There is no archive or undo.</p>
        </ConfirmSheet>
      )}
    </div>
  );
}

export function ChatView({ reconnect = 0, conversationId, onConversationCreated, onConversationsChanged, onOpenAgent, announce, modes, defaultOptions, onDefaultModelChange, onOpenMemory, onCompanionMood }) {
  const [conversation, setConversation] = useState(null);
  // The model for a chat that has not started yet; it becomes the conversation's model on the first message.
  const [draftModel, setDraftModel] = useState(() => modelOf(defaultOptions));
  const [modelOpen, setModelOpen] = useState(false);
  // The repository for a chat that has not started yet; it is bound when the first message creates the chat.
  const [draftRepo, setDraftRepo] = useState(null);
  const [repoOpen, setRepoOpen] = useState(false);
  const [runs, setRuns] = useState(new Map());
  const [summaries, setSummaries] = useState([]);
  const [mode, setMode] = useState("ask");
  const [error, setError] = useState(null);
  const [loading, setLoading] = useState(false);
  const [citation, setCitation] = useState(null);
  const [paused, setPaused] = useState(false);
  const [entryContext, setEntryContext] = useState(null);
  const [locale, setLocale] = useState(() => (typeof navigator !== "undefined" ? navigator.language || "en" : "en"));
  const streams = useRef(new Map());
  const failures = useRef(new Map()); // runId -> consecutive stream failures
  const retryTimers = useRef(new Map());
  const queueCheck = useRef({ timer: null, attempt: 0 }); // re-reads while a queued message waits to be started
  const handledReconnect = useRef(reconnect);
  const caughtUp = useRef(new Set());
  const refreshRef = useRef(null);
  const feedRef = useRef(null);
  const stick = useRef(true);

  // Drops every open stream and pending retry. A page that was suspended keeps stream objects that are dead
  // but still registered, which would block a re-follow.
  const resetStreams = useCallback(() => {
    for (const controller of streams.current.values()) controller.abort();
    streams.current.clear();
    for (const timer of retryTimers.current.values()) clearTimeout(timer);
    retryTimers.current.clear();
    clearTimeout(queueCheck.current.timer);
    queueCheck.current = { timer: null, attempt: 0 };
    failures.current.clear();
    setPaused(false);
  }, []);

  const loadRun = useCallback(async (runId) => {
    const payload = await api.runEvents(runId);
    setRuns((previous) => new Map(previous).set(runId, { run: payload.run, events: payload.events }));
    return payload.run;
  }, []);

  const follow = useCallback(
    (runId, after) => {
      if (streams.current.has(runId)) return;
      const controller = new AbortController();
      streams.current.set(runId, controller);
      streamRunEvents(
        runId,
        after,
        (event) => {
          failures.current.delete(runId); // data is flowing, so the stream route works
          setRuns((previous) => {
            const entry = previous.get(runId);
            if (!entry || entry.events.some((row) => row.seq === event.seq)) return previous;
            return new Map(previous).set(runId, { run: entry.run, events: [...entry.events, event] });
          });
          if (["approval_request", "question", "final", "interrupted", "error", "paused", "resumed"].includes(event.type)) {
            loadRun(runId).catch(() => {});
          }
        },
        controller.signal,
      )
        .then((closing) => {
          if (!closing) bump(failures.current, runId); // the server closed the stream without an end event
        })
        .catch(() => {
          if (!controller.signal.aborted) bump(failures.current, runId);
        })
        .finally(() => {
          if (streams.current.get(runId) === controller) streams.current.delete(runId);
          if (controller.signal.aborted) return;
          const failed = failures.current.get(runId) || 0;
          if (!failed) {
            refreshRef.current?.().catch(() => {}); // a normal end: load the final state at once
          } else if (failed >= MAX_STREAM_RETRIES) {
            setPaused(true);
          } else {
            // Exponential backoff with jitter, so a stream route that keeps failing is not hammered.
            const delay = Math.min(30000, 500 * 2 ** (failed - 1)) * (0.75 + Math.random() * 0.5);
            clearTimeout(retryTimers.current.get(runId));
            retryTimers.current.set(
              runId,
              setTimeout(() => {
                retryTimers.current.delete(runId);
                refreshRef.current?.().catch(() => {});
              }, delay),
            );
          }
        });
    },
    [loadRun],
  );

  const refresh = useCallback(async () => {
    if (!conversationId) return;
    const [conv, runList, entryPayload] = await Promise.all([
      api.conversation(conversationId),
      api.conversationRuns(conversationId),
      api.executionEntry(conversationId).catch(() => ({ status: "EXECUTION_ENTRY_UNAVAILABLE", entry: null, decision: null, run: null })),
    ]);
    setConversation(conv);
    setSummaries(runList.runs);
    setEntryContext(entryPayload);
    const started = runList.runs.filter((row) => row.state !== "QUEUED" && row.state !== "CANCELLED");
    const loaded = await Promise.all(started.map((row) => api.runEvents(row.run_id)));
    setRuns(new Map(loaded.map((payload) => [payload.run.run_id, { run: payload.run, events: payload.events }])));
    for (const payload of loaded) {
      const finished = payload.events.some((event) => ["final", "cancelled", "interrupted"].includes(event.type));
      // Active runs are followed live; a terminal run missing its closing event is caught up once.
      const catchUp = !finished && !caughtUp.current.has(payload.run.run_id);
      if (catchUp) caughtUp.current.add(payload.run.run_id);
      if (ACTIVE_STATES.has(payload.run.state) || catchUp) {
        const lastSeq = payload.events.length ? payload.events[payload.events.length - 1].seq : 0;
        follow(payload.run.run_id, lastSeq);
      }
    }
    // The run before a queued message has ended and the service has not started the message yet: read again
    // shortly, or the chat would sit on the finished run with nothing left to tell it the next one began.
    clearTimeout(queueCheck.current.timer);
    const delay = queueAwaitingStart(runList.runs) ? queueRecheckDelay(queueCheck.current.attempt) : null;
    if (delay == null) {
      queueCheck.current = { timer: null, attempt: 0 };
    } else {
      queueCheck.current = {
        attempt: queueCheck.current.attempt + 1,
        timer: setTimeout(() => refreshRef.current?.().catch(() => {}), delay),
      };
    }
    onConversationsChanged();
  }, [conversationId, follow, onConversationsChanged]);
  refreshRef.current = refresh;

  useEffect(() => {
    resetStreams();
    setRuns(new Map());
    setSummaries([]);
    setConversation(null);
    setEntryContext(null);
    setError(null);
    setModelOpen(false);
    setRepoOpen(false);
    if (!conversationId) return;
    setLoading(true);
    refresh()
      .catch((err) => setError(err))
      .finally(() => setLoading(false));
    return () => resetStreams();
  }, [conversationId, refresh, resetStreams]);

  useEffect(() => {
    const onLanguage = () => setLocale(navigator.language || "en");
    window.addEventListener("languagechange", onLanguage);
    return () => window.removeEventListener("languagechange", onLanguage);
  }, []);

  // The app asks for this after the page was away, regained its network, or the service came back.
  useEffect(() => {
    if (reconnect === handledReconnect.current) return;
    handledReconnect.current = reconnect;
    resetStreams();
    if (conversationId) refreshRef.current?.().catch(() => {});
  }, [reconnect, conversationId, resetStreams]);

  function resume() {
    resetStreams();
    refreshRef.current?.().catch((err) => setError(err));
  }

  const views = useMemo(
    () =>
      [...runs.values()]
        .map((entry) => deriveRun(entry.run, entry.events))
        .sort((a, b) => (a.createdAt < b.createdAt ? -1 : 1)),
    [runs],
  );
  // A chat started before models were chosen per chat follows the Settings default.
  const chatModel = conversationId ? modelOf(conversation?.model || defaultOptions) : draftModel;
  const legacyTurns = (conversation?.turns || []).filter((turn) => !turn.work_run_id);
  const messageEdits = conversation?.message_edits || {};
  const activeRun = views.find((view) => ["RUNNING", "AWAITING_APPROVAL", "AWAITING_INPUT"].includes(view.state));
  const queued = summaries.filter((row) => row.state === "QUEUED");
  const lastStatus = activeRun ? activeRun.state : views.length ? views[views.length - 1].state : null;

  useEffect(() => {
    const node = feedRef.current;
    if (node && stick.current) node.scrollTop = node.scrollHeight;
  }, [views, legacyTurns.length]);

  useEffect(() => {
    if (lastStatus === "AWAITING_APPROVAL") announce("Waiting for your approval.");
    else if (lastStatus === "AWAITING_INPUT") announce("Mucaro has a question for you.");
    else if (lastStatus === "COMPLETED") announce("Answer complete.");
    else if (lastStatus === "FAILED") announce("The turn failed.");
  }, [lastStatus, announce]);

  // Mucarito shows what the service confirms: typing only while a run is live, then the result for a moment.
  const working = responseWorking(runs.get(activeRun?.runId), conversationId, { paused, error });
  const [ended, setEnded] = useState(null);
  const lastRun = useRef(null);
  const activeRunId = activeRun?.runId;
  useEffect(() => {
    const before = lastRun.current;
    lastRun.current = { conversationId, runId: activeRunId };
    if (!before?.runId || activeRunId || before.conversationId !== conversationId) return;
    const state = views.find((view) => view.runId === before.runId)?.state;
    if (state === "COMPLETED" || state === "FAILED") setEnded({ conversationId, mood: state === "COMPLETED" ? "joy" : "failed" });
  }, [activeRunId, conversationId, views]);
  useEffect(() => {
    if (!ended) return undefined;
    const timer = window.setTimeout(() => setEnded(null), RESULT_MOOD_MS);
    return () => window.clearTimeout(timer);
  }, [ended]);
  const mood = chatMood({
    error, working, runState: activeRun?.state, waiting: loading || queued.length > 0,
    ended: ended?.conversationId === conversationId ? ended.mood : null,
  });
  useEffect(() => {
    onCompanionMood?.(mood);
  }, [mood, onCompanionMood]);

  function onScroll() {
    const node = feedRef.current;
    if (node) stick.current = node.scrollHeight - node.scrollTop - node.clientHeight < 80;
  }

  /** Show a run that was just accepted and keep following it. */
  async function showSubmitted(id, result) {
    stick.current = true;
    if (result.run.state !== "QUEUED") {
      await loadRun(result.run.run_id);
      follow(result.run.run_id, 0);
    }
    const runList = await api.conversationRuns(id);
    setSummaries(runList.runs);
    onConversationsChanged(); // the thread list shows this conversation as working at once
  }

  /** One tap on a suggested next step. A proposed vector goes by reference; a fixed choice is an ordinary message. */
  async function startNextStep(choice, idempotencyKey) {
    // Choosing a next step is not tool approval: both paths run ask-first.
    if (!choice.ref) return send(choice.prompt, "ask", idempotencyKey);
    setError(null);
    try {
      const result = await api.startNextVector(conversationId, {
        ...choice.ref,
        idempotency_key: idempotencyKey,
        options: { ...defaultOptions, ...chatModel, system_offline: !isDeviceOnline() },
      });
      await showSubmitted(conversationId, result);
      announce("Next vector started.");
    } catch (err) {
      setError(err);
      throw err;
    }
  }

  async function send(prompt, modeOverride = null, suppliedIdempotencyKey = null, files = []) {
    setError(null);
    try {
      let id = conversationId;
      const creating = !id;
      if (creating) {
        id = (await api.createConversation(prompt.slice(0, 60), draftModel)).conversation_id;
        onDefaultModelChange?.(draftModel); // the next new chat starts from this choice
        if (draftRepo?.repo_root) {
          await api.setConversationRepo(id, draftRepo); // a refused repository stops here, before anything is sent
          setDraftRepo(null);
        }
      }
      // Files go up first; a refused file stops here, before anything is sent to a model.
      const attachmentIds = [];
      for (const file of files) attachmentIds.push((await api.uploadAttachment(id, file)).attachment.attachment_id);
      const key = suppliedIdempotencyKey || `${Date.now()}-${Math.random().toString(16).slice(2)}`;
      const result = await api.sendMessage(id, { prompt, mode: modeOverride || mode, idempotency_key: key, attachment_ids: attachmentIds, options: { ...defaultOptions, ...chatModel, system_offline: !isDeviceOnline() } });
      // Switch to a new conversation only after its first run exists, so the reload sees and follows it.
      if (creating) onConversationCreated(id);
      else await showSubmitted(id, result);
      announce(result.run.state === "QUEUED" ? "Message queued." : "Message sent.");
    } catch (err) {
      setError(err);
      throw err;
    }
  }

  async function stop() {
    if (!activeRun) return;
    try {
      await api.stopRun(activeRun.runId);
      announce("Stopping.");
      await refresh();
    } catch (err) {
      setError(err);
    }
  }

  async function cancelQueued(runId) {
    try {
      await api.stopRun(runId);
      await refresh();
    } catch (err) {
      setError(err);
    }
  }

  async function decideExecutionEntry(action, idempotencyKey, changes = {}) {
    const entry = entryContext?.entry;
    if (!entry) throw new Error("Execution entry is not available.");
    const result = await api.decideExecutionEntry(entry.artifact_id, entry.revision, {
      action,
      expected_version: entry.version,
      idempotency_key: idempotencyKey,
      source_commit: entry.source_commit,
      changes,
    });
    announce(action === "Proceed" || action === "Execute" ? "Execution started." : "New candidate revision created.");
    await refresh();
    return result;
  }

  async function resumeExecutionEntry(decision) {
    await api.resumeExecutionEntry(decision.decision_id, {
      idempotency_key: `resume-${Date.now()}-${Math.random().toString(16).slice(2)}`,
    });
    announce("Execution resumed on the same approved revision.");
    await refresh();
  }

  async function stopExecutionEntry(run) {
    if (!run?.run_id) return;
    await api.stopRun(run.run_id);
    announce("Stopping.");
    await refresh();
  }

  async function saveMessageEdit(messageKey, content, expectedRevision) {
    if (!conversationId) throw new Error("Conversation is not available.");
    const result = await api.editConversationMessage(conversationId, messageKey, content, expectedRevision);
    await refresh();
    announce("Message updated. Original preserved in provenance.");
    return result.message_edit;
  }

  async function changeModel(next) {
    if (!conversationId) {
      setDraftModel(next);
      return;
    }
    setConversation((current) => (current ? { ...current, model: next } : current));
    try {
      await api.setConversationModel(conversationId, next);
      onConversationsChanged();
    } catch (err) {
      setError(err);
    }
  }

  async function saveRepo(next) {
    if (!conversationId) {
      // Checked by the service when the chat is created; nothing exists to bind to yet.
      setDraftRepo(next.repo_root ? next : null);
      return;
    }
    const updated = await api.setConversationRepo(conversationId, next);
    setConversation(updated);
    announce(updated.repo ? `Repository set to ${repoLabel(updated.repo)}.` : "Repository removed from this chat.");
  }

  const empty = !loading && !views.length && !legacyTurns.length && !entryContext?.entry;
  return (
    <section className="chat" aria-label="Conversation" data-response-working={working ? "true" : "false"}>
      <header className="chat-header">
        <div className="chat-title">
          <h1>{conversation?.title || "New conversation"}</h1>
          <p className="muted small">Local workspace · answers cite your sources</p>
        </div>
        {conversationId && (
          <div className="chat-controls">
            <button type="button" className="ghost-button model-button" aria-expanded={modelOpen} onClick={() => setModelOpen((open) => !open)}>
              Model: {modelLabel(chatModel)}
            </button>
            <button type="button" className="ghost-button model-button" aria-expanded={repoOpen} onClick={() => setRepoOpen((open) => !open)}>
              {conversation?.repo ? `Repository: ${repoLabel(conversation.repo)}` : "Repository"}
            </button>
          </div>
        )}
        {conversation && (
          <ConversationMenu
            conversation={conversation}
            onRename={async (title) => {
              await api.renameConversation(conversation.conversation_id, title);
              await refresh();
            }}
            onDelete={async () => {
              await api.deleteConversation(conversation.conversation_id);
              onConversationCreated(null);
              onConversationsChanged();
            }}
            announce={announce}
          />
        )}
      </header>

      <div className="feed" ref={feedRef} onScroll={onScroll}>
        {loading && <p className="muted center">Loading conversation…</p>}
        {entryContext?.entry && (
          <ExecutionEntryCard
            context={entryContext}
            locale={locale}
            onAction={decideExecutionEntry}
            onInspect={(decision, run) =>
              announce(`${decision?.mode || "Execution"} revision ${decision?.revision || ""} · ${run?.state || decision?.state || "recorded"}.`)
            }
            onStop={stopExecutionEntry}
            onResume={resumeExecutionEntry}
          />
        )}
        {conversationId && modelOpen && <ModelSetup value={chatModel} onChange={changeModel} announce={announce} />}
        {conversationId && repoOpen && <RepoSetup value={conversation?.repo || null} onSave={saveRepo} />}
        {empty && (
          <div className="empty-state">
            <h2>What should Mucaro work on?</h2>
            <p className="muted">Ask about your sources, or use a command such as <code>/status</code> or <code>/fetch https://…</code>. Actions always ask before they run unless you choose Auto for local read-only tools.</p>
            {!conversationId && <ModelSetup value={draftModel} onChange={changeModel} announce={announce} />}
            {!conversationId && (
              <details className="repo-details">
                <summary>Work on a code repository (optional){draftRepo?.repo_root ? ` · ${repoLabel(draftRepo)}` : ""}</summary>
                <RepoSetup value={draftRepo} onSave={saveRepo} legend="Repository for this chat" />
              </details>
            )}
          </div>
        )}
        {legacyTurns.map((turn, index) => {
          const messageKey = `turn:${turn.turn_id}`;
          const edit = messageEdits[messageKey];
          const question = turn.role === "assistant" ? legacyTurns.slice(0, index).reverse().find((row) => row.role === "user") : null;
          return (
            <div key={turn.turn_id} className={`bubble ${turn.role === "user" ? "user-bubble" : "assistant-bubble"}`}>
              <EditableMessage
                text={String(edit?.content ?? turn.content ?? "")}
                revision={Number(edit?.revision || 0)}
                edited={Boolean(edit)}
                onSave={(content, revision) => saveMessageEdit(messageKey, content, revision)}
                announce={announce}
                allowReadAloud={turn.role === "assistant"}
                file={turn.role === "assistant" ? { title: question?.content || conversation?.title || "", citations: [], records: [] } : null}
              />
            </div>
          );
        })}
        {views.map((view) => (
          <RunBlock
            key={view.runId}
            view={view}
            onChanged={() => loadRun(view.runId).then(refresh)}
            onOpenCitation={setCitation}
            onOpenMemory={onOpenMemory}
            onOpenAgent={onOpenAgent}
            announce={announce}
            messageEdits={messageEdits}
            onEditMessage={saveMessageEdit}
          />
        ))}
        {!activeRun && queued.length === 0 && views.length > 0 && views[views.length - 1].state === "COMPLETED" && (
          <NextVectorPicker
            key={views[views.length - 1].runId}
            request={views[views.length - 1].prompt}
            // The vector this run's answer closed with, if any. Nothing is sent until the person taps it.
            proposal={views[views.length - 1].nextVector}
            announce={announce}
            onStart={startNextStep}
          />
        )}
        {error && (
          <p className="error-card" role="alert">
            <strong>{error.category || "ERROR"}</strong> — {error.status}: {error.message}
          </p>
        )}
      </div>

      {paused && (
        <p className="notice chat-notice" role="status">
          Live updates paused after repeated failures.{" "}
          <button type="button" className="ghost-button" onClick={resume}>
            Resume
          </button>
        </p>
      )}

      <Composer
        conversationId={conversationId}
        modes={modes}
        mode={mode}
        onModeChange={setMode}
        onSend={(prompt, files) => send(prompt, null, null, files)}
        onStop={stop}
        activeRun={Boolean(activeRun)}
        queued={queued}
        onCancelQueued={cancelQueued}
        onEditQueued={async (run, prompt) => {
          await api.editQueuedRun(run.run_id, prompt, run.version);
          const runList = await api.conversationRuns(conversationId);
          setSummaries(runList.runs);
          announce("Queued message updated.");
        }}
        disabled={false}
      />
      {citation && <EvidencePanel citation={citation} onClose={() => setCitation(null)} />}
    </section>
  );
}
