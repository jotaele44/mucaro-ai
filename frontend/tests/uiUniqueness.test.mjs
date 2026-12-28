// INV-022 (in part): each user-facing function has one home in the interface. These checks read the source, so a
// second settings page, a second copy of the run-mode vocabulary or a second per-message action surface fails here.
// Not covered: the Workbench compiles execution plans outside a conversation's Plan mode; whether that is a second
// planning surface is an open product decision, so this file does not claim planning uniqueness.
import test from "node:test";
import assert from "node:assert/strict";
import { readdirSync, readFileSync, statSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const SRC = path.join(path.dirname(fileURLToPath(import.meta.url)), "..", "src");

function sources(dir = SRC) {
  return readdirSync(dir).flatMap((name) => {
    const full = path.join(dir, name);
    if (statSync(full).isDirectory()) return sources(full);
    return /\.(jsx?|mjs)$/.test(name) ? [{ file: path.relative(SRC, full), text: readFileSync(full, "utf-8") }] : [];
  });
}

const files = sources();
const where = (pattern) => files.filter(({ text }) => pattern.test(text)).map(({ file }) => file).sort();
const count = (pattern) => files.reduce((sum, { text }) => sum + (text.match(new RegExp(pattern.source, "g")) || []).length, 0);

test("the source tree is read", () => {
  assert.ok(files.length > 20, `${files.length} files`);
});

test("settings has one page and one navigation entry", () => {
  assert.equal(count(/\{\s*id:\s*"settings"/), 1, "navigation entries with id settings");
  assert.equal(count(/<SettingsWorkspace\b/), 1, "places that render the settings page");
  assert.deepEqual(where(/export function \w*Settings\w*Workspace\b/), [path.join("components", "workspaces", "SettingsWorkspace.jsx")]);
});

test("the run-mode vocabulary, Plan included, is defined once", () => {
  assert.deepEqual(where(/\bMODE_LABEL\s*=/), ["modes.js"]);
  assert.deepEqual(where(/\bPlanningGate\b/), [], "the removed planning gate stays removed");
});

test("per-message actions have one definition", () => {
  const home = path.join("components", "MessageActions.jsx");
  for (const label of ["Copy message text", "Edit message", "Read message aloud", "Save answer as a file", "Share answer"]) {
    assert.deepEqual(where(new RegExp(`"${label}"`)), [home], label);
  }
  assert.deepEqual(where(/speechSynthesis\.speak\(/), [home], "speech is started from one place");
  assert.equal(count(/export function MessageActions\b/), 1);
});

test("navigation overlay breakpoint has matching state and layout contracts", () => {
  const state = readFileSync(path.join(SRC, "sidebarState.js"), "utf-8");
  const css = readFileSync(path.join(SRC, "styles.css"), "utf-8");
  const query = state.match(/const MOBILE_QUERY = "(\(max-width: [^"]+\))";/)?.[1];
  assert.ok(query, "sidebar mobile query must be explicit");
  const rule = css.indexOf(`@media ${query} {`);
  assert.ok(rule >= 0, "the same mobile query must own responsive layout");
  const close = css.indexOf(".sidebar-close", rule);
  assert.ok(close > rule && close < css.indexOf("@media", rule + 1), "close navigation must be visible in the mobile layout");
});
