// Plain helpers for the model API panel in Settings: what a refusal means in words, and what a key may do.

const SENTENCES = {
  ERROR_MODEL_API_PORT_UNAVAILABLE: "Another program is already using that port. Choose another port number, or close the other program.",
  ERROR_MODEL_API_NOT_PERMITTED: "This edition of Mucaro cannot share its models with other applications.",
  ERROR_MODEL_API_NOT_WITH_RELOAD: "Mucaro was started in developer reload mode, where the model API cannot run. Start it without --reload.",
  ERROR_MODEL_API_PORT_INVALID: "The port must be a number from 1024 to 65535.",
  ERROR_MODEL_API_START_FAILED: "The model API did not start. Try again, or try another port.",
  ERROR_MODEL_API_KEY_NAME_INVALID: "A key name is 1 to 64 letters, digits, spaces, dots, dashes or underscores, and starts with a letter or digit.",
  ERROR_MODEL_API_KEY_NAME_IN_USE: "A key already has that name. Choose another name, or revoke the old key first.",
  ERROR_MODEL_API_KEY_LIMIT: "There are already 64 keys. Revoke one you no longer use first.",
  ERROR_MODEL_API_KEY_NOT_FOUND: "That key no longer exists.",
  ERROR_MODEL_API_KEYS_UNREADABLE: "Mucaro could not read its list of keys.",
};

/** A refusal from the model API settings routes, as one sentence a person can act on. */
export function modelApiErrorText(error) {
  if (!error) return "That did not work.";
  const status = String(error.status || "ERROR");
  const detail = String(error.detail ?? error.message ?? "").trim();
  if (SENTENCES[status]) return SENTENCES[status];
  if (status === "ERROR_VALIDATION" || /port/i.test(detail)) return SENTENCES.ERROR_MODEL_API_PORT_INVALID;
  return detail ? `${status}: ${detail}` : status;
}

/** What the panel says about the current state. `state` is the reply of GET /model-api. */
export function modelApiStateText(state) {
  if (!state) return "";
  if (!state.available) return SENTENCES[state.unavailable_reason] || "The model API is not available here.";
  if (state.listening) return `On. Other applications on this computer can reach it at ${state.address}.`;
  if (state.error) return `Off. The last attempt to turn it on failed: ${modelApiErrorText(state.error)}`;
  if (state.enabled) return "Off right now. It is set to start with Mucaro.";
  return "Off. No other application can use these models.";
}

/** What a key may do, in words. */
export function scopeText(scopes) {
  const set = new Set(scopes || []);
  if (set.has("inference") && set.has("manage")) return "Can use models, and copy and delete them";
  if (set.has("manage")) return "Can copy and delete models";
  return "Can use models";
}

/** The port a person typed, as a number, or null when it is not a usable port. */
export function parsePort(text) {
  const trimmed = String(text ?? "").trim();
  if (!/^\d{1,5}$/.test(trimmed)) return null;
  const port = Number(trimmed);
  return port >= 1024 && port <= 65535 ? port : null;
}

/** A date and time the way the rest of Settings shows them; "never" for a key that was not used yet. */
export function whenText(iso, never = "never") {
  if (!iso) return never;
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? never : date.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}
