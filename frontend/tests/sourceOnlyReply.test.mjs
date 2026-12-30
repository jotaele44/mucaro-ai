import test from "node:test";
import assert from "node:assert/strict";
import { deriveRun, noSourcesMessage, sourceOnlyLabel } from "../src/feed.js";

const view = (provider, extra = {}) => ({
  state: "COMPLETED",
  answer: "Some text",
  citations: [],
  final: { outcome: "ANSWERED", context_usage: provider ? { model: { provider } } : null },
  ...extra,
});
const MODELS = ["builtin_engine", "openai_compatible_local", "openai_compatible_remote", "anthropic"];

test("quoted source text from the built-in answerer is labelled as not a model reply", () => {
  const label = sourceOnlyLabel(view("mock", { citations: [{ chunk_id: "c1" }] }));
  assert.match(label, /^Not a model reply\./);
  assert.match(label, /text quoted from your sources/);
});

test("the built-in message shown when nothing matched is labelled, and does not claim to quote anything", () => {
  const label = sourceOnlyLabel(view("mock"));
  assert.match(label, /^Not a model reply\./);
  assert.doesNotMatch(label, /quote/);
});

test("the provider that answered decides, not the one the chat asked for", () => {
  const fellBack = view("mock", { options: { model_provider: "anthropic" } });
  assert.match(sourceOnlyLabel(fellBack), /^Not a model reply\./);
});

test("answers from a model, and answers with no recorded provider, are not labelled", () => {
  for (const provider of MODELS) assert.equal(sourceOnlyLabel(view(provider)), null, provider);
  assert.equal(sourceOnlyLabel(view(null)), null);
  assert.equal(sourceOnlyLabel(view("mock", { answer: "" })), null);
});

test("only an answer known to come from a model is called the model's own", () => {
  for (const provider of MODELS) assert.match(noSourcesMessage(view(provider)), /the model's own/, provider);
  assert.doesNotMatch(noSourcesMessage(view("mock")), /model/);
  assert.doesNotMatch(noSourcesMessage(view(null)), /model/);
  assert.match(noSourcesMessage(view(null)), /not cited/);
});

test("the label is read from a run's own events, and only once the run has finished", () => {
  const run = { run_id: "r1", state: "RUNNING" };
  const events = [
    { seq: 1, type: "text_delta", data: { text: "Quoted text" } },
    { seq: 2, type: "citation", data: { chunk_id: "c1" } },
  ];
  assert.equal(sourceOnlyLabel(deriveRun(run, events)), null, "nothing is claimed while the run is going");
  const final = { seq: 3, type: "final", data: { outcome: "ANSWERED", context_usage: { model: { provider: "mock" } } } };
  assert.match(sourceOnlyLabel(deriveRun({ ...run, state: "COMPLETED" }, [...events, final])), /text quoted from your sources/);
});
