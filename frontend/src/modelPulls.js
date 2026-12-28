// Plain functions behind the "Models on this device" panel: sizes, the state of one download, and the sentence shown
// for each refusal. No React here, so they are tested with node --test.

const UNITS = ["bytes", "KB", "MB", "GB", "TB"];

/** 1536 -> "1.5 KB". Binary multiples, one decimal below 100, none above. */
export function formatBytes(value) {
  const bytes = Number(value);
  if (!Number.isFinite(bytes) || bytes < 0) return "unknown size";
  let amount = bytes;
  let unit = 0;
  while (amount >= 1024 && unit < UNITS.length - 1) {
    amount /= 1024;
    unit += 1;
  }
  if (unit === 0) return `${Math.round(amount)} ${amount === 1 ? "byte" : "bytes"}`;
  return `${amount >= 100 ? Math.round(amount) : amount.toFixed(1)} ${UNITS[unit]}`;
}

export const TERMINAL_STATES = ["COMPLETED", "FAILED", "CANCELLED"];
export const isFinished = (pull) => Boolean(pull) && TERMINAL_STATES.includes(pull.state);

const STATE_FOR_EVENT = {
  resolved: "DOWNLOADING",
  resumed: "DOWNLOADING",
  restarted: "DOWNLOADING",
  progress: "DOWNLOADING",
  verifying: "VERIFYING",
  completed: "COMPLETED",
  failed: "FAILED",
  cancelled: "CANCELLED",
};

/**
 * Fold one stream event ({ seq, type, data }) into the job the panel shows. Events can repeat after a reconnect, so
 * anything at or below the last seen number is ignored, and the byte count never goes backwards except on a restart.
 */
export function applyPullEvent(pull, event) {
  if (!pull || !event || typeof event !== "object") return pull;
  const seq = Number(event.seq) || 0;
  if (seq && seq <= (pull.last_seq || 0)) return pull;
  const data = event.data && typeof event.data === "object" ? event.data : {};
  const next = { ...pull, last_seq: seq || pull.last_seq || 0 };
  const state = STATE_FOR_EVENT[event.type];
  if (state && !isFinished(pull)) next.state = state;
  switch (event.type) {
    case "resolved":
      next.repo = data.repo ?? next.repo;
      next.revision = data.revision ?? next.revision;
      next.filename = data.filename ?? next.filename;
      next.ref = data.ref ?? next.ref;
      next.total_bytes = data.size ?? next.total_bytes;
      break;
    case "resumed":
      next.resumed_bytes = data.received_bytes ?? next.resumed_bytes;
      next.received_bytes = data.received_bytes ?? next.received_bytes;
      break;
    case "restarted":
      next.received_bytes = 0;
      next.resumed_bytes = 0;
      break;
    case "retrying":
      next.retry = { attempt: data.attempt, reason: data.reason };
      next.received_bytes = data.received_bytes ?? next.received_bytes;
      break;
    case "failed":
      next.error = { status: data.status || "ERROR", detail: data.detail || "" };
      break;
    case "completed":
      next.ref = data.ref ?? next.ref;
      next.received_bytes = next.total_bytes ?? next.received_bytes;
      break;
    default:
      if (typeof data.received_bytes === "number") next.received_bytes = Math.max(data.received_bytes, next.received_bytes || 0);
      if (typeof data.total_bytes === "number") next.total_bytes = data.total_bytes;
  }
  if (event.type === "progress" || event.type === "verifying") next.retry = null;
  return next;
}

/** 0-100, or null while the size is not known yet. */
export function pullPercent(pull) {
  const total = Number(pull?.total_bytes);
  const received = Number(pull?.received_bytes) || 0;
  if (!Number.isFinite(total) || total <= 0) return null;
  return Math.max(0, Math.min(100, Math.floor((received / total) * 100)));
}

/** One line for the current state of a download. */
export function pullStateText(pull) {
  if (!pull) return "";
  const amount = pull.total_bytes ? `${formatBytes(pull.received_bytes || 0)} of ${formatBytes(pull.total_bytes)}` : "";
  switch (pull.state) {
    case "RESOLVING":
      return "Asking Hugging Face which file this is…";
    case "DOWNLOADING":
      if (pull.retry) return `The connection dropped; trying again (attempt ${pull.retry.attempt}). ${amount}`.trim();
      return `Downloading. ${amount}`.trim();
    case "VERIFYING":
      return "Download finished. Checking the file against its published checksum…";
    case "COMPLETED":
      return `Done. ${pull.ref ? `“${pull.ref}” is in the model store.` : "The model is in the model store."}`;
    case "CANCELLED":
      return "Cancelled. What was downloaded is kept; start the same download again to continue from there.";
    case "FAILED":
      return pullErrorText(pull.error);
    default:
      return String(pull.state || "");
  }
}

const KEEPS_PARTIAL = new Set(["ERROR_MODEL_PULL_NETWORK", "ERROR_MODEL_STORE_DISK_FULL", "ERROR_MODEL_PULL_INTERNAL"]);

const SENTENCES = {
  ERROR_MODEL_PULL_SOURCE_INVALID: "This is not a Hugging Face model address. Use the form hf.co/owner/repository, optionally followed by :file-or-quantization.",
  ERROR_MODEL_PULL_URL_REFUSED: "Hugging Face pointed the download at an address Mucaro does not accept, so nothing was downloaded.",
  ERROR_MODEL_PULL_AUTH_REQUIRED: "This repository needs a Hugging Face sign-in (it is private or gated). Mucaro does not sign in to Hugging Face yet.",
  ERROR_MODEL_PULL_NOT_FOUND: "Hugging Face has no repository or version with this name.",
  ERROR_MODEL_PULL_NETWORK: "Hugging Face could not be reached, or the connection kept dropping.",
  ERROR_MODEL_PULL_HUB_RESPONSE: "Hugging Face sent an answer Mucaro could not use.",
  ERROR_MODEL_PULL_NO_GGUF: "This repository has no GGUF model file. Mucaro's engine runs GGUF files only.",
  ERROR_MODEL_PULL_FILE_NOT_FOUND: "The repository has no file matching what you typed after the colon.",
  ERROR_MODEL_PULL_SPLIT_UNSUPPORTED: "This model is published in several parts. Mucaro cannot join split files yet.",
  ERROR_MODEL_PULL_AMBIGUOUS: "More than one file matches. Add the file name or quantization after a colon.",
  ERROR_MODEL_PULL_NO_DIGEST: "Hugging Face publishes no checksum for this file, so Mucaro cannot verify it and will not download it.",
  ERROR_MODEL_PULL_DIGEST_MISMATCH: "The downloaded file did not match its published checksum. It was deleted.",
  ERROR_MODEL_PULL_SIZE_MISMATCH: "The downloaded file did not have its published size. It was deleted.",
  ERROR_MODEL_PULL_NOT_GGUF: "The file is not a GGUF model. It was deleted.",
  ERROR_MODEL_PULL_TOO_LARGE: "This file is larger than the download limit set for this copy of Mucaro.",
  ERROR_MODEL_PULL_NOT_PERMITTED: "This Mucaro profile does not allow downloads from the internet.",
  ERROR_MODEL_PULL_BUSY: "Another download is running. Wait for it or cancel it first.",
  ERROR_MODEL_PULL_JOB_NOT_FOUND: "Mucaro no longer has a record of this download.",
  ERROR_MODEL_PULL_INTERNAL: "The download stopped because of an error inside Mucaro.",
  ERROR_MODEL_EXISTS: "A model with this name is already in the store. Choose another name, or tick “Replace”.",
  ERROR_MODEL_REF_INVALID: "The model name may use letters, digits, dots, dashes and underscores only.",
  ERROR_MODEL_STORE_DISK_FULL: "There is not enough free disk space for this model.",
  ERROR_MODEL_KIND_UNSUPPORTED: "This file is an add-on (a projector or adapter), not a model that can answer by itself.",
  ERROR_GGUF_VERSION_UNSUPPORTED: "This GGUF file uses a format version Mucaro's engine cannot read.",
  ERROR_OPERATOR_AUTH_REQUIRED: "This needs the local access token. Set it under “Local access token” below.",
  ERROR_BACKEND_UNREACHABLE: "Mucaro's local service is not reachable.",
};

// What the backend's own detail adds to the sentence. Two statuses come with a full sentence of their own, which would
// only repeat ours: for an ambiguous file only the list of matches is kept, and a malformed address needs nothing more.
function detailSuffix(status, detail) {
  if (!detail || detail === status || status === "ERROR_MODEL_PULL_SOURCE_INVALID") return "";
  if (status === "ERROR_MODEL_PULL_AMBIGUOUS") {
    const at = detail.indexOf("Matches:");
    return at >= 0 ? ` Matching files: ${detail.slice(at + "Matches:".length).trim()}` : "";
  }
  return ` (${detail})`;
}

/**
 * The sentence for one refusal: { status, detail } from a job, or an ApiError ({ status, message }). The backend's own
 * detail is appended when it adds something (the list of matching files, a name, a size); an unknown status shows it alone.
 */
export function pullErrorText(error) {
  if (!error) return "The download failed.";
  const status = String(error.status || "ERROR");
  const detail = String(error.detail ?? error.message ?? "").trim();
  const sentence = SENTENCES[status];
  if (!sentence) return detail ? `${status}: ${detail}` : status;
  const kept = KEEPS_PARTIAL.has(status) ? " What was downloaded so far is kept; start the same download again to continue." : "";
  return `${sentence}${kept}${detailSuffix(status, detail)}`;
}

/** Where a stored model came from, in words. */
export function originText(kind) {
  if (kind === "huggingface") return "downloaded from Hugging Face";
  if (kind === "local_import") return "added from a file on this computer";
  if (kind === "derived") return "made from another model";
  return kind ? String(kind) : "";
}
