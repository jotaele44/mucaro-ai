import React, { useState } from "react";
import { disableNotifications, enableNotifications, notificationState } from "../notifications.js";

const TEXT = {
  unsupported: "This browser cannot show notifications.",
  insecure: "Browsers show notifications only on localhost or an https address, so they are not available here.",
  denied: "Notifications are blocked for this page. Allow them in the browser's site settings, then turn them on here.",
  off: "Off.",
  on: "On: this tab tells you when a chat finishes or needs you while you are in another tab or app.",
};

/** In-tab notifications (Phase 4a): a click here asks the browser for permission. Nothing is sent anywhere. */
export function NotificationSettings({ announce }) {
  const [state, setState] = useState(notificationState);
  return (
    <fieldset className="panel">
      <legend>Notifications</legend>
      <p className="muted small">
        While Mucaro is open in a tab, it can tell you when a chat finishes, fails or needs your approval, including chats started by a
        schedule. It works only while the tab is open; there are no phone push notifications.
      </p>
      <p className="small" data-testid="notification-status">{TEXT[state]}</p>
      {state === "off" || state === "denied" ? (
        <button
          type="button"
          className="secondary-button"
          onClick={async () => {
            const next = await enableNotifications();
            setState(next);
            announce?.(next === "on" ? "Notifications turned on." : "Notifications were not allowed.");
          }}
        >
          Turn on notifications
        </button>
      ) : null}
      {state === "on" && (
        <button
          type="button"
          className="ghost-button"
          onClick={() => {
            setState(disableNotifications());
            announce?.("Notifications turned off.");
          }}
        >
          Turn off notifications
        </button>
      )}
    </fieldset>
  );
}
