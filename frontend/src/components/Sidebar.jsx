import React, { useEffect, useId, useRef, useState } from "react";
import { SIDEBAR_OPACITY } from "../sidebarState.js";

const ICONS = {
  chat: "M4 5h16v11H9l-5 4V5z",
  workbench: "M4 4h7v7H4zM13 4h7v7h-7zM4 13h7v7H4zM13 13h7v7h-7z",
  sources: "M5 6c0-1.7 3.1-3 7-3s7 1.3 7 3-3.1 3-7 3-7-1.3-7-3zm0 0v12c0 1.7 3.1 3 7 3s7-1.3 7-3V6M5 12c0 1.7 3.1 3 7 3s7-1.3 7-3",
  search: "M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14zm9 16-4.5-4.5",
  settings: "M12 9a3 3 0 1 0 0 6 3 3 0 0 0 0-6zm7.4 6a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z",
  compose: "M12 20h9M16.5 3.5a2.1 2.1 0 1 1 3 3L7 19l-4 1 1-4z",
  close: "M6 6l12 12M18 6 6 18",
  menu: "M4 6h16M4 12h16M4 18h16",
  agent: "M10 6h10M10 12h10M10 18h10M4 6l1 1 2-2M4 12l1 1 2-2M4 18l1 1 2-2",
  chevron: "M9 6l6 6-6 6",
};

export function Icon({ name, size = 20 }) {
  return (
    <svg viewBox="0 0 24 24" width={size} height={size} fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false">
      <path d={ICONS[name]} />
    </svg>
  );
}

function readFlag(key) {
  try {
    return window.localStorage.getItem(key) === "true";
  } catch {
    return false;
  }
}

function writeFlag(key, value) {
  try {
    window.localStorage.setItem(key, value ? "true" : "false");
  } catch {
    /* storage unavailable: the choice lasts for this page */
  }
}

function OpacityPopover({ sidebar }) {
  const [open, setOpen] = useState(false);
  const id = useId();
  const rootRef = useRef(null);
  const buttonRef = useRef(null);
  useEffect(() => {
    if (!open) return undefined;
    const onKey = (event) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      setOpen(false);
      buttonRef.current?.focus();
    };
    const onPointer = (event) => {
      if (!rootRef.current?.contains(event.target)) setOpen(false);
    };
    document.addEventListener("keydown", onKey);
    document.addEventListener("pointerdown", onPointer);
    return () => {
      document.removeEventListener("keydown", onKey);
      document.removeEventListener("pointerdown", onPointer);
    };
  }, [open]);
  const percent = Math.round(sidebar.opacity * 100);
  return (
    <div className="sidebar-settings" ref={rootRef}>
      {open && (
        <div className="sidebar-settings-panel" role="group" aria-label="Sidebar settings">
          <div className="sidebar-opacity-row">
            <label htmlFor={id}>Sidebar opacity</label>
            <output htmlFor={id}>{percent}%</output>
          </div>
          <input
            id={id}
            type="range"
            min={SIDEBAR_OPACITY.min * 100}
            max={SIDEBAR_OPACITY.max * 100}
            step="1"
            value={percent}
            aria-valuetext={`${percent}%`}
            onChange={(event) => sidebar.setOpacity(Number(event.target.value) / 100)}
          />
          <button type="button" className="secondary-button" onClick={sidebar.resetOpacity}>Reset</button>
        </div>
      )}
      <button type="button" ref={buttonRef} className="pill-button" aria-label="Sidebar settings" aria-expanded={open} onClick={() => setOpen((value) => !value)}>
        <Icon name="settings" />
      </button>
    </div>
  );
}

// The glass sidebar: who this is (Múcaro AI, which also opens Home), the two things a person starts from (a new chat, the agent), the
// chats, and everything else behind one "Workspaces" group so the list stays about conversations.
export function Sidebar({
  id, sidebar, locked, workspaces, view, onSelectWorkspace, onOpenAgent, onOpenHome, groupRequest, agentBadge,
  filter, onFilter, conversations, totalConversations, activeId, seen, threadMarker, onOpenConversation, onNewChat,
}) {
  const filterRef = useRef(null);
  const groupId = useId();
  const inGroup = workspaces.some((workspace) => workspace.id === view);
  // Closed until the person opens it; the choice is remembered. The group is always open while one of its
  // workspaces is on screen, so the current page is never hidden from the navigation.
  const [groupOpen, setGroupOpen] = useState(() => readFlag("mucaro.workspacesOpen"));
  const expanded = groupOpen || inGroup;
  const groupRef = useRef(null);
  useEffect(() => {
    if (!groupRequest) return;
    setGroupOpen(true);
    groupRef.current?.focus({ preventScroll: true });
  }, [groupRequest]);
  const toggleGroup = () => {
    const next = !expanded;
    setGroupOpen(next);
    writeFlag("mucaro.workspacesOpen", next);
  };
  return (
    // mucaro-workspace-directory tells the companion that this panel covers the page without being a new page.
    <nav
      id={id}
      className="sidebar mucaro-workspace-directory"
      aria-label="Primary"
      data-open={sidebar.open}
      data-instant={sidebar.instant ? "true" : undefined}
      inert={locked || !sidebar.open}
      {...sidebar.swipe}
    >
      <div className="sidebar-top">
        <div className="brand">
          <button type="button" className="brand-home" aria-label="Múcaro AI, Home" aria-current={view === "home" ? "page" : undefined} onClick={onOpenHome}>
            <img className="brand-mark" src={`${import.meta.env.BASE_URL}favicon.png`} alt="" width="32" height="32" />
            <span className="brand-name">Múcaro AI</span>
          </button>
          {/* Where Mucarito perches while the sidebar is shown (see CompanionAnchor.jsx). */}
          <span className="companion-perch" data-companion-perch="chat" aria-hidden="true" />
        </div>
        <button type="button" ref={sidebar.closeRef} className="icon-button sidebar-close" aria-label="Close navigation" aria-controls={id} onClick={() => sidebar.setOpen(false)}>
          <Icon name="close" />
        </button>
      </div>
      <ul className="workspace-nav workspace-primary">
        <li>
          <button type="button" aria-label="New chat" onClick={onNewChat}>
            <Icon name="compose" size={22} />
            New chat
          </button>
        </li>
        <li>
          <button type="button" data-testid="agent-entry" aria-current={view === "agent" ? "page" : undefined} aria-describedby={agentBadge ? `${id}-agent-badge` : undefined} onClick={onOpenAgent}>
            <Icon name="agent" size={22} />
            <span className="grow">Mucarito Agent</span>
            {agentBadge && (
              <span className="nav-badge" id={`${id}-agent-badge`}>
                <span aria-hidden="true">{agentBadge.count > 99 ? "99+" : agentBadge.count}</span>
                <span className="sr-only">{agentBadge.label}</span>
              </span>
            )}
          </button>
        </li>
      </ul>
      <div className="workspace-group">
        <button type="button" ref={groupRef} className="sidebar-heading sidebar-disclosure" aria-expanded={expanded} aria-controls={groupId} onClick={toggleGroup}>
          <Icon name="chevron" size={16} />
          Workspaces
        </button>
        <ul className="workspace-nav" id={groupId} hidden={!expanded}>
          {workspaces.map((workspace) => (
            <li key={workspace.id}>
              <button type="button" aria-current={view === workspace.id ? "page" : undefined} onClick={() => onSelectWorkspace(workspace.id)}>
                {workspace.label}
              </button>
            </li>
          ))}
        </ul>
      </div>
      <div className="conversation-section">
        <p className="sidebar-heading">Chats</p>
        <label className="field compact">
          <span className="sr-only">Search chats</span>
          <input ref={filterRef} type="search" placeholder="Search chats" value={filter} onChange={(event) => onFilter(event.target.value)} />
        </label>
        <ul className="conversation-list" aria-label="Conversations">
          {conversations.map((row) => {
            const marker = seen ? threadMarker(row, seen) : null;
            return (
              <li key={row.conversation_id}>
                <button type="button" aria-current={row.conversation_id === activeId && view === "chat" ? "true" : undefined} onClick={() => onOpenConversation(row.conversation_id)}>
                  <span className="conversation-title">{row.title}</span>
                  <span className="conversation-meta muted small">
                    <span>{row.turn_count} turns</span>
                    {marker && (
                      <span className={`thread-marker thread-${marker.kind}`}>
                        <span className="thread-dot" aria-hidden="true" />
                        {marker.label}
                      </span>
                    )}
                  </span>
                </button>
              </li>
            );
          })}
          {!conversations.length && <li className="muted small pad">{totalConversations ? "No matches." : "No conversations yet."}</li>}
        </ul>
      </div>
      <div className="sidebar-dock">
        <div className="pill">
          <button type="button" className="pill-button" aria-label="Search conversations" onClick={() => filterRef.current?.focus()}>
            <Icon name="search" />
          </button>
          <OpacityPopover sidebar={sidebar} />
        </div>
      </div>
    </nav>
  );
}
