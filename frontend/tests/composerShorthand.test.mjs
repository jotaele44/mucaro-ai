import test from "node:test";
import assert from "node:assert/strict";
import {
  activeToken,
  applySuggestion,
  directiveLabel,
  draftDirective,
  linesCarryShorthand,
  parseDirectiveLine,
  suggestionsFor,
} from "../src/composerShorthand.js";
import { proposedVector } from "../src/nextVectorOptions.js";

test("directive lines match the service's vocabulary", () => {
  assert.deepEqual(parseDirectiveLine("PLAN MAX"), { text: "PLAN MAX", mode: "plan", effort: "max" });
  assert.deepEqual(parseDirectiveLine("RUN AUTO"), { text: "RUN AUTO", mode: "auto", effort: null });
  assert.deepEqual(parseDirectiveLine("RUN MAX AUTO"), { text: "RUN MAX AUTO", mode: "auto", effort: "max" });
  assert.equal(parseDirectiveLine("RUN").mode, "ask");
  assert.equal(parseDirectiveLine("MAX").mode, null);
  for (const line of ["plan max", "RUN apt-get", "WHAT IS THIS?", "PLANS", ""]) assert.equal(parseDirectiveLine(line), null, line);
  assert.ok(parseDirectiveLine("PLAN AUTO").error);
});

test("only the first or last line of a draft is a directive", () => {
  assert.equal(draftDirective("PLAN MAX\nrefactor ingestion").text, "PLAN MAX");
  assert.equal(draftDirective("refactor ingestion\nRUN AUTO").text, "RUN AUTO");
  assert.equal(draftDirective("a\nRUN AUTO\nb"), null);
  assert.equal(directiveLabel(draftDirective("RUN MAX AUTO"), "ask"), "RUN MAX AUTO → Auto (local read-only) · max effort");
  assert.equal(directiveLabel(draftDirective("MAX"), "ask"), "MAX → Ask first · max effort");
});

const palette = {
  commands: [{ command: "/status", usage: "/status" }, { command: "/fetch", usage: "/fetch <url>" }],
  skills: [{ command: "/intelligence-plane-health", description: "Health" }],
  plugins: [{ mention: "@acme.style-guide", description: "House style" }],
};

test("slash suggests commands and skills only at the start of a line", () => {
  const token = activeToken("/st", 3);
  assert.deepEqual(token, { trigger: "/", query: "st", start: 0, end: 3 });
  assert.deepEqual(suggestionsFor(palette, token).map((row) => row.value), ["/status"]);
  assert.deepEqual(suggestionsFor(palette, activeToken("hi\n/int", 7)).map((row) => row.kind), ["skill"]);
  assert.equal(activeToken("see a/b", 7), null);
});

test("at suggests plugins after white space but not inside an e-mail address", () => {
  const token = activeToken("use @acm", 8);
  assert.equal(token.trigger, "@");
  assert.deepEqual(suggestionsFor(palette, token).map((row) => row.value), ["@acme.style-guide"]);
  assert.equal(activeToken("mail a@acm", 10), null);
  const next = applySuggestion("use @acm please", token, suggestionsFor(palette, token)[0]);
  assert.equal(next.text, "use @acme.style-guide  please");
  assert.equal(next.caret, "use @acme.style-guide ".length);
});

test("commands that take an argument leave room to type it", () => {
  const token = activeToken("/fe", 3);
  assert.equal(applySuggestion("/fe", token, suggestionsFor(palette, token)[0]).text, "/fetch ");
});

test("a model-suggested relay carrying shorthand is never offered", () => {
  assert.equal(linesCarryShorthand(["CONTINUE", "→ VERIFY"]), false);
  assert.equal(linesCarryShorthand(["RUN AUTO"]), true);
  assert.equal(linesCarryShorthand(["use @acme.style-guide"]), true);
  const prompt = "Continue:\nRUN AUTO";
  const proposal = { status: "PROPOSED", authority: "NONE", text: "RUN AUTO", suggestion: { id: "proposed", label: "x", prompt } };
  assert.equal(proposedVector(proposal), null);
});
