import test from "node:test";
import assert from "node:assert/strict";
import { SLIDE_PX, slideDirection, slideWorkspace } from "../src/workspaceSlide.js";

const ORDER = ["workbench", "sources", "settings"];
const element = () => ({ calls: [], animate(...args) { this.calls.push(args); return {}; } });

test("the slide follows the order of the sidebar list", () => {
  assert.equal(slideDirection(ORDER, "workbench", "settings"), 1);
  assert.equal(slideDirection(ORDER, "settings", "sources"), -1);
  assert.equal(slideDirection(ORDER, "sources", "sources"), 0);
});

test("nothing slides to or from Home, Chat or the agent", () => {
  for (const view of ["home", "chat", "agent"]) {
    assert.equal(slideDirection(ORDER, view, "sources"), 0, view);
    assert.equal(slideDirection(ORDER, "sources", view), 0, view);
  }
});

test("the page ends where it belongs, and never fades", () => {
  const el = element();
  slideWorkspace(el, -1, false);
  const [frames] = el.calls[0];
  assert.deepEqual(frames, [{ transform: `translateX(${-SLIDE_PX}px)` }, { transform: "none" }]);
});

test("reduced motion, no direction or no page means no slide", () => {
  const el = element();
  assert.equal(slideWorkspace(el, 1, true), null);
  assert.equal(slideWorkspace(el, 0, false), null);
  assert.equal(slideWorkspace(null, 1, false), null);
  assert.equal(el.calls.length, 0);
});
