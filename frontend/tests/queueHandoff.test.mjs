import test from "node:test";
import assert from "node:assert/strict";
import { queueAwaitingStart, queueRecheckDelay } from "../src/feed.js";

const runs = (...states) => states.map((state, index) => ({ run_id: `r${index}`, state }));

test("a queue with nothing running is waiting for the service to start it", () => {
  assert.equal(queueAwaitingStart(runs("COMPLETED", "QUEUED")), true);
  assert.equal(queueAwaitingStart(runs("CANCELLED", "QUEUED", "QUEUED")), true);
  assert.equal(queueAwaitingStart(runs("QUEUED")), true);
});

test("a queue behind a run that holds the chat is not re-read", () => {
  for (const holder of ["RUNNING", "AWAITING_APPROVAL", "AWAITING_INPUT", "PAUSED"]) {
    assert.equal(queueAwaitingStart(runs("COMPLETED", holder, "QUEUED")), false, holder);
  }
});

test("no queue means nothing to wait for", () => {
  assert.equal(queueAwaitingStart(runs("COMPLETED", "FAILED")), false);
  assert.equal(queueAwaitingStart([]), false);
  assert.equal(queueAwaitingStart(null), false);
});

test("re-reads back off and then stop", () => {
  const delays = [];
  for (let attempt = 0; queueRecheckDelay(attempt) != null; attempt += 1) delays.push(queueRecheckDelay(attempt));
  assert.deepEqual(delays.slice(0, 5), [250, 500, 1000, 2000, 4000]);
  assert.equal(delays.length, 12);
  assert.ok(delays.every((delay, index) => index === 0 || delay >= delays[index - 1]));
  const total = delays.reduce((sum, delay) => sum + delay, 0);
  assert.ok(total >= 25000 && total <= 40000, `total ${total}`);
  assert.equal(queueRecheckDelay(12), null);
  assert.equal(queueRecheckDelay(-1), null);
});
