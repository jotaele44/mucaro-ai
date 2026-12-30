import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { autoLocalModel, isAutoLocal, modelSendOptions } from "../src/autoLocalModel.js";

test("the automatic choice names the built-in engine and carries no consent from another model", () => {
  assert.deepEqual(autoLocalModel(), { model_provider: "builtin_engine", model_name: null, allow_live: false, agent: false, vision: false, connectors: [] });
  assert.equal(isAutoLocal(autoLocalModel()), true);
  assert.equal(isAutoLocal({ ...autoLocalModel(), model_name: "chosen:latest" }), false);
  assert.equal(isAutoLocal({ model_provider: "openai_compatible_remote", model_name: null }), false);
  assert.equal(isAutoLocal(null), false);
});

test("the engine with proposed actions on is not called local only, and is sent as chosen", () => {
  const byHand = { ...autoLocalModel(), agent: true, connectors: ["remote-server"] };
  assert.equal(isAutoLocal(byHand), false);
  const defaults = { allow_live: false, allow_mock_fallback: true };
  assert.deepEqual(modelSendOptions(defaults, byHand), { ...defaults, ...byHand });
});

test("an automatic message never allows a remote model or the source-only fallback, whatever the defaults hold", () => {
  const sent = modelSendOptions({ allow_live: true, allow_mock_fallback: true, top_k: 5 }, { ...autoLocalModel(), allow_live: true });
  // backend/tests/test_auto_local_model.py sends these same three values and proves where they can lead.
  assert.equal(sent.model_provider, "builtin_engine");
  assert.equal(sent.allow_live, false);
  assert.equal(sent.allow_mock_fallback, false);
  assert.equal(sent.top_k, 5);
});

test("a model chosen by hand is sent as chosen", () => {
  const defaults = { allow_live: false, allow_mock_fallback: true, top_k: 5 };
  const remote = { model_provider: "openai_compatible_remote", model_name: "manual", allow_live: true };
  assert.deepEqual(modelSendOptions(defaults, remote), { ...defaults, ...remote });
});

test("chat messages are sent through these options", () => {
  const chat = readFileSync(new URL("../src/components/ChatView.jsx", import.meta.url), "utf8");
  assert.match(chat, /options: \{ \.\.\.modelSendOptions\(defaultOptions, chatModel\), system_offline/);
});
