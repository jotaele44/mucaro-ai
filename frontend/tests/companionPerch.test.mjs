import test from "node:test";
import assert from "node:assert/strict";
import { agentMood, chatMood, perchOrder, perchVisible } from "../src/companionPerch.js";

const box = (left, top, width, height) => ({ left, top, width, height, right: left + width, bottom: top + height });

test("the owl perches by the brand on every page but Agent and Home", () => {
  for (const view of ["chat", "gis", "settings"]) {
    assert.deepEqual(perchOrder({ view, mobile: false, sidebarOpen: true }), ["chat", "bar"], view);
    assert.deepEqual(perchOrder({ view, mobile: false, sidebarOpen: false }), ["bar"], view);
  }
  assert.deepEqual(perchOrder({ view: "home", mobile: false, sidebarOpen: true }), []);
});

test("the Agent page has its own perch and falls back to the brand", () => {
  assert.deepEqual(perchOrder({ view: "agent", mobile: false, sidebarOpen: true }), ["agent", "chat", "bar"]);
  assert.deepEqual(perchOrder({ view: "agent", mobile: true, sidebarOpen: false }), ["agent", "bar"]);
});

test("on a phone the sidebar covers the page and is never a perch", () => {
  assert.deepEqual(perchOrder({ view: "chat", mobile: true, sidebarOpen: true }), ["bar"]);
});

test("a perch counts only while its middle is in view", () => {
  const page = box(0, 0, 390, 844);
  const scroller = box(0, 56, 390, 788);
  assert.equal(perchVisible(box(200, 90, 54, 28), [page, scroller]), true);
  assert.equal(perchVisible(box(200, 30, 54, 28), [page, scroller]), false, "scrolled under the top bar");
  assert.equal(perchVisible(box(-280, 40, 54, 28), [page]), false, "in a sidebar that slid away");
  assert.equal(perchVisible(box(0, 0, 0, 0), [page]), false, "not laid out");
  assert.equal(perchVisible(null, [page]), false);
});

test("moods report confirmed state only", () => {
  assert.equal(chatMood({ error: new Error("x"), working: true }), "failed");
  assert.equal(chatMood({ working: true, runState: "RUNNING" }), "working");
  assert.equal(chatMood({ working: false, runState: "RUNNING" }), "waiting", "a run without a confirmed stream is not shown as work");
  assert.equal(chatMood({ runState: "AWAITING_APPROVAL" }), "notify");
  assert.equal(chatMood({ waiting: true, ended: "joy" }), "waiting");
  assert.equal(chatMood({ ended: "joy" }), "joy");
  assert.equal(chatMood({}), "idle");
  assert.equal(agentMood({ agent_state: "NEEDS_YOU" }), "notify");
  assert.equal(agentMood({ agent_state: "WORKING" }), "working");
  assert.equal(agentMood({ agent_state: "IDLE" }), "idle");
  assert.equal(agentMood(null), "idle");
});
