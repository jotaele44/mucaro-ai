import { test } from "node:test";
import assert from "node:assert/strict";
import { modelApiErrorText, modelApiStateText, parsePort, scopeText, whenText } from "../src/modelApi.js";

const state = (extra = {}) => ({ listening: false, enabled: false, available: true, unavailable_reason: null, error: null, port: 11435, address: "http://127.0.0.1:11435", ...extra });

test("each refusal has a sentence, and an unknown one keeps its status", () => {
  assert.match(modelApiErrorText({ status: "ERROR_MODEL_API_PORT_UNAVAILABLE", detail: "x" }), /already using that port/);
  assert.match(modelApiErrorText({ status: "ERROR_MODEL_API_KEY_NAME_IN_USE" }), /already has that name/);
  assert.match(modelApiErrorText({ status: "ERROR_VALIDATION", detail: "anything" }), /1024 to 65535/);
  assert.equal(modelApiErrorText({ status: "ERROR_SOMETHING_NEW", detail: "what happened" }), "ERROR_SOMETHING_NEW: what happened");
  assert.equal(modelApiErrorText({ status: "ERROR_SOMETHING_NEW" }), "ERROR_SOMETHING_NEW");
  assert.equal(modelApiErrorText(null), "That did not work.");
});

test("the state is said in words", () => {
  assert.equal(modelApiStateText(null), "");
  assert.match(modelApiStateText(state()), /^Off\. No other application/);
  assert.match(modelApiStateText(state({ listening: true, enabled: true })), /^On\..*http:\/\/127\.0\.0\.1:11435/);
  assert.match(modelApiStateText(state({ enabled: true })), /set to start with Mucaro/);
  assert.match(modelApiStateText(state({ error: { status: "ERROR_MODEL_API_PORT_UNAVAILABLE", detail: "x" } })), /failed: Another program/);
  assert.match(modelApiStateText(state({ available: false, unavailable_reason: "ERROR_MODEL_API_NOT_PERMITTED" })), /This edition/);
  assert.match(modelApiStateText(state({ available: false, unavailable_reason: "ERROR_MODEL_API_NOT_WITH_RELOAD" })), /reload mode/);
  assert.match(modelApiStateText(state({ available: false, unavailable_reason: "ERROR_OTHER" })), /not available here/);
});

test("what a key may do", () => {
  assert.equal(scopeText(["inference"]), "Can use models");
  assert.equal(scopeText(["inference", "manage"]), "Can use models, and copy and delete them");
  assert.equal(scopeText(["manage"]), "Can copy and delete models");
  assert.equal(scopeText(undefined), "Can use models");
});

test("ports and dates", () => {
  assert.equal(parsePort(" 11435 "), 11435);
  assert.equal(parsePort("1024"), 1024);
  for (const bad of ["", "80", "65536", "12a", "1.5", "-1", null, "123456"]) assert.equal(parsePort(bad), null, String(bad));
  assert.equal(whenText(null), "never");
  assert.equal(whenText("not a date", "unknown"), "unknown");
  assert.notEqual(whenText("2026-12-21T10:00:00Z"), "never");
});
