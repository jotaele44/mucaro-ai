import { test } from "node:test";
import assert from "node:assert/strict";
import { notificationsFor } from "../src/notifications.js";

const row = (id, activity, title = `Chat ${id}`) => ({ conversation_id: id, title, activity });

test("a chat that starts waiting on the person is announced once", () => {
  const rows = [row("a", { state: "RUNNING" })];
  const notes = notificationsFor(rows, { a: { state: "AWAITING_APPROVAL" } });
  assert.deepEqual(notes, [{ conversationId: "a", tag: "a:AWAITING_APPROVAL", title: "Chat a", body: "Chat a needs your approval." }]);
  assert.deepEqual(notificationsFor([row("a", { state: "AWAITING_APPROVAL" })], { a: { state: "AWAITING_APPROVAL" } }), []);
});

test("a newly finished run is announced with how it ended", () => {
  const rows = [row("a", { state: "RUNNING", last_finished_run_id: "r1", last_finished_state: "COMPLETED" })];
  const done = notificationsFor(rows, { a: { state: "IDLE", last_finished_run_id: "r2", last_finished_state: "COMPLETED" } });
  assert.equal(done[0].body, "Chat a finished.");
  const failed = notificationsFor(rows, { a: { state: "IDLE", last_finished_run_id: "r2", last_finished_state: "FAILED" } });
  assert.equal(failed[0].body, "Chat a failed.");
  assert.deepEqual(notificationsFor(rows, { a: { state: "IDLE", last_finished_run_id: "r1", last_finished_state: "COMPLETED" } }), []);
});

test("a chat the page has not listed yet (a scheduled run) is still announced", () => {
  const notes = notificationsFor([], { s: { state: "IDLE", last_finished_run_id: "r9", last_finished_state: "COMPLETED" } });
  assert.equal(notes[0].body, "A chat finished.");
  const named = notificationsFor([], { s: { state: "AWAITING_APPROVAL" } }, { s: "Scheduled: Morning check" });
  assert.equal(named[0].body, "Scheduled: Morning check needs your approval.");
  assert.deepEqual(notificationsFor([], null), []);
});
