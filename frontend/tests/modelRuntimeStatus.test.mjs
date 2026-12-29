import { test } from "node:test";
import assert from "node:assert/strict";
import { modelInventory, runtimeSnapshot } from "../src/modelRuntimeStatus.js";

const empty = {
  status: "ENGINE_PS_OK",
  engine: { status: "ENGINE_AVAILABLE", available: true, bundled: true, reasons: [] },
  loaded: [],
  max_loaded: 1,
  keep_alive_seconds: 300,
  memory_budget_bytes: 1024,
};
const row = {
  model: "test:latest",
  role: "generation",
  digest: `sha256:${"a".repeat(64)}`,
  alive: true,
  pid: 123,
  started_at: "2026-12-23T00:00:00Z",
  size_bytes: 2048,
  context_tokens: 4096,
  in_use: 1,
  unloads_in_seconds: null,
};

test("an engine with nothing loaded is a fact, distinct from an unavailable engine and from an unknown one", () => {
  assert.equal(runtimeSnapshot(empty).alive, 0);
  assert.equal(runtimeSnapshot(empty).engineAvailable, true);
  const unavailable = runtimeSnapshot({ ...empty, engine: { ...empty.engine, status: "ENGINE_UNAVAILABLE", available: false, reasons: ["ENGINE_BINARY_NOT_FOUND"] } });
  assert.equal(unavailable.alive, 0);
  assert.equal(unavailable.engineAvailable, false);
  assert.deepEqual(unavailable.reasons, ["ENGINE_BINARY_NOT_FOUND"]);
  const unknown = [
    null,
    {},
    { ...empty, status: "FAILED" },
    { ...empty, loaded: undefined },
    { ...empty, engine: undefined },
    { ...empty, engine: { ...empty.engine, available: "yes" } },
    { ...empty, engine: { ...empty.engine, status: "ENGINE_UNAVAILABLE" } },
    { ...empty, engine: { ...empty.engine, reasons: ["ENGINE_BINARY_NOT_FOUND"] } },
    { ...empty, engine: { status: "ENGINE_UNAVAILABLE", available: false, reasons: [] } },
    { ...empty, engine: { ...empty.engine, reasons: [""] } },
  ];
  for (const payload of unknown) assert.equal(runtimeSnapshot(payload), null, JSON.stringify(payload));
});

test("loaded model processes are reported as the engine listed them", () => {
  const second = { ...row, role: "embedding", pid: 124, context_tokens: null, alive: false, in_use: 0 };
  const snapshot = runtimeSnapshot({ ...empty, loaded: [row, second], memory_budget_bytes: null, max_loaded: -1 });
  assert.equal(snapshot.registered, 2);
  assert.equal(snapshot.alive, 1);
  assert.equal(snapshot.memoryBudget, null);
  assert.equal(snapshot.maxLoaded, null);
  assert.deepEqual(snapshot.rows[0], {
    model: "test:latest", role: "generation", digest: row.digest, alive: true, inUse: 1, contextTokens: 4096, size: 2048, pid: 123, startedAt: row.started_at,
  });
  assert.equal(snapshot.rows[1].alive, false);
  assert.equal(snapshot.rows[1].contextTokens, null);
});

test("a malformed or repeated process row makes the whole answer unknown", () => {
  const bad = [
    [row, row],
    [null],
    [{ ...row, alive: 1 }],
    [{ ...row, size_bytes: -1 }],
    [{ ...row, pid: 0 }],
    [{ ...row, pid: "123" }],
    [{ ...row, in_use: 1.5 }],
    [{ ...row, context_tokens: undefined }],
    [{ ...row, model: "" }],
    [{ ...row, digest: undefined }],
    [{ ...row, started_at: null }],
  ];
  for (const loaded of bad) assert.equal(runtimeSnapshot({ ...empty, loaded }), null, JSON.stringify(loaded));
});

test("an empty store is a fact; unreadable or missing records never read as empty", () => {
  const basic = { status: "MODEL_STORE_OK", models: [], unreadable: [] };
  assert.equal(modelInventory(basic).empty, true);
  const unreadable = modelInventory({ ...basic, unreadable: [{ manifest: "local/broken/latest", status: "ERROR_MODEL_MANIFEST_INVALID" }] });
  assert.equal(unreadable.empty, false);
  assert.equal(unreadable.unreadable.length, 1);
  const mixed = modelInventory({ ...basic, models: [{ ref: "local/missing:latest", complete: false }, { ref: "local/complete:latest", complete: true }] });
  assert.equal(mixed.complete, 1);
  assert.equal(mixed.incomplete, 1);
  assert.equal(mixed.empty, false);
  const unknown = [
    null,
    {},
    { ...basic, status: "FAILED" },
    { ...basic, models: undefined },
    { ...basic, unreadable: null },
    { ...basic, models: [{ ref: "a" }] },
    { ...basic, models: [{ ref: "a", complete: true }, { ref: "a", complete: true }] },
    { ...basic, unreadable: [{ manifest: "local/broken/latest" }] },
  ];
  for (const payload of unknown) assert.equal(modelInventory(payload), null, JSON.stringify(payload));
});
