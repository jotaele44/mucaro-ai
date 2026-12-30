// The engine and the model store as the backend reported them. A missing or malformed answer is "unknown" (null),
// never "empty": no loaded model and no stored model are facts that only a well-formed answer can state.
const isCount = (value) => Number.isSafeInteger(value) && value >= 0;
const isText = (value) => typeof value === "string" && value.length > 0;

/** GET /engine/ps as plain facts, or null when the answer cannot be trusted. */
export function runtimeSnapshot(payload) {
  if (payload?.status !== "ENGINE_PS_OK" || !Array.isArray(payload.loaded)) return null;
  const engine = payload.engine;
  if (!engine || typeof engine.available !== "boolean") return null;
  if (engine.status !== (engine.available ? "ENGINE_AVAILABLE" : "ENGINE_UNAVAILABLE")) return null;
  if (!Array.isArray(engine.reasons) || !engine.reasons.every(isText)) return null;
  // An available engine gives no reason; an unavailable one gives at least one.
  if (engine.available !== (engine.reasons.length === 0)) return null;
  const loaded = payload.loaded;
  const valid = (row) =>
    row && isText(row.model) && isText(row.role) && isText(row.digest) && typeof row.alive === "boolean" &&
    isCount(row.in_use) && (row.context_tokens === null || isCount(row.context_tokens)) && isCount(row.size_bytes) &&
    isCount(row.pid) && row.pid !== 0 && isText(row.started_at);
  if (!loaded.every(valid)) return null;
  // One process is one row: the same process listed twice means the answer is not a consistent snapshot.
  if (new Set(loaded.map((row) => `${row.pid}\0${row.started_at}`)).size !== loaded.length) return null;
  return {
    engineAvailable: engine.available,
    reasons: engine.reasons,
    registered: loaded.length,
    alive: loaded.filter((row) => row.alive).length,
    rows: loaded.map((row) => ({
      model: row.model,
      role: row.role,
      digest: row.digest,
      alive: row.alive,
      inUse: row.in_use,
      contextTokens: row.context_tokens,
      size: row.size_bytes,
      pid: row.pid,
      startedAt: row.started_at,
    })),
    memoryBudget: isCount(payload.memory_budget_bytes) ? payload.memory_budget_bytes : null,
    maxLoaded: isCount(payload.max_loaded) ? payload.max_loaded : null,
  };
}

/** GET /engine/models as the store's records and their counts, or null when the answer cannot be trusted. */
export function modelInventory(payload) {
  if (payload?.status !== "MODEL_STORE_OK" || !Array.isArray(payload.models) || !Array.isArray(payload.unreadable)) return null;
  const { models, unreadable } = payload;
  if (!models.every((model) => model && isText(model.ref) && typeof model.complete === "boolean")) return null;
  if (!unreadable.every((row) => row && isText(row.manifest) && isText(row.status))) return null;
  if (new Set(models.map((model) => model.ref)).size !== models.length) return null;
  const complete = models.filter((model) => model.complete).length;
  return { models, unreadable, complete, incomplete: models.length - complete, empty: models.length === 0 && unreadable.length === 0 };
}
