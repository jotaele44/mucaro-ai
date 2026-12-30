import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { api, authIssueOf, onAuthIssue } from "./api.js";
import { ChatView } from "./components/ChatView.jsx";
import { AgentWorkspace } from "./components/agent/AgentWorkspace.jsx";
import { agentBadge, agentPulse } from "./agentView.js";
import { agentMood } from "./companionPerch.js";
import { CompanionAnchor } from "./components/CompanionAnchor.jsx";
import { FirstChatFlight, captureOwl } from "./companion/FirstChatFlight.jsx";
import { MucaroHome } from "./companion/MucaroHome.jsx";
import { TokenGate } from "./components/TokenGate.jsx";
import { IDLE_ACTIVITY_POLL_MS, notificationState, notificationsFor, showNotifications } from "./notifications.js";
import { ACTIVITY_POLL_MS, anyBusy, applyActivity, attentionCount, reconcileSeen, threadMarker } from "./threadActivity.js";
import { MemoryWorkspace } from "./components/workspaces/MemoryWorkspace.jsx";
import { ProvenanceWorkspace } from "./components/workspaces/ProvenanceWorkspace.jsx";
import { SettingsWorkspace } from "./components/workspaces/SettingsWorkspace.jsx";
import { SourcesWorkspace } from "./components/workspaces/SourcesWorkspace.jsx";
import { WorkbenchWorkspace } from "./components/workspaces/WorkbenchWorkspace.jsx";
import { ArtifactsWorkspace } from "./components/workspaces/ArtifactsWorkspace.jsx";
import { CodeWorkspace, GisWorkspace, OcrWorkspace } from "./components/workspaces/SpecializedWorkspaces.jsx";
import { useOnline } from "./online.js";
import { Sidebar, Icon } from "./components/Sidebar.jsx";
import { useSidebar } from "./sidebarState.js";
import { slideDirection, slideWorkspace } from "./workspaceSlide.js";

// Home is the brand itself, and Chat and Mucarito Agent have their own sidebar entries; these are the other workspaces.
const WORKSPACES = [
  { id: "workbench", label: "Workbench" },
  { id: "sources", label: "Sources" },
  { id: "gis", label: "GIS" },
  { id: "ocr", label: "OCR" },
  { id: "code", label: "Code" },
  { id: "memory", label: "Memory" },
  { id: "provenance", label: "Provenance" },
  { id: "artifacts", label: "Artifacts" },
  { id: "settings", label: "Settings" },
];
const WORKSPACE_ORDER = WORKSPACES.map((row) => row.id);
const DEFAULT_OPTIONS = { model_provider: "mock", retrieval_strategy: "hybrid", allow_live: false, top_k: 5 };
// Foreground liveness check. A phone that was away this long has lost its live streams without any error.
const HEALTH_POLL_MS = 15000;
const RESUME_AFTER_AWAY_MS = 3000;

function stored(key, fallback) {
  try {
    const raw = window.localStorage.getItem(key);
    return raw ? JSON.parse(raw) : fallback;
  } catch {
    return fallback;
  }
}

function persist(key, value) {
  try {
    window.localStorage.setItem(key, JSON.stringify(value));
  } catch {
    /* storage unavailable */
  }
}

// Whether Mucarito is shown, in the form the companion's own Home control writes it ("0" is hidden).
const COMPANION_KEY = "mucaro.dashboard.showOwl";
function companionWanted() {
  try {
    return window.localStorage.getItem(COMPANION_KEY) !== "0";
  } catch {
    return true;
  }
}

// Same object when nothing changed, so repeated refusals cause no re-render.
const locked = (current, reason) => (current.state === "locked" && current.reason === reason ? current : { state: "locked", reason });

export function App() {
  const [view, selectView] = useState("chat");
  const viewRef = useRef(view);
  viewRef.current = view;
  const [companionShown, setCompanionShown] = useState(companionWanted);
  // Home shows the large owl and every other page the small one. Crossing between them hands the owl over to one
  // overlay that flies from where it was to where it will be ("transforming"), as the companion was designed.
  const owlPhase = useRef("small-session");
  const [owlLaunch, setOwlLaunch] = useState("small-session");
  const [flight, setFlight] = useState(null);
  const settleOwl = useCallback((destination) => {
    // The flight calls this with no argument once it lands.
    const phase = (typeof destination === "string" ? destination : viewRef.current) === "home" ? "large-launch" : "small-session";
    owlPhase.current = phase;
    setOwlLaunch(phase);
    setFlight(null);
  }, []);
  const setView = useCallback((next) => {
    const from = viewRef.current;
    if (from === next) return;
    const crossing = from === "home" || next === "home" || owlPhase.current === "transforming";
    // Read before the old page goes away; an interrupted flight is picked up where it is.
    const origin = crossing && companionShown ? captureOwl() : null;
    // In one commit, so no frame shows two owls or none.
    flushSync(() => {
      if (origin) {
        owlPhase.current = "transforming";
        setOwlLaunch("transforming");
        setFlight({ origin, destination: next === "home" ? "home" : "small" });
      } else if (crossing) {
        settleOwl(next);
      }
      selectView(next);
    });
  }, [companionShown, settleOwl]);
  const [conversations, setConversations] = useState([]);
  // False until the list has been read once: an empty list before that says nothing about what was seen.
  const [listLoaded, setListLoaded] = useState(false);
  // conversation id -> the newest result this browser has opened that chat at (see threadActivity.js).
  const [seen, setSeen] = useState(() => stored("mucaro.seenResults", null));
  const [activeId, setActiveId] = useState(() => stored("mucaro.activeConversation", null));
  const [filter, setFilter] = useState("");
  const sidebar = useSidebar();
  // What the agent is doing and what it waits on, for the sidebar badge. Read with the activity poll, never per render.
  const [agentOverview, setAgentOverview] = useState(null);
  // Counts requests from Home to open the sidebar at its Workspaces group.
  const [groupRequest, setGroupRequest] = useState(0);
  const [chatOwlMood, setChatOwlMood] = useState("idle");
  const [modes, setModes] = useState(null);
  const [options, setOptions] = useState(() => ({ ...DEFAULT_OPTIONS, ...stored("mucaro.options", {}) }));
  const [message, setMessage] = useState("");
  // state: checking | ok | error | locked. `offline` marks a service that answered before and has gone quiet: the UI
  // stays mounted (open sheets, streams and drafts survive a network blip) and reconciles once the service is back.
  // `locked` is a service that is reachable but wants a token this browser lacks (reason: required | rejected | disabled).
  const [health, setHealth] = useState({ state: "checking" });
  const [gateBusy, setGateBusy] = useState(false);
  const [reconnect, setReconnect] = useState(0);
  const healthRef = useRef(health);
  const rowsRef = useRef(conversations);
  const openRef = useRef(null); // the open-chat action, for a notification clicked later
  const polling = useRef(false);
  const offline = useRef(false);
  const online = useOnline();

  useEffect(() => {
    healthRef.current = health;
    rowsRef.current = conversations;
  });

  const announce = useCallback((text) => {
    setMessage("");
    window.setTimeout(() => setMessage(text), 30);
  }, []);

  const loadConversations = useCallback(async () => {
    try {
      const payload = await api.conversations();
      setConversations(payload.conversations || []);
      setListLoaded(true);
      return payload.conversations || [];
    } catch {
      /* surfaced by the health banner */
      return null;
    }
  }, []);

  // While a run is active somewhere, re-read run state only (no transcripts) so the list shows each chat
  // finishing. The list itself is read in full only when that shows it is stale (a run finished, or a chat
  // this browser has not listed yet).
  const pollActivity = useCallback(async () => {
    try {
      const payload = await api.conversationActivity();
      const before = rowsRef.current;
      const stale = applyActivity(before, payload.activity).stale;
      // Applied to whatever the list is by then, so a list reloaded meanwhile is not replaced by an older one.
      setConversations((current) => applyActivity(current, payload.activity).rows);
      const listed = stale ? await loadConversations() : null;
      // Only a tab in the background announces: the open tab already shows the change in the list. The change is
      // measured against the rows from before this poll; a chat new to this tab (a scheduled run) is named from
      // the reloaded list.
      if (document.hidden) {
        const titles = Object.fromEntries((listed || []).map((row) => [row.conversation_id, row.title]));
        showNotifications(notificationsFor(before, payload.activity, titles), (id) => openRef.current?.(id));
      }
    } catch {
      /* surfaced by the health banner */
    }
  }, [loadConversations]);

  const loadAgentOverview = useCallback(async () => {
    try {
      const payload = await api.agentOverview();
      // Same object when nothing moved, so a quiet poll causes no re-render. Counts are compared too: a scheduled
      // run that starts and finishes between two polls changes them even though the agent reads idle both times.
      setAgentOverview((current) => (current && agentPulse(current) === agentPulse(payload) ? current : payload));
    } catch {
      /* surfaced by the health banner */
    }
  }, []);

  // Startup and Retry: decides between ready and unreachable.
  const checkHealth = useCallback(async () => {
    try {
      await api.health();
      const [modePayload] = await Promise.all([api.modes(), loadConversations(), loadAgentOverview()]);
      setModes(modePayload);
      offline.current = false;
      setHealth((current) => (current.state === "ok" && !current.offline ? current : { state: "ok" }));
    } catch (err) {
      const issue = authIssueOf(err);
      setHealth((current) => (issue ? locked(current, issue) : { state: "error", error: err }));
    }
  }, [loadConversations, loadAgentOverview]);

  // Any call that finds the token refused (the computer restarted Mucaro and made a new one) sends the person to the gate.
  useEffect(() => onAuthIssue((reason) => setHealth((current) => locked(current, reason))), []);

  async function submitToken(token, remember) {
    api.setOperatorToken(token, { remember });
    setGateBusy(true);
    try {
      await checkHealth();
    } finally {
      setGateBusy(false);
    }
  }

  // Foreground poll once the app is up. It never replaces a state object that did not change, so a healthy
  // service causes no re-render, and a blip is shown as a banner instead of tearing the workspace down.
  const pollHealth = useCallback(async () => {
    if (polling.current) return;
    polling.current = true;
    try {
      await api.health();
      if (offline.current) {
        offline.current = false;
        setHealth((current) => (current.state === "ok" ? { state: "ok" } : current));
        loadConversations();
        setReconnect((count) => count + 1);
      }
    } catch {
      offline.current = true;
      setHealth((current) => (current.state === "ok" && !current.offline ? { state: "ok", offline: true } : current));
    } finally {
      polling.current = false;
    }
  }, [loadConversations]);

  useEffect(() => {
    checkHealth();
  }, [checkHealth]);

  // Watchdog and phone lifecycle. A service that never came up is retried so the app starts by itself; a page that
  // was suspended, restored from the back-forward cache, or regained its network asks the chat to reconnect,
  // because iOS drops sockets without telling the page.
  useEffect(() => {
    const tick = () => {
      if (document.hidden) return;
      if (healthRef.current.state === "error") checkHealth();
      else if (healthRef.current.state === "ok") pollHealth();
    };
    const timer = window.setInterval(tick, HEALTH_POLL_MS);
    let awaySince = null;
    const onVisibility = () => {
      if (document.hidden) {
        awaySince = Date.now();
        return;
      }
      const wasAway = awaySince !== null && Date.now() - awaySince > RESUME_AFTER_AWAY_MS;
      awaySince = null;
      if (wasAway) setReconnect((count) => count + 1);
      tick();
    };
    const onOnline = () => {
      setReconnect((count) => count + 1);
      tick();
    };
    const onPageShow = (event) => {
      if (event.persisted) {
        setReconnect((count) => count + 1);
        tick();
      }
    };
    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("online", onOnline);
    window.addEventListener("pageshow", onPageShow);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisibility);
      window.removeEventListener("online", onOnline);
      window.removeEventListener("pageshow", onPageShow);
    };
  }, [checkHealth, pollHealth]);

  async function retry() {
    await checkHealth();
    setReconnect((count) => count + 1);
  }

  useEffect(() => persist("mucaro.activeConversation", activeId), [activeId]);

  // The chat on screen is seen up to its newest result; every other chat keeps its marker until it is opened.
  const openId = view === "chat" ? activeId : null;
  useEffect(() => {
    if (listLoaded) setSeen((current) => reconcileSeen(current, conversations, openId));
  }, [listLoaded, conversations, openId]);
  useEffect(() => {
    if (seen != null) persist("mucaro.seenResults", seen);
  }, [seen]);

  const busy = anyBusy(conversations);
  const serviceUp = health.state === "ok" && !health.offline;
  // Quickly while a chat is busy, slowly otherwise so a scheduled run is noticed when it starts. A hidden tab
  // keeps reading only when notifications are on.
  useEffect(() => {
    if (!serviceUp) return undefined;
    const timer = window.setInterval(() => {
      if (!document.hidden || notificationState() === "on") pollActivity();
      if (!document.hidden) loadAgentOverview();
    }, busy ? ACTIVITY_POLL_MS : IDLE_ACTIVITY_POLL_MS);
    return () => window.clearInterval(timer);
  }, [busy, serviceUp, pollActivity, loadAgentOverview]);
  // Markers wait for the seen record, so a first load never flashes every finished chat as new.
  const attention = seen ? attentionCount(conversations, seen, openId) : 0;
  useEffect(() => persist("mucaro.options", options), [options]);

  const showCompanion = useCallback((shown) => {
    if (!shown && owlPhase.current === "transforming") settleOwl();
    setCompanionShown(shown);
    try {
      window.localStorage.setItem(COMPANION_KEY, shown ? "1" : "0");
    } catch {
      /* storage unavailable: the choice lasts for this page */
    }
  }, [settleOwl]);

  // The owl's own menu: "Open Chat" from another page, and "Hide companion".
  useEffect(() => {
    const openChat = () => setView("chat");
    const hide = () => {
      showCompanion(false);
      announce("Mucarito is hidden. Show it again in Settings.");
    };
    window.addEventListener("mucarito-open-chat", openChat);
    window.addEventListener("mucaro-rc2-hide", hide);
    return () => {
      window.removeEventListener("mucarito-open-chat", openChat);
      window.removeEventListener("mucaro-rc2-hide", hide);
    };
  }, [announce, setView, showCompanion]);

  const slidFrom = useRef(view);
  useLayoutEffect(() => {
    const from = slidFrom.current;
    slidFrom.current = view;
    slideWorkspace(document.querySelector("#main > .workspace"), slideDirection(WORKSPACE_ORDER, from, view));
  }, [view]);

  // Focus follows a crossing: to Home's title, and back to the page when the Home control that was used is gone.
  const lastView = useRef(view);
  useEffect(() => {
    const from = lastView.current;
    lastView.current = view;
    if (from === view) return;
    if (view === "home") document.getElementById("mucaro-home-title")?.focus({ preventScroll: true });
    else if (from === "home" && document.activeElement === document.body) document.getElementById("main")?.focus({ preventScroll: true });
  }, [view]);

  function openHome() {
    setView("home");
    sidebar.closeOnMobile();
  }

  function openConversation(id) {
    setActiveId(id);
    setView("chat");
    sidebar.closeOnMobile();
  }
  openRef.current = openConversation;

  const visible = conversations.filter((row) => row.title.toLowerCase().includes(filter.trim().toLowerCase()));
  return (
    <div className="app" data-sidebar={sidebar.open ? "open" : "closed"} data-instant={sidebar.instant ? "true" : undefined} data-owl-launch={owlLaunch} style={{ "--sidebar-opacity": sidebar.opacity }}>
      <a className="skip-link" href="#main">Skip to content</a>
      <Sidebar
        id="app-sidebar"
        sidebar={sidebar}
        locked={health.state === "locked"}
        workspaces={WORKSPACES}
        view={view}
        onSelectWorkspace={(id) => {
          setView(id);
          sidebar.closeOnMobile();
        }}
        onOpenAgent={() => {
          setView("agent");
          sidebar.closeOnMobile();
        }}
        onOpenHome={openHome}
        groupRequest={groupRequest}
        agentBadge={agentBadge(agentOverview)}
        filter={filter}
        onFilter={setFilter}
        conversations={visible}
        totalConversations={conversations.length}
        activeId={activeId}
        seen={seen}
        threadMarker={threadMarker}
        onOpenConversation={openConversation}
        onNewChat={() => openConversation(null)}
      />
      <main id="main" className="main" tabIndex={-1} inert={sidebar.overlay} data-workspace={view}>
        {health.state === "ok" && companionShown && (
          <CompanionAnchor view={view} sidebar={sidebar} mood={view === "chat" ? chatOwlMood : agentMood(agentOverview)} />
        )}
        <div className="mobile-bar">
          <button
            type="button"
            className="icon-button nav-toggle"
            ref={sidebar.toggleRef}
            aria-label={sidebar.open ? "Close navigation" : "Open navigation"}
            aria-describedby={attention ? "nav-attention" : undefined}
            aria-expanded={sidebar.open}
            aria-controls="app-sidebar"
            aria-keyshortcuts="Control+Backslash Meta+Backslash"
            onClick={sidebar.toggle}
          >
            <Icon name="menu" />
            {attention > 0 && <span className="thread-dot nav-dot" aria-hidden="true" />}
          </button>
          {attention > 0 && (
            <span id="nav-attention" className="sr-only">
              {attention === 1 ? "1 other conversation has something new." : `${attention} other conversations have something new.`}
            </span>
          )}
          <button type="button" className="brand-inline" aria-label="Múcaro AI, Home" aria-current={view === "home" ? "page" : undefined} onClick={openHome}>Múcaro AI</button>
          {/* Where Mucarito perches while the sidebar is hidden, and on a phone. */}
          <span className="companion-perch" data-companion-perch="bar" aria-hidden="true" />
        </div>
        {!online && health.state === "ok" && (
          <p className="device-offline banner" role="status" data-testid="device-offline">
            <strong>You're offline.</strong> Local features keep working; anything that needs the network is unavailable until you reconnect.
          </p>
        )}
        {(health.state === "error" || health.offline) && (
          <div className="error-card banner" role="alert">
            <strong>Mucaro's local service is not reachable.</strong> {health.offline ? "Reconnecting…" : "Your data stays on the computer that runs Mucaro."}
            <button type="button" className="secondary-button" onClick={retry}>Retry</button>
          </div>
        )}
        {health.state === "checking" && <p className="muted center pad">Starting…</p>}
        {health.state === "locked" && <TokenGate reason={health.reason} busy={gateBusy} onSubmit={submitToken} onRetry={retry} />}
        {health.state === "ok" && view === "home" && (
          <MucaroHome
            visible={companionShown}
            large
            state={agentMood(agentOverview)}
            onVisible={showCompanion}
            onOpenChat={() => setView("chat")}
            onOpenAgent={() => setView("agent")}
            onOpenWorkspaces={() => {
              setGroupRequest((count) => count + 1);
              sidebar.setOpen(true);
            }}
          />
        )}
        {health.state === "ok" && view === "chat" && (
          <ChatView
            reconnect={reconnect}
            conversationId={activeId}
            onConversationCreated={(id) => setActiveId(id)}
            onConversationsChanged={loadConversations}
            onOpenAgent={() => setView("agent")}
            announce={announce}
            modes={modes}
            defaultOptions={options}
            onDefaultModelChange={(model) => setOptions((current) => ({ ...current, ...model }))}
            onOpenMemory={() => setView("memory")}
            onCompanionMood={setChatOwlMood}
          />
        )}
        {health.state === "ok" && view === "agent" && (
          <AgentWorkspace options={options} announce={announce} reconnect={reconnect} appPulse={agentPulse(agentOverview)} onOpenConversation={openConversation} onAttentionChanged={loadAgentOverview} />
        )}
        {health.state === "ok" && view === "workbench" && <WorkbenchWorkspace announce={announce} />}
        {health.state === "ok" && view === "sources" && <SourcesWorkspace announce={announce} />}
        {health.state === "ok" && view === "memory" && <MemoryWorkspace announce={announce} currentConversationId={activeId} />}
        {health.state === "ok" && view === "provenance" && <ProvenanceWorkspace />}
        {health.state === "ok" && view === "gis" && <GisWorkspace announce={announce} />}
        {health.state === "ok" && view === "ocr" && <OcrWorkspace announce={announce} />}
        {health.state === "ok" && view === "code" && <CodeWorkspace announce={announce} />}
        {health.state === "ok" && view === "artifacts" && <ArtifactsWorkspace announce={announce} />}
        {health.state === "ok" && view === "settings" && <SettingsWorkspace options={options} onOptionsChange={setOptions} announce={announce} companionShown={companionShown} onShowCompanion={showCompanion} />}
      </main>
      {flight && companionShown && health.state === "ok" && <FirstChatFlight origin={flight.origin} destination={flight.destination} done={settleOwl} />}
      <div className="sr-only" role="status" aria-live="polite">{message}</div>
    </div>
  );
}
