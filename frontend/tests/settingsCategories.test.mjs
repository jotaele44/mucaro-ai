// Settings shows one category at a time, so a setting outside every pane, or in a pane no button opens, would be lost.
// The page is rendered to HTML here; clicking, typing and focus are checked in qa/rendered/rendered_qa.mjs.
import test, { after, before } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";
import { SETTINGS_CATEGORIES, searchSettings } from "../src/settingsCategories.js";

const ROOT = path.join(path.dirname(fileURLToPath(import.meta.url)), "..");
const PAGE = "/src/components/workspaces/SettingsWorkspace.jsx";
const ids = (query) => searchSettings(query).map((row) => row.id);

// Every setting the page had as one flat list, in its order.
const SETTINGS = [
  "Default model for new chats", "Models on this device", "Other applications on this computer", "Voice input", "Connectors",
  "Notifications", "Strategy", "Show Mucarito", "Local access token", "What works offline",
];

let server;
let html;
let panes;

before(async () => {
  // The little of a browser that api.js reads while the page renders; no request is made.
  globalThis.window = { location: { hash: "", hostname: "localhost", protocol: "http:", pathname: "/", search: "" } };
  server = await createServer({ root: ROOT, configFile: false, logLevel: "error", appType: "custom", server: { middlewareMode: true, hmr: false, ws: false, watch: null }, optimizeDeps: { noDiscovery: true } });
  const { createElement } = await import("react");
  const { renderToStaticMarkup } = await import("react-dom/server");
  const { SettingsWorkspace } = await server.ssrLoadModule(PAGE);
  html = renderToStaticMarkup(createElement(SettingsWorkspace, {
    options: { retrieval_strategy: "hybrid" }, onOptionsChange() {}, announce() {}, companionShown: true, onShowCompanion() {},
  }));
  panes = new Map(html.split(/<section (?=class="settings-pane")/).slice(1).map((part) => [/data-settings-pane="([^"]+)"/.exec(part)[1], part]));
});
after(async () => {
  delete globalThis.window;
  await server?.close();
});

test("each category has one pane, and the first is the only one showing", () => {
  assert.deepEqual([...panes.keys()], SETTINGS_CATEGORIES.map((row) => row.id));
  const showing = [...panes].filter(([, part]) => !/^[^>]*\shidden=""/.test(part)).map(([id]) => id);
  assert.deepEqual(showing, ["models"]);
});

test("every setting is in exactly one category", () => {
  assert.deepEqual(SETTINGS_CATEGORIES.flatMap((row) => row.settings).sort(), [...SETTINGS].sort());
});

test("every setting is rendered in the pane of the category that names it, and in no other", () => {
  const source = readFileSync(path.join(ROOT, PAGE), "utf8");
  for (const { id, settings } of SETTINGS_CATEGORIES) {
    for (const name of settings) {
      if (name === "What works offline") {
        // Shown once the service has answered, which it has not here.
        const pane = source.slice(source.indexOf('{...pane("access")}'));
        assert.ok(pane.includes(`<summary>${name}</summary>`), name);
        continue;
      }
      const holders = [...panes].filter(([, part]) => part.includes(`<legend>${name}</legend>`) || part.includes(`<span>${name}</span>`)).map(([key]) => key);
      assert.deepEqual(holders, [id], name);
    }
  }
});

test("the search box, the categories and each pane have names", () => {
  assert.match(html, /<nav [^>]*aria-label="Settings categories"/);
  assert.match(html, /<label [^>]*><span>Search settings<\/span><input type="search"/);
  for (const { id, label } of SETTINGS_CATEGORIES) {
    assert.match(html, new RegExp(`<button type="button"[^>]*>${label}</button>`));
    assert.ok(/^[^>]*/.exec(panes.get(id))[0].includes(`aria-label="${label}"`), label);
  }
  assert.equal(html.match(/aria-current="true"/g).length, 1);
});

test("every setting is found by the name shown on the page", () => {
  for (const { id, settings } of SETTINGS_CATEGORIES) {
    for (const name of settings) assert.ok(ids(name).includes(id), name);
  }
});

test("search ignores case, accents and spacing, and needs every word", () => {
  assert.deepEqual(ids("  MICROPHONE "), ["voice"]);
  assert.deepEqual(ids("Múcarito"), ["companion"]);
  assert.deepEqual(ids("token access"), ["access"]);
  assert.deepEqual(ids("token owl"), []);
  assert.equal(ids("").length, SETTINGS_CATEGORIES.length);
  assert.equal(ids(null).length, SETTINGS_CATEGORIES.length);
});

test("a search with no match returns nothing", () => {
  assert.deepEqual(ids("not-a-setting"), []);
});
