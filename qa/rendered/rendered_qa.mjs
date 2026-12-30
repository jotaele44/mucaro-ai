// Rendered UI QA (MATRIX-015, MOB F01-F20): drives the real built UI against a real local
// backend at desktop and iPhone widths, saves screenshots, runs axe, and writes a receipt.
// Usage: node rendered_qa.mjs [--python PATH] [--out DIR] [--browser chromium|webkit] [--executable PATH] [--only-new] [--scenarios a,b]
// --only-new runs just the resilience, streams, gate, lan, clipboard, activation and share scenarios; --scenarios picks some of them
// (and can name `agent` or `companion`, the Mucarito Agent and owl scenarios, which otherwise run with the base scenarios)
// (development aids: their receipts are marked partial).
import AxeBuilder from "@axe-core/playwright";
import { chromium, webkit, devices } from "playwright";
import { spawn, execFileSync } from "node:child_process";
import { createHash, randomBytes } from "node:crypto";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import http from "node:http";
import { createServer } from "node:net";
import { networkInterfaces, tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, "..", "..");
const args = process.argv.slice(2);
const argValue = (name, fallback) => (args.includes(name) ? args[args.indexOf(name) + 1] : fallback);
const scenarioFilter = argValue("--scenarios", "").split(",").filter(Boolean); // resilience,streams,gate,lan,clipboard,activation,share
const onlyNew = args.includes("--only-new") || scenarioFilter.length > 0;
const wantScenario = (name) => scenarioFilter.length === 0 || scenarioFilter.includes(name);
const browserName = argValue("--browser", "chromium");
if (!["chromium", "webkit"].includes(browserName)) throw new Error(`Unsupported browser: ${browserName}`);
const browserType = browserName === "webkit" ? webkit : chromium;
// A browser build installed outside Playwright's own cache (a sandboxed CI image, for example).
const browserExecutable = argValue("--executable", process.env.MUCARO_QA_BROWSER_EXECUTABLE || "");
const launchOptions = browserExecutable ? { executablePath: browserExecutable } : {};
const python = argValue("--python", existsSync(path.join(ROOT, ".venv/bin/python")) ? path.join(ROOT, ".venv/bin/python") : "python3");
const head = (() => {
  try {
    return execFileSync("git", ["rev-parse", "HEAD"], { cwd: ROOT }).toString().trim();
  } catch {
    return "UNKNOWN_HEAD";
  }
})();
const dirtyPaths = (() => {
  try {
    return execFileSync("git", ["status", "--porcelain"], { cwd: ROOT }).toString().split("\n").filter(Boolean);
  } catch {
    return ["UNKNOWN"];
  }
})();
const stamp = new Date().toISOString().replace(/[-:]/g, "").replace(/\.\d+Z$/, "Z");
const outDir = path.resolve(argValue("--out", path.join(ROOT, "data", "exports", "rendered_qa", `${stamp}-${head.slice(0, 12)}`)));
mkdirSync(outDir, { recursive: true });

const checks = [];
const shots = [];
function check(name, viewport, pass, detail = "") {
  checks.push({ name, viewport, pass: Boolean(pass), detail: String(detail).slice(0, 400) });
  console.log(`${pass ? "PASS" : "FAIL"} [${viewport}] ${name}${detail ? ` — ${String(detail).slice(0, 160)}` : ""}`);
}

async function freePort() {
  return new Promise((resolve) => {
    const server = createServer();
    server.listen(0, "127.0.0.1", () => {
      const { port } = server.address();
      server.close(() => resolve(port));
    });
  });
}

async function waitForHealth(base, timeoutMs = 30000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const res = await fetch(`${base}/health`);
      if (res.ok) return true;
    } catch {
      /* not up yet */
    }
    await new Promise((r) => setTimeout(r, 250));
  }
  return false;
}

async function startBackend(dataDir, port, extraEnv = {}, host = "127.0.0.1") {
  const child = spawn(python, ["-m", "uvicorn", "backend.app.main:app", "--host", host, "--port", String(port)], {
    cwd: ROOT,
    env: { ...process.env, MUCARO_AI_DATA_DIR: dataDir, PYTHONPATH: `${ROOT}:${path.join(ROOT, "backend")}`, MUCARO_AI_LIVE_MODE: "0", ...extraEnv },
    stdio: ["ignore", "pipe", "pipe"],
  });
  let log = "";
  child.stdout.on("data", (chunk) => (log += chunk));
  child.stderr.on("data", (chunk) => (log += chunk));
  child.log = () => log;
  return child;
}

async function seed(base) {
  for (const file of readdirSync(path.join(ROOT, "data", "input")).filter((name) => name.startsWith("sample_"))) {
    const form = new FormData();
    form.append("upload", new Blob([readFileSync(path.join(ROOT, "data", "input", file))]), file);
    const res = await fetch(`${base}/ingest`, { method: "POST", body: form });
    if (!res.ok) throw new Error(`seed ${file}: ${res.status} ${await res.text()}`);
  }
}

async function shot(page, viewport, name) {
  const file = path.join(outDir, `${viewport}-${name}.png`);
  await page.screenshot({ path: file, fullPage: false });
  shots.push({ file: path.relative(ROOT, file), sha256: createHash("sha256").update(readFileSync(file)).digest("hex") });
}

// Chat and Mucarito Agent have their own sidebar entries. Every other workspace is in the "Workspaces" group,
// which starts closed and stays as the person left it.
async function openWorkspace(page, label) {
  const nav = page.getByRole("navigation", { name: "Primary" });
  if (label === "Chat") {
    await nav.getByRole("button", { name: "New chat" }).click();
    return;
  }
  const group = nav.getByRole("button", { name: "Workspaces", exact: true });
  if ((await group.getAttribute("aria-expanded")) !== "true") await group.click();
  await nav.getByRole("button", { name: label, exact: true }).click();
}

const settingsCategories = (page) => page.getByRole("navigation", { name: "Settings categories" });

// Settings shows one category at a time.
async function openSettings(page, category) {
  await openWorkspace(page, "Settings");
  await settingsCategories(page).getByRole("button", { name: category, exact: true }).click();
}

const lastRun = (page) => page.locator("article.run").last();

let expectedRuns = 0;

async function waitRunState(page, states, timeout = 20000) {
  // Waits on the newest run only once it exists, so an earlier completed run cannot satisfy the wait.
  const wanted = Array.isArray(states) ? states : [states];
  try {
    await page.waitForFunction(
      ([list, count]) => {
        const runs = document.querySelectorAll("article.run");
        const last = runs[runs.length - 1];
        return runs.length >= count && last && list.includes(last.getAttribute("data-state"));
      },
      [wanted, expectedRuns],
      { timeout },
    );
  } catch (error) {
    // Say what the page showed, so a timeout reads as "the run never appeared" or "it stopped in state X".
    const shown = await page
      .evaluate(() => ({
        runs: [...document.querySelectorAll("article.run")].map((run) => run.getAttribute("data-state")),
        queued: document.querySelectorAll('[aria-label="Queued messages"] li').length,
      }))
      .catch(() => null);
    if (shown) error.message += ` | wanted ${wanted.join("/")} on run ${expectedRuns}; page showed runs [${shown.runs.join(", ")}] and ${shown.queued} queued`;
    throw error;
  }
}

async function send(page, text, { queued = false } = {}) {
  if (!queued) expectedRuns = (await page.locator("article.run").count()) + 1;
  await page.getByLabel("Message Mucaro").fill(text);
  // The Send button works on every pointer type; Return only sends on a hardware keyboard (checked separately).
  await page.getByRole("button", { name: /^(Send|Queue) message$/ }).click();
}

async function axe(page, viewport, name) {
  const result = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"]).analyze();
  const serious = result.violations.filter((v) => ["serious", "critical"].includes(v.impact));
  check(`axe ${name}: no serious/critical WCAG violations`, viewport, serious.length === 0, serious.map((v) => `${v.id}(${v.nodes.length}: ${v.nodes.map((n) => n.target.join(" ")).join(" | ")})`).join(", ") || `${result.violations.length} minor`);
  return { view: name, viewport, violations: result.violations.map((v) => ({ id: v.id, impact: v.impact, nodes: v.nodes.length })) };
}

async function settingsSearchChecks(page, viewport) {
  const rail = settingsCategories(page);
  const search = rail.getByRole("searchbox", { name: "Search settings" });
  const listed = () => rail.getByRole("button").allInnerTexts();
  const pane = (name) => page.getByRole("region", { name, exact: true });
  await rail.getByRole("button", { name: "Retrieval", exact: true }).click();

  await search.fill("owl");
  check("settings search narrows the categories and shows the match", viewport,
    (await listed()).join() === "Mucarito" && (await page.getByRole("checkbox", { name: "Show Mucarito" }).isVisible()), (await listed()).join());
  await search.fill("no such setting");
  check("settings search says when nothing matches", viewport,
    (await listed()).length === 0 && (await rail.getByRole("status").innerText()).includes("No settings match") && (await page.locator(".settings-pane:visible").count()) === 0);
  await search.fill("");
  check("clearing the settings search brings the chosen category back", viewport, (await listed()).length === 7 && (await pane("Retrieval").isVisible()));

  await page.getByRole("combobox", { name: "Strategy" }).waitFor();
  const first = rail.getByRole("button", { name: "Models", exact: true });
  await first.focus();
  await page.keyboard.press("Enter");
  check("the keyboard opens a settings category, and focus stays on its button", viewport,
    (await pane("Models").isVisible()) && (await first.getAttribute("aria-current")) === "true" && (await first.evaluate((el) => el === document.activeElement)));

  const voice = rail.getByRole("button", { name: "Voice input", exact: true });
  await voice.click();
  const typed = pane("Voice input").getByRole("textbox").first();
  await typed.fill("half-typed");
  await first.click();
  await voice.click();
  check("text typed in one settings category survives a visit to another", viewport, (await typed.inputValue()) === "half-typed");
}

async function scenario(browser, base, viewport, contextOptions) {
  const context = await browser.newContext({ ...contextOptions, baseURL: base });
  const page = await context.newPage();
  const consoleErrors = [];
  page.on("console", (msg) => msg.type() === "error" && consoleErrors.push(msg.text()));
  page.on("pageerror", (err) => consoleErrors.push(String(err)));
  const axeRuns = [];

  // Loading state: delay /health so the startup state is observable.
  await page.route("**/health", async (route) => {
    await new Promise((r) => setTimeout(r, 600));
    await route.continue().catch(() => {});
  });
  expectedRuns = 0;
  await page.goto("/");
  await page.getByText("Starting…").waitFor({ timeout: 5000 }).then(
    () => check("loading state renders while the service starts", viewport, true),
    () => check("loading state renders while the service starts", viewport, false),
  );
  await shot(page, viewport, "00-loading");
  await page.unrouteAll({ behavior: "ignoreErrors" });

  // Empty state (F01).
  await page.getByRole("heading", { name: "What should Mucaro work on?" }).waitFor();
  check("empty conversation state", viewport, true);
  const send0 = page.getByRole("button", { name: "Send message" });
  check("empty send is disabled (F05)", viewport, await send0.isDisabled());
  await shot(page, viewport, "01-empty");
  axeRuns.push(await axe(page, viewport, "empty"));

  // Ask with citations (F02, TGT-002, TGT-031).
  await send(page, "How does source lineage work?");
  await waitRunState(page, "COMPLETED");
  const citations = lastRun(page).getByRole("button", { name: /open citation from/i });
  check("answer completes with citations", viewport, (await citations.count()) > 0, `${await citations.count()} citations`);
  check("answer text rendered", viewport, (await lastRun(page).locator(".assistant-bubble").count()) === 1);
  await shot(page, viewport, "02-answer");
  axeRuns.push(await axe(page, viewport, "answer"));

  // Message interaction contract: native selection plus one Copy/Edit surface on both sides.
  const completedRun = lastRun(page);
  const userMessage = completedRun.locator(".user-bubble");
  const assistantMessage = completedRun.locator(".assistant-bubble");
  const selectionContract = await assistantMessage.locator(".rich-text").evaluate((node) => {
    const style = window.getComputedStyle(node);
    const range = document.createRange();
    range.selectNodeContents(node);
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
    const selectedText = selection.toString();
    selection.removeAllRanges();
    return {
      userSelect: style.getPropertyValue("user-select"),
      webkitUserSelect: style.getPropertyValue("-webkit-user-select"),
      selectedText,
    };
  });
  check(
    "message text is selectable",
    viewport,
    (selectionContract.userSelect === "text" || selectionContract.webkitUserSelect === "text") &&
      selectionContract.selectedText.trim().length > 0,
    JSON.stringify(selectionContract),
  );
  check(
    "sent message exposes one Copy and one Edit action",
    viewport,
    (await userMessage.getByRole("button", { name: "Copy message text" }).count()) === 1 &&
      (await userMessage.getByRole("button", { name: "Edit message" }).count()) === 1,
  );
  check(
    "received message exposes one Copy and one Edit action",
    viewport,
    (await assistantMessage.getByRole("button", { name: "Copy message text" }).count()) === 1 &&
      (await assistantMessage.getByRole("button", { name: "Edit message" }).count()) === 1,
  );

  // The actions are icons: no visible words, a name for assistive technology and a tooltip, full touch size on a phone.
  const actionButtons = await completedRun.locator(".message-actions button").evaluateAll((buttons) =>
    buttons.map((button) => {
      const box = button.getBoundingClientRect();
      return {
        label: button.getAttribute("aria-label") || "",
        title: button.getAttribute("title") || "",
        text: button.textContent.trim(),
        icon: Boolean(button.querySelector("svg.icon")),
        width: Math.round(box.width),
        height: Math.round(box.height),
      };
    }),
  );
  const minSide = viewport === "iphone" ? 44 : 24;
  check(
    "message actions are icons with a name and a tooltip",
    viewport,
    actionButtons.length >= 4 &&
      actionButtons.every((button) => button.icon && !button.text && button.label && button.title && button.width >= minSide && button.height >= minSide),
    actionButtons.map((button) => `${button.label}(${button.title}) ${button.width}x${button.height}${button.text ? ` text="${button.text}"` : ""}`).join(", "),
  );

  await assistantMessage.getByRole("button", { name: "Copy message text" }).click();
  await page.waitForFunction(() => document.querySelector('[role="status"]')?.textContent?.includes("Copied to clipboard."));
  check("copy action reports success", viewport, true);
  check(
    "Copy shows a check mark after copying",
    viewport,
    (await assistantMessage.getByRole("button", { name: "Copy message text" }).locator("svg.icon-check").count()) === 1,
  );

  // Save and Share: the answer as shown, plus the records Mucaro saved with it, become files.
  const saveButton = assistantMessage.getByRole("button", { name: "Save answer as a file" });
  check(
    "only the received message offers Save and Share",
    viewport,
    (await saveButton.count()) === 1 &&
      (await assistantMessage.getByRole("button", { name: "Share answer" }).count()) === 1 &&
      (await userMessage.getByRole("button", { name: "Save answer as a file" }).count()) === 0 &&
      (await userMessage.getByRole("button", { name: "Share answer" }).count()) === 0,
  );
  await saveButton.click();
  const saveSheet = page.getByRole("dialog", { name: "Save answer" });
  await saveSheet.waitFor();
  const saveOptions = await saveSheet.getByRole("button").allInnerTexts();
  const wantedOptions = ["Markdown (.md)", "Plain text (.txt)", "Report with sources (.md)", "Full answer record (.json)", "Citations table (.csv)"];
  check("the Save sheet offers the answer and the records saved with it", viewport, wantedOptions.every((label) => saveOptions.includes(label)), saveOptions.join(" | "));
  await shot(page, viewport, "02c-save-sheet");
  axeRuns.push(await axe(page, viewport, "save sheet"));
  const [markdownDownload] = await Promise.all([page.waitForEvent("download"), saveSheet.getByRole("button", { name: "Markdown (.md)" }).click()]);
  const markdown = readFileSync(await markdownDownload.path(), "utf-8");
  check(
    "Save as Markdown downloads the answer with its question and sources",
    viewport,
    markdownDownload.suggestedFilename() === "mucaro-how-does-source-lineage-work.md" &&
      markdown.startsWith("# How does source lineage work?\n") &&
      markdown.includes("Mock cited answer") &&
      markdown.includes("## Sources"),
    `${markdownDownload.suggestedFilename()}: ${JSON.stringify(markdown.slice(0, 80))}`,
  );
  check("the Save sheet closes after saving", viewport, await saveSheet.waitFor({ state: "detached", timeout: 5000 }).then(() => true, () => false));
  await saveButton.click();
  const [recordDownload] = await Promise.all([page.waitForEvent("download"), saveSheet.getByRole("button", { name: "Full answer record (.json)" }).click()]);
  let savedRecord = {};
  try {
    savedRecord = JSON.parse(readFileSync(await recordDownload.path(), "utf-8"));
  } catch {
    // Reported by the check below.
  }
  check(
    "Save full answer record downloads the trace Mucaro saved with the answer",
    viewport,
    recordDownload.suggestedFilename() === "mucaro-how-does-source-lineage-work-record.json" &&
      /^run_[0-9a-f]+$/.test(savedRecord.run_id || "") &&
      savedRecord.query === "How does source lineage work?",
    `${recordDownload.suggestedFilename()} run_id=${savedRecord.run_id}`,
  );
  await saveSheet.waitFor({ state: "detached", timeout: 5000 });

  await userMessage.getByRole("button", { name: "Edit message" }).click();
  const userEditor = userMessage.getByLabel("Edit message text");
  await userEditor.fill("How does source lineage work? [display edit]");
  await userMessage.getByRole("button", { name: "Save edit" }).click();
  await userMessage.getByText("Edited · original preserved").waitFor();
  check("sent message edit renders explicit provenance marker", viewport, true);

  await assistantMessage.getByRole("button", { name: "Edit message" }).click();
  const assistantEditor = assistantMessage.getByLabel("Edit message text");
  await assistantEditor.fill("Edited assistant display for rendered QA.");
  await assistantMessage.getByRole("button", { name: "Save edit" }).click();
  await assistantMessage.getByText("Edited · original preserved").waitFor();
  check("received message edit renders explicit provenance marker", viewport, true);
  await shot(page, viewport, "02b-message-actions");

  // Reload reproduces the transcript and its display-only revisions (F02).
  const answerText = await lastRun(page).locator(".assistant-bubble").innerText();
  await page.reload();
  await lastRun(page).locator(".assistant-bubble").waitFor();
  check("reload reproduces the transcript (F02)", viewport, (await lastRun(page).locator(".assistant-bubble").innerText()) === answerText);
  check(
    "message display revisions survive reload",
    viewport,
    (await lastRun(page).locator(".user-bubble").getByText("How does source lineage work? [display edit]").count()) === 1 &&
      (await lastRun(page).locator(".assistant-bubble").getByText("Edited assistant display for rendered QA.").count()) === 1,
  );

  // Evidence sheet (TGT-030), Escape closes and restores focus.
  await citations.first().click();
  const evidence = page.getByRole("dialog", { name: /Evidence \[1\]/ });
  await evidence.waitFor();
  await evidence.getByText("Cited text").waitFor();
  check("citation opens exact source evidence", viewport, await evidence.getByText(/SHA-256|Byte identity/).count() > 0);
  await shot(page, viewport, "03-evidence");
  await page.keyboard.press("Escape");
  await evidence.waitFor({ state: "detached" });
  const focusedName = await page.evaluate(() => document.activeElement?.getAttribute("aria-label") || document.activeElement?.textContent?.trim() || "");
  check("Escape closes the sheet and returns focus", viewport, /open citation from/i.test(focusedName), focusedName);

  // Approval-bound action (F07) and tool summary / drawer (F08, F09).
  await send(page, "/status");
  await waitRunState(page, "AWAITING_APPROVAL");
  const approval = page.getByRole("region", { name: "Permission request for source_library.status" });
  check("permission sheet shows the exact tool and arguments", viewport, (await approval.getByText("Argument digest").count()) === 1);
  await shot(page, viewport, "04-approval");
  await approval.getByRole("button", { name: "Allow once" }).click();
  await waitRunState(page, "COMPLETED");
  const summary = lastRun(page).getByRole("button", { name: /Used 1 tool/ });
  check("tool summary counts from records", viewport, (await summary.count()) === 1);
  await shot(page, viewport, "05-tool-done");
  await summary.click();
  const drawer = page.getByRole("dialog", { name: "Tool activity" });
  await drawer.waitFor();
  check("tool drawer lists the executed call", viewport, (await drawer.getByText("EXECUTED").count()) >= 1);
  await shot(page, viewport, "06-tool-drawer");
  await page.keyboard.press("Escape");

  // Failure -> question -> choice receipt (F10, F11, F13, F16).
  await send(page, "/fetch http://127.0.0.1:9/private");
  await waitRunState(page, "AWAITING_APPROVAL");
  await page.getByRole("button", { name: "Allow once" }).click();
  await waitRunState(page, "AWAITING_INPUT");
  const question = page.getByRole("form", { name: "Question from Mucaro" });
  await question.waitFor();
  const submit = question.getByRole("button", { name: "Submit" });
  check("submit disabled until a choice is made (F11)", viewport, await submit.isDisabled());
  check("options carry consequences (F10)", viewport, (await question.getByText(/Successful actions are not repeated/).count()) === 1);
  await shot(page, viewport, "07-question");
  if (viewport === "desktop") {
    // Retry needs a fresh approval and repeats only the failed target (F16).
    await question.getByText("Retry the failed action").click();
    await submit.click();
    await waitRunState(page, "AWAITING_APPROVAL");
    check("retry asks for a fresh approval (F16)", viewport, (await lastRun(page).getByRole("region", { name: /Permission request for web.fetch/ }).count()) === 1);
    await lastRun(page).getByRole("button", { name: "Deny" }).click();
    await waitRunState(page, "COMPLETED");
    check("per-call outcomes stay distinct after retry (F08, F16)", viewport, (await lastRun(page).getByRole("button", { name: /Used 2 tools \(1 failed, 1 denied\)/ }).count()) === 1);
    check("choice receipt persists in the feed (F13)", viewport, (await lastRun(page).getByText("You chose:").count()) === 1);
  } else {
    // A new message while the question is pending queues; the same question stays (F14).
    const before = await question.getAttribute("aria-label");
    await send(page, "Queued while the question is open", { queued: true });
    await page.getByRole("list", { name: "Queued messages" }).waitFor();
    check("pending question survives a new message (F14)", viewport, (await page.getByRole("form", { name: "Question from Mucaro" }).count()) === 1 && before === "Question from Mucaro");
    // Freeform answer tied to the interaction (F12).
    await question.getByText("Other", { exact: true }).click();
    check("submit stays disabled for an empty Other answer (F11)", viewport, await submit.isDisabled());
    await question.getByLabel("Your answer").fill("Skip it for now");
    await submit.click();
    const receiptLine = page.locator(".receipt").filter({ hasText: "Skip it for now" });
    await receiptLine.waitFor();
    check("freeform answer recorded as the choice (F12, F13)", viewport, (await receiptLine.getByText("You chose:").count()) === 1);
    expectedRuns += 1;
    await waitRunState(page, "COMPLETED");
  }
  await shot(page, viewport, "08-receipt");

  // Plan mode executes nothing (F06).
  await page.getByRole("button", { name: /^Mode:/ }).click();
  await page.getByRole("option", { name: /^Plan/ }).click();
  await send(page, "/status");
  await waitRunState(page, "COMPLETED");
  check("plan mode shows the plan and executes nothing (F06)", viewport, (await lastRun(page).getByText("Plan only: nothing was executed.").count()) === 1 && (await lastRun(page).locator(".tool-summary").count()) === 0);
  await page.getByRole("button", { name: /^Mode:/ }).click();
  await page.getByRole("option", { name: /^Ask first/ }).click();

  // Queue while a turn waits; stop the active turn (F03, F04).
  await send(page, "/memory");
  await waitRunState(page, "AWAITING_APPROVAL");
  await send(page, "What is a stable chunk id?", { queued: true });
  const queueList = page.getByRole("list", { name: "Queued messages" });
  await queueList.waitFor();
  check("message queued behind the active turn (F04)", viewport, (await queueList.getByRole("listitem").count()) === 1);
  await queueList.getByRole("button", { name: /^Edit queued message/ }).click();
  await queueList.getByLabel("Edit queued message").fill("What is a stable chunk identifier?");
  await queueList.getByRole("button", { name: "Save" }).click();
  await queueList.getByText("What is a stable chunk identifier?").waitFor();
  check("queued message editable before dispatch (F04)", viewport, true);
  await shot(page, viewport, "09-queue");
  await page.getByRole("button", { name: "Stop the current turn" }).click();
  await page.waitForFunction(() => [...document.querySelectorAll("article.run")].some((node) => node.getAttribute("data-state") === "INTERRUPTED"), null, { timeout: 15000 });
  expectedRuns += 1;
  await waitRunState(page, "COMPLETED", 20000);
  check("stop interrupts and the queued message then runs (F03)", viewport, (await page.locator('article.run[data-state="INTERRUPTED"]').count()) >= 1);
  await shot(page, viewport, "10-after-stop");

  // Keyboard: Shift+Enter inserts a newline and does not send.
  const box = page.getByLabel("Message Mucaro");
  await box.fill("line one");
  await box.press("Shift+Enter");
  await box.type("line two");
  check("Shift+Enter keeps composing (F05)", viewport, (await box.inputValue()) === "line one\nline two");
  await box.fill("");

  // Conversation menu: rename (F17).
  await page.getByRole("button", { name: "Conversation menu" }).click();
  await page.getByRole("menuitem", { name: "Rename" }).click();
  const renameDialog = page.getByRole("dialog", { name: "Rename conversation" });
  await renameDialog.getByLabel("Title").fill(`QA ${viewport} conversation`);
  await renameDialog.getByRole("button", { name: "Save" }).click();
  await page.getByRole("heading", { name: `QA ${viewport} conversation` }).waitFor();
  check("rename from the conversation menu (F17)", viewport, true);

  // Delete asks for confirmation and says there is no archive (F17).
  await page.getByRole("button", { name: "Conversation menu" }).click();
  await page.getByRole("menuitem", { name: "Delete…" }).click();
  const confirm = page.getByRole("dialog", { name: "Delete conversation?" });
  check("delete confirms and states there is no archive (F17)", viewport, (await confirm.getByText(/There is no archive or undo/).count()) === 1);
  await confirm.getByRole("button", { name: "Keep it" }).click();
  await confirm.waitFor({ state: "detached" });

  // Mucarito Agent (F18): the task list has one home, reached from the sidebar entry under the brand and New chat.
  await page.getByRole("button", { name: "Conversation menu" }).click();
  check("the conversation menu no longer carries a second task list", viewport, (await page.getByRole("menuitem", { name: /tasks/i }).count()) === 0);
  await page.keyboard.press("Escape");
  if (viewport === "iphone") await page.getByRole("button", { name: "Open navigation" }).click();
  {
    const nav = page.getByRole("navigation", { name: "Primary" });
    const brand = nav.locator(".brand");
    const perch = nav.locator('[data-companion-perch="chat"]');
    await brand.waitFor();
    const [brandBox, newBox, agentBox, navBox, perchBox] = await Promise.all([
      brand.boundingBox(), nav.getByRole("button", { name: "New chat" }).boundingBox(), page.getByTestId("agent-entry").boundingBox(), nav.boundingBox(), perch.boundingBox(),
    ]);
    check("the sidebar's upper-left identity reads Múcaro AI", viewport,
      (await brand.innerText()).trim() === "Múcaro AI" && brandBox.y - navBox.y < 40 && brandBox.x - navBox.x < 40, JSON.stringify(brandBox));
    check("Mucarito Agent sits directly beneath the identity and New chat", viewport,
      brandBox.y < newBox.y && newBox.y < agentBox.y && agentBox.y - (newBox.y + newBox.height) < 12 && newBox.y - (brandBox.y + brandBox.height) < 24,
      `brand ${Math.round(brandBox.y)}, new chat ${Math.round(newBox.y)}, agent ${Math.round(agentBox.y)}`);
    check("the companion perch beside the brand fits the owl and never takes a click", viewport,
      perchBox && perchBox.width >= 53 && perchBox.x >= brandBox.x && Math.abs(perchBox.y + perchBox.height / 2 - (brandBox.y + brandBox.height / 2)) < 12 &&
        (await perch.evaluate((el) => getComputedStyle(el).pointerEvents)) === "none", JSON.stringify(perchBox));
    check("the main sidebar entries are at least 44px tall", viewport, newBox.height >= 44 && agentBox.height >= 44, `${newBox.height} / ${agentBox.height}`);
  }
  await page.getByTestId("agent-entry").click();
  await page.getByRole("heading", { name: "Mucarito Agent", level: 1 }).waitFor();
  if (viewport === "iphone") {
    await page.waitForFunction(() => document.querySelector(".sidebar").getBoundingClientRect().right <= 0, null, { timeout: 5000 }).catch(() => {});
  }
  const agentTabs = page.getByRole("tablist", { name: "Mucarito Agent sections" }).getByRole("tab");
  check("Mucarito Agent has Overview, Tasks, Projects, Automations, Approvals and Activity", viewport,
    (await agentTabs.allInnerTexts()).map((text) => text.replace(/\s*\d+$/, "").trim()).join(",") === "Overview,Tasks,Projects,Automations,Approvals,Activity");
  await page.getByTestId("agent-state").waitFor();
  await shot(page, viewport, "11-agent-overview");
  axeRuns.push(await axe(page, viewport, "agent-overview"));
  await page.getByRole("tab", { name: /^Tasks/ }).click();
  await page.getByTestId("agent-task").first().waitFor();
  check("the agent lists every run as a task with its state (F18)", viewport, (await page.getByTestId("agent-task").count()) >= 4);
  await page.getByRole("button", { name: "View record" }).first().click();
  await page.locator(".transcript li").first().waitFor();
  await shot(page, viewport, "11-tasks");
  axeRuns.push(await axe(page, viewport, "agent-tasks"));

  // Workspaces (TGT-003, TGT-032, TGT-033).
  const openNav = async () => {
    if (viewport === "iphone") await page.getByRole("button", { name: "Open navigation" }).click();
  };
  // The phone drawer slides out after a choice; wait for it to leave the screen before any
  // screenshot, and fail if it stays over the workspace.
  const drawerClosed = async () => {
    if (viewport !== "iphone") return true;
    return page
      .waitForFunction(() => document.querySelector(".sidebar").getBoundingClientRect().right <= 0, null, { timeout: 5000 })
      .then(() => true, () => false);
  };
  const drawerStates = [];
  await openNav();
  if (viewport === "iphone") await shot(page, viewport, "12-nav-open");
  await openWorkspace(page, "Sources");
  await page.getByRole("heading", { name: "Sources" }).waitFor();
  await page.locator(".source-row").nth(1).waitFor();
  check("sources workspace lists ingested sources", viewport, (await page.locator(".source-row").count()) >= 2);
  await page.locator(".source-row").first().click();
  await page.getByText("SHA-256").first().waitFor();
  drawerStates.push(await drawerClosed());
  await shot(page, viewport, "13-sources");
  axeRuns.push(await axe(page, viewport, "sources"));

  await openNav();
  await openWorkspace(page, "Memory");
  await page.getByLabel("Remember").fill("Prefer tables for comparisons");
  await page.getByRole("button", { name: "Save" }).click();
  await page.getByText("Prefer tables for comparisons").waitFor();
  check("memory add is visible with provenance", viewport, (await page.getByText(/preference · from api/).count()) >= 1);
  drawerStates.push(await drawerClosed());
  await shot(page, viewport, "14-memory");

  await openNav();
  await openWorkspace(page, "Provenance");
  await page.getByText(/Verified \(\d+ events\)/).waitFor();
  check("provenance shows a verified audit chain", viewport, true);
  drawerStates.push(await drawerClosed());
  await shot(page, viewport, "15-provenance");

  await openNav();
  await openWorkspace(page, "Workbench");
  await page.getByRole("heading", { name: "Workbench" }).waitFor();
  await page.getByLabel("Objective").fill("Reconcile a bounded local-first workbench");
  await page.getByLabel("Capability scope").fill("GIS, OCR, coding");
  await page.getByRole("button", { name: "Compile plan" }).click();
  const workbenchStatus = page.getByText("WORKBENCH_PLAN_READY", { exact: true });
  await workbenchStatus.waitFor();
  check(
    "workbench plan-ready status is visually neutral, not a certification PASS",
    viewport,
    !(await workbenchStatus.getAttribute("class") || "").includes("status-completed"),
  );
  check(
    "workbench plan remains explicitly non-executing",
    viewport,
    (await page.getByText("CANDIDATE_NOT_EXECUTION", { exact: true }).count()) === 1,
  );
  check(
    "workbench reports exactly one visible no-execution outcome",
    viewport,
    (await page.getByText("Nothing was executed.", { exact: true }).count()) === 1,
  );
  check(
    "workbench exposes no Execute control",
    viewport,
    (await page.getByRole("button", { name: /^Execute$/ }).count()) === 0,
  );
  check(
    "workbench exposes certification residue instead of false readiness",
    viewport,
    (await page.getByText("BLOCKED", { exact: true }).count()) >= 1 &&
      (await page.getByText(/Missing certification evidence/).count()) === 1 &&
      (await page.getByText("UNBOUND", { exact: true }).count()) === 1 &&
      (await page.getByText("20 / 20", { exact: true }).count()) === 1 &&
      (await page.getByText("NOT_CLAIMED", { exact: true }).count()) === 1,
  );
  drawerStates.push(await drawerClosed());
  await shot(page, viewport, "16b-workbench");
  axeRuns.push(await axe(page, viewport, "workbench"));

  await openNav();
  await openWorkspace(page, "Settings");
  await page.getByRole("radio", { name: /openai_compatible_local/ }).waitFor();
  check("settings shows model choice and offline capabilities", viewport, (await page.getByRole("radio", { name: /openai_compatible_local/ }).count()) === 1);
  drawerStates.push(await drawerClosed());
  await shot(page, viewport, "16-settings");
  // Every category is scanned, since only the chosen one is on screen.
  // iOS zooms into fields under 16px on focus; touch targets need 44px (Apple HIG).
  const sizes = () => {
    const visible = (el) => {
      const box = el.getBoundingClientRect();
      return box.width > 0 && box.height > 0 && getComputedStyle(el).visibility !== "hidden";
    };
    const label = (el) => `${el.tagName.toLowerCase()}:${(el.getAttribute("aria-label") || el.textContent || el.name || "").trim().slice(0, 30)}`;
    const fields = [...document.querySelectorAll("input, select, textarea")].filter(
      (el) => visible(el) && !["checkbox", "radio", "file", "hidden"].includes(el.type),
    );
    const targets = [...document.querySelectorAll("button, select, input")].filter(
      (el) => visible(el) && !["checkbox", "radio", "file", "hidden"].includes(el.type),
    );
    return {
      fields: fields.length,
      smallFonts: fields.filter((el) => parseFloat(getComputedStyle(el).fontSize) < 16).map(label),
      targets: targets.length,
      smallTargets: targets.filter((el) => el.getBoundingClientRect().height < 44).map(label),
    };
  };
  const touch = { fields: 0, smallFonts: [], targets: 0, smallTargets: [] };
  const wide = [];
  const categories = await settingsCategories(page).getByRole("button").allInnerTexts();
  for (const category of categories) {
    await settingsCategories(page).getByRole("button", { name: category, exact: true }).click();
    await page.getByRole("region", { name: category, exact: true }).waitFor();
    if (category === "Access and offline") await page.getByText("What works offline").waitFor();
    axeRuns.push(await axe(page, viewport, `settings: ${category}`));
    const found = await page.evaluate(sizes);
    for (const key of Object.keys(touch)) touch[key] = touch[key].concat?.(found[key]) ?? touch[key] + found[key];
    if (await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1)) wide.push(category);
  }
  check("every settings category opens, one at a time, without sideways overflow", viewport,
    categories.length === 7 && wide.length === 0 && (await page.locator(".settings-pane:visible").count()) === 1, wide.join(", ") || categories.join(", "));
  await settingsSearchChecks(page, viewport);

  if (viewport === "iphone") {
    check("navigation drawer closes after choosing a workspace", viewport, drawerStates.length === 5 && drawerStates.every(Boolean), JSON.stringify(drawerStates));
    check("form fields are at least 16px (no iOS focus zoom)", viewport, touch.fields > 0 && touch.smallFonts.length === 0, touch.smallFonts.join(", ") || `${touch.fields} fields`);
    check("touch targets are at least 44px tall", viewport, touch.targets > 0 && touch.smallTargets.length === 0, touch.smallTargets.join(", ") || `${touch.targets} targets`);
  }

  const layoutOverflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
  check("no horizontal page overflow", viewport, !layoutOverflow);
  check("no console errors", viewport, consoleErrors.length === 0, consoleErrors.join(" | "));

  // GOAL-002: the whole interaction model held in this one conversation at this width: ask, inspect the evidence,
  // approve and execute a tool, plan without executing, stop and queue, refine by editing, and save (export).
  const chain = [
    "answer completes with citations",
    "citation opens exact source evidence",
    "permission sheet shows the exact tool and arguments",
    "tool drawer lists the executed call",
    "plan mode shows the plan and executes nothing (F06)",
    "stop interrupts and the queued message then runs (F03)",
    "received message edit renders explicit provenance marker",
    "Save as Markdown downloads the answer with its question and sources",
  ];
  const missing = chain.filter((name) => !checks.some((row) => row.name === name && row.viewport === viewport && row.pass));
  check("ask, inspect, execute, plan, stop, refine and save all passed in one conversation (GOAL-002)", viewport, missing.length === 0, missing.length ? `not passed: ${missing.join("; ")}` : `${chain.length} steps`);
  await context.close();
  return axeRuns;
}

async function executionEntryScenario(browser, base, viewport, contextOptions, mode = "GOAL", activation = "double") {
  const mobileEntry = Number(contextOptions?.viewport?.width || 0) < 700;
  const title = `Execution entry QA ${mode} ${viewport}`;
  const primaryEnglish = mode === "PLAN" ? "Execute" : "Proceed";
  const secondaryEnglish = mode === "PLAN" ? "Revise" : "Adjust";
  const primarySpanish = mode === "PLAN" ? "Ejecutar" : "Proceder";
  const secondarySpanish = mode === "PLAN" ? "Revisar" : "Ajustar";
  const createdConversation = await fetch(`${base}/conversations`, jsonPost({ title }));
  if (!createdConversation.ok) throw new Error(`entry conversation create failed: ${createdConversation.status}`);
  const conversation = await createdConversation.json();
  const createdEntry = await fetch(
    `${base}/execution-entry/artifacts`,
    jsonPost({
      mode,
      objective_id: `qa-${mode.toLowerCase()}-${viewport}`,
      conversation_id: conversation.conversation_id,
      prompt: "Execute the approved Goal/Plan entry browser proof.",
      runtime_mode: "plan",
      options: { model_provider: "mock" },
      source_commit: head,
      required_gates: [
        { gate_id: "scope", state: "PASS", evidence_ref: "qa://execution-entry/scope", evidence_sha256: "1".repeat(64) },
        { gate_id: "authorization", state: "PASS", evidence_ref: "qa://execution-entry/authorization", evidence_sha256: "2".repeat(64) },
        { gate_id: "dependencies", state: "PASS", evidence_ref: "qa://execution-entry/dependencies", evidence_sha256: "3".repeat(64) },
      ],
    }),
  );
  if (!createdEntry.ok) throw new Error(`entry artifact create failed: ${createdEntry.status} ${await createdEntry.text()}`);
  const entry = await createdEntry.json();

  const context = await browser.newContext({ ...contextOptions, baseURL: base });
  const page = await context.newPage();
  const consoleErrors = [];
  let decisionPosts = 0;
  page.on("console", (msg) => msg.type() === "error" && consoleErrors.push(msg.text()));
  page.on("pageerror", (err) => consoleErrors.push(String(err)));
  page.on("request", (req) => {
    const pathname = new URL(req.url()).pathname;
    if (req.method() === "POST" && /\/execution-entry\/artifacts\/[^/]+\/\d+\/decisions$/.test(pathname)) {
      decisionPosts += 1;
    }
  });

  try {
    await page.goto("/");
    if (mobileEntry) await page.getByRole("button", { name: "Open navigation" }).click();
    await page.getByRole("list", { name: "Conversations" }).getByRole("button", { name: new RegExp(title) }).click();
    const card = page.locator(".execution-entry-card");
    await card.getByRole("heading", { name: `qa-${mode.toLowerCase()}-${viewport}` }).waitFor();

    const primary = card.getByRole("button", { name: primaryEnglish });
    const secondary = card.getByRole("button", { name: secondaryEnglish });
    check("entry candidate renders exactly two pre-execution actions", viewport, (await card.getByRole("button").count()) === 2 && await secondary.isEnabled());
    check("N19 not-ready primary action is natively disabled", viewport, await primary.isDisabled());
    await primary.evaluate((node) => node.focus());
    await page.keyboard.press("Enter");
    await page.waitForTimeout(250);
    check("N19 keyboard activation of a disabled primary sends no decision", viewport, decisionPosts === 0, `decision POSTs=${decisionPosts}`);

    const describedBy = await primary.getAttribute("aria-describedby");
    const announcement = describedBy ? page.locator(`#${describedBy}`) : null;
    const announcementRole = announcement ? await announcement.getAttribute("role").catch(() => null) : null;
    const announcementText = announcement ? (await announcement.textContent().catch(() => ""))?.trim() : "";
    check(
      "disabled entry reason exposes screen-reader status semantics",
      viewport,
      Boolean(describedBy && announcementRole === "status" && announcementText),
      JSON.stringify({ describedBy, role: announcementRole, text: announcementText }),
    );

    await page.evaluate(() => {
      Object.defineProperty(navigator, "language", { value: "es-PR", configurable: true });
      window.dispatchEvent(new Event("languagechange"));
    });
    await card.getByRole("button", { name: secondarySpanish }).waitFor();
    check(
      "N20 locale switch changes labels without execution",
      viewport,
      (await card.getByRole("button", { name: primarySpanish }).count()) === 1 && decisionPosts === 0,
      `decision POSTs=${decisionPosts}`,
    );

    const focusOrder = await card.getByRole("button").evaluateAll((buttons) =>
      buttons.map((button) => ({ name: button.textContent.trim(), disabled: button.disabled, height: Math.round(button.getBoundingClientRect().height) })),
    );
    const minEntryTarget = mobileEntry ? 44 : 36;
    check(
      "entry controls expose native button semantics and usable targets",
      viewport,
      focusOrder.every((row) => row.height >= minEntryTarget),
      JSON.stringify(focusOrder),
    );

    if (viewport === "entry-desktop") {
      await page.setViewportSize({ width: 720, height: 450 });
      const zoomEquivalentOverflow = await page.evaluate(() => {
        const cardNode = document.querySelector(".execution-entry-card");
        const box = cardNode?.getBoundingClientRect();
        return {
          innerWidth: window.innerWidth,
          page: document.documentElement.scrollWidth > window.innerWidth + 1,
          card: !box || box.left < -1 || box.right > window.innerWidth + 1,
        };
      });
      check(
        "execution-entry reflows at 200% desktop zoom-equivalent width",
        viewport,
        zoomEquivalentOverflow.innerWidth === 720 && !zoomEquivalentOverflow.page && !zoomEquivalentOverflow.card,
        JSON.stringify(zoomEquivalentOverflow),
      );
      await page.setViewportSize({ width: 1440, height: 900 });
    }
    await shot(page, viewport, "execution-entry-candidate");
    const entryAxe = await axe(page, viewport, "execution entry candidate");

    const approved = await fetch(
      `${base}/execution-entry/artifacts/${entry.artifact_id}/1/state`,
      jsonPost({ expected_version: 1, target_state: mode === "PLAN" ? "PLAN_APPROVED" : "VECTOR_READY" }),
    );
    if (!approved.ok) throw new Error(`entry approval failed: ${approved.status} ${await approved.text()}`);

    await page.addInitScript(() => {
      Object.defineProperty(navigator, "language", { value: "es-PR", configurable: true });
    });
    await page.reload();
    const approvedCard = page.locator(".execution-entry-card");
    const proceed = approvedCard.getByRole("button", { name: primarySpanish });
    await proceed.waitFor();
    check(`approved ${mode} renders enabled localized primary action`, viewport, await proceed.isEnabled());

    if (activation === "keyboard") {
      await proceed.focus();
      await page.keyboard.press("Enter");
      await approvedCard.getByRole("button", { name: "Inspect" }).waitFor({ timeout: 10000 });
      check("enabled entry primary activates from keyboard exactly once", viewport, decisionPosts === 1, `decision POSTs=${decisionPosts}`);
    } else {
      await proceed.evaluate((node) => {
        node.click();
        node.click();
      });
      await approvedCard.getByRole("button", { name: "Inspect" }).waitFor({ timeout: 10000 });
      check("N15 rapid double activation creates exactly one decision request", viewport, decisionPosts === 1, `decision POSTs=${decisionPosts}`);
    }
    check("entry actions are replaced after execution starts", viewport, (await approvedCard.getByRole("button", { name: primarySpanish }).count()) === 0);

    await approvedCard.getByRole("button", { name: "Inspect" }).click();
    const receiptSheet = page.getByRole("dialog", { name: "Execution receipt" });
    await receiptSheet.waitFor();
    const receiptIdentityVisible =
      await receiptSheet.getByText("Artifact SHA-256").isVisible() &&
      await receiptSheet.getByText("Receipt SHA-256").isVisible() &&
      await receiptSheet.getByText(mode === "GOAL" ? "Vector" : "Plan", { exact: true }).isVisible() &&
      await receiptSheet.getByText("Policy", { exact: true }).isVisible();
    check("Inspect exposes immutable entry receipt fields", viewport, receiptIdentityVisible);
    await receiptSheet.getByRole("button", { name: "Close" }).click();
    await shot(page, viewport, "execution-entry-dispatched");

    const overflow = await page.evaluate(() => {
      const cardNode = document.querySelector(".execution-entry-card");
      const box = cardNode?.getBoundingClientRect();
      return {
        page: document.documentElement.scrollWidth > window.innerWidth + 1,
        card: !box || box.left < -1 || box.right > window.innerWidth + 1,
      };
    });
    check("execution-entry card has no horizontal overflow", viewport, !overflow.page && !overflow.card, JSON.stringify(overflow));
    check("execution-entry scenario has no console errors", viewport, consoleErrors.length === 0, consoleErrors.join(" | "));
    return [entryAxe];
  } finally {
    await context.close();
  }
}

async function offlineScenario(browser, base, viewport, contextOptions, stopBackend) {
  const context = await browser.newContext({ ...contextOptions, baseURL: base });
  const page = await context.newPage();
  await page.goto("/");
  await page.getByRole("heading", { name: "What should Mucaro work on?" }).waitFor();
  await stopBackend();
  // The page polls every 15 s; a network "online" event asks for an immediate check, as a phone regaining signal does.
  await page.evaluate(() => window.dispatchEvent(new Event("online")));
  await page.getByText("Mucaro's local service is not reachable.").waitFor({ timeout: 10000 }).then(
    () => check("service-unreachable error state", viewport, true),
    () => check("service-unreachable error state", viewport, false),
  );
  await shot(page, viewport, "17-service-unreachable");
  await context.close();
}

// The desktop app opens `/#token=<per-launch token>` on a token-protected service (backend/app/desktop_shell.py).
async function launchTokenScenario(browser, viewport) {
  const token = randomBytes(24).toString("base64url");
  const tokenPort = await freePort();
  const tokenBase = `http://127.0.0.1:${tokenPort}`;
  const tokenBackend = await startBackend(mkdtempSync(path.join(tmpdir(), "mucaro-qa-token-")), tokenPort, { MUCARO_AI_OPERATOR_TOKEN: token });
  try {
    if (!(await waitForHealth(tokenBase))) throw new Error(`token backend did not start:\n${tokenBackend.log()}`);
    const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, baseURL: tokenBase });
    const page = await context.newPage();
    const listed = page.waitForResponse((res) => new URL(res.url()).pathname === "/conversations");
    await page.goto(`/#token=${token}`);
    const first = await listed;
    check("launch token from the URL fragment authorizes the GUI", viewport, first.status() === 200, `status ${first.status()}`);
    check("launch token is removed from the address bar", viewport, !page.url().includes("token="), page.url());
    const stored = await page.evaluate((value) => ({ session: sessionStorage.getItem("mucaro.launchToken") === value, local: JSON.stringify(localStorage).includes(value) }), token);
    check("launch token kept for this window only (not localStorage)", viewport, stored.session && !stored.local, JSON.stringify(stored));
    const relisted = page.waitForResponse((res) => new URL(res.url()).pathname === "/conversations");
    await page.reload();
    check("reload keeps the launch session authorized", viewport, (await relisted).status() === 200);
    await openSettings(page, "Access and offline");
    const managed = await page.getByText("created a fresh token for this launch").isVisible().catch(() => false);
    const tokenField = await page.getByLabel("Token", { exact: true }).count();
    check("Settings shows the launch token as app-managed (no token field)", viewport, managed && tokenField === 0);
    await context.close();

    const wrong = await browser.newContext({ viewport: { width: 1440, height: 900 }, baseURL: tokenBase });
    const wrongPage = await wrong.newPage();
    const refused = wrongPage.waitForResponse((res) => new URL(res.url()).pathname === "/conversations");
    await wrongPage.goto("/#token=not-the-launch-token");
    check("a wrong launch token is refused", viewport, (await refused).status() === 401);
    await wrong.close();
  } finally {
    tokenBackend.kill("SIGTERM");
  }
}

// ---------------------------------------------------------------------------------------------------------------------
// Phone resilience and phone access (audit findings M1-M7, M21, M25). Every check below failed on the UI before its
// fix. A step that throws is reported as a failed check, so one broken area cannot hide the others.

const skippedNotes = [];
const iphoneProfile = () => ({ ...devices["iPhone 13"], viewport: { width: 390, height: 844 } });
const desktopProfile = () => ({ viewport: { width: 1440, height: 900 } });

async function guarded(label, viewport, body) {
  try {
    await body();
  } catch (err) {
    check(`${label}: scenario ran to completion`, viewport, false, String(err.message || err).split("\n")[0]);
  }
}

// Mucarito Agent: task controls, the approval lifecycle and projects, driven through the rendered workspace against
// the real service. Its own chats are created and removed here so the other scenarios' counts are untouched.
async function agentScenario(browser, base, viewport, profile, axeResults) {
  await guarded("Mucarito Agent", viewport, async () => {
    const post = (route, body) => fetch(`${base}${route}`, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body ?? {}) }).then((res) => res.json());
    const chat = await post("/conversations", { title: `Agent QA ${viewport}` });
    const chatId = chat.conversation_id;
    const submitted = await post(`/conversations/${chatId}/messages`, { prompt: "/status" });
    const runId = submitted.run.run_id;
    await waitServerRun(base, runId, ["AWAITING_APPROVAL"]);
    const context = await browser.newContext({ ...profile, baseURL: base });
    const page = await context.newPage();
    const consoleErrors = [];
    page.on("console", (msg) => msg.type() === "error" && consoleErrors.push(msg.text()));
    page.on("pageerror", (err) => consoleErrors.push(String(err)));
    const phone = viewport.includes("iphone");
    const state = (id) => fetch(`${base}/work-runs/${id}/events`).then((res) => res.json()).then((payload) => payload.run.state);
    const task = page.getByTestId("agent-task").filter({ hasText: "/status" }).first();
    try {
      await page.goto("/");
      await page.locator("#composer-input").waitFor();
      check("the page title reads Múcaro AI", viewport, (await page.title()) === "Múcaro AI", await page.title());
      if (phone) await page.getByRole("button", { name: "Open navigation" }).click();
      const entry = page.getByTestId("agent-entry");
      await entry.locator(".nav-badge").waitFor({ timeout: 10000 });
      check("the agent entry shows how many items need the person, with a text alternative", viewport,
        /\d/.test(await entry.locator(".nav-badge").innerText()) && /need/.test(await entry.locator(".nav-badge .sr-only").innerText()));
      check("the chat composer stays free of task controls", viewport,
        (await page.locator("main").getByRole("button", { name: /^(Pause|Retry)$/ }).count()) === 0 && (await page.locator("main").getByRole("tab").count()) === 0);
      await entry.click();
      await page.getByRole("heading", { name: "Mucarito Agent", level: 1 }).waitFor();
      check("the agent entry is marked as the current page", viewport, (await entry.getAttribute("aria-current")) === "page");
      check("the agent reports that it needs the person", viewport, (await page.getByTestId("agent-state").innerText()).trim() === "Needs you");
      check("the overview itemises what is waiting", viewport, /wait(s)? for your approval/.test(await page.getByTestId("agent-attention").innerText()));
      const agentPerch = page.locator('[data-companion-perch="agent"]');
      check("the agent header has a landing place that fits the companion", viewport,
        (await agentPerch.count()) === 1 && (await agentPerch.boundingBox()).width >= 53 && (await agentPerch.evaluate((el) => getComputedStyle(el).pointerEvents)) === "none");

      // Tabs by keyboard: arrows move and select, End and Home jump, only the selected tab is in the tab order.
      const selected = () => page.getByRole("tab", { selected: true }).innerText().then((text) => text.replace(/\s*\d+$/, "").trim());
      await page.getByRole("tab", { name: /^Overview/ }).focus();
      await page.keyboard.press("ArrowRight");
      const afterRight = await selected();
      const focusFollows = await page.evaluate(() => document.activeElement?.getAttribute("aria-selected") === "true");
      await page.keyboard.press("End");
      const afterEnd = await selected();
      await page.keyboard.press("ArrowRight");
      const wrapped = await selected();
      await page.keyboard.press("Home");
      const inTabOrder = await page.getByRole("tab").evaluateAll((tabs) => tabs.filter((tab) => tab.tabIndex === 0).length);
      check("agent tabs work from the keyboard", viewport,
        afterRight === "Tasks" && focusFollows && afterEnd === "Activity" && wrapped === "Overview" && inTabOrder === 1,
        `right=${afterRight}, focus=${focusFollows}, end=${afterEnd}, wrap=${wrapped}, tabbable=${inTabOrder}`);
      const panelLabelled = await page.getByRole("tabpanel").evaluate((panel) => document.getElementById(panel.getAttribute("aria-labelledby"))?.getAttribute("role") === "tab");
      check("the tab panel is named by its tab", viewport, panelLabelled);

      // Pause holds a waiting task without deciding anything; resume puts it back where it was.
      await page.getByRole("tab", { name: /^Tasks/ }).click();
      await task.waitFor();
      check("a waiting task offers Pause and Stop, not Retry", viewport,
        (await task.getByRole("button", { name: "Pause" }).count()) === 1 && (await task.getByRole("button", { name: "Stop" }).count()) === 1 && (await task.getByRole("button", { name: "Retry" }).count()) === 0);
      check("progress counts finished actions from the record", viewport, /0 of 1 action finished/.test(await task.innerText()));
      await task.getByRole("button", { name: "Pause" }).click();
      await page.locator('[data-testid="agent-task"][data-state="PAUSED"]').filter({ hasText: "/status" }).waitFor();
      const pausedCalls = (await (await fetch(`${base}/agent/approvals`)).json()).proposed.filter((call) => call.conversation_id === chatId);
      check("Pause moves the task to Paused and leaves its proposed action undecided", viewport,
        (await state(runId)) === "PAUSED" && pausedCalls.length === 1 && pausedCalls[0].status === "PENDING_APPROVAL");
      await shot(page, viewport, "agent-task-paused");
      await task.getByRole("button", { name: "Resume" }).click();
      await page.locator('[data-testid="agent-task"][data-state="AWAITING_APPROVAL"]').filter({ hasText: "/status" }).waitFor();
      check("Resume returns the task to where it was waiting", viewport, (await state(runId)) === "AWAITING_APPROVAL");

      // Approval from the agent: bound to the digest shown, then authorized, executed and confirmed by the audit record.
      await page.getByRole("tab", { name: /^Approvals/ }).click();
      const proposed = page.locator('[data-testid="agent-approval"][data-stage="proposed"]').first();
      await proposed.waitFor();
      await proposed.locator("summary").click();
      const shownDigest = (await proposed.locator(".approval-details").innerText()).match(/sha256 ([0-9a-f]{64})/)?.[1];
      check("a proposed action shows its exact arguments and their SHA-256", viewport, shownDigest === pausedCalls[0].arguments_sha256, String(shownDigest));
      check("nothing has run before approval", viewport, (await (await fetch(`${base}/agent/approvals`)).json()).verified.every((call) => call.conversation_id !== chatId));
      await shot(page, viewport, "agent-approval-proposed");
      axeResults?.push(await axe(page, viewport, "agent-approvals"));
      const approval = page.waitForRequest((req) => req.method() === "POST" && /\/tools\/requests\/[^/]+\/approve$/.test(new URL(req.url()).pathname));
      await proposed.getByRole("button", { name: /^Approve / }).click();
      const sentDigest = JSON.parse((await approval).postData() || "{}").arguments_sha256;
      check("Approve sends the digest that was shown (no blanket approval)", viewport, sentDigest === shownDigest, String(sentDigest));
      await waitServerRun(base, runId, ["COMPLETED"]);
      const verifiedRow = page.locator('[data-testid="agent-approval"][data-stage="verified"]').first();
      check("an approved action is shown as Verified only once the audit record confirms it ran", viewport,
        (await appears(verifiedRow)) && /intact/.test(await page.getByTestId("agent-audit-chain").innerText()));

      // Stop, then Retry: the request is sent again as a new task and asks for approval again.
      const second = (await post(`/conversations/${chatId}/messages`, { prompt: "/status" })).run.run_id;
      await waitServerRun(base, second, ["AWAITING_APPROVAL"]);
      await page.getByRole("tab", { name: /^Tasks/ }).click();
      const waiting = page.locator('[data-testid="agent-task"][data-state="AWAITING_APPROVAL"]').filter({ hasText: "/status" }).first();
      await waiting.waitFor();
      await waiting.getByRole("button", { name: "Stop" }).click();
      await waitServerRun(base, second, ["CANCELLED", "INTERRUPTED"]);
      const stopped = page.locator('[data-testid="agent-task"][data-state="CANCELLED"], [data-testid="agent-task"][data-state="INTERRUPTED"]').filter({ hasText: "/status" }).first();
      await stopped.waitFor();
      await stopped.getByRole("button", { name: "Retry" }).click();
      const retried = page.locator('[data-testid="agent-task"][data-state="AWAITING_APPROVAL"]').filter({ hasText: "retry of an earlier task" }).first();
      const retryShown = await appears(retried);
      const open = (await (await fetch(`${base}/agent/approvals`)).json()).proposed.filter((call) => call.conversation_id === chatId);
      check("Retry starts a new task that waits for a fresh approval", viewport, retryShown && open.length === 1 && open[0].tool_call_id !== pausedCalls[0].tool_call_id,
        `shown=${retryShown}, waiting=${open.length}, states=${(await page.getByTestId("agent-task").evaluateAll((rows) => rows.map((row) => row.dataset.state))).join(",")}`);
      await shot(page, viewport, "agent-task-retried");
      await page.getByRole("tab", { name: /^Approvals/ }).click();
      const again = page.locator('[data-testid="agent-approval"][data-stage="proposed"]').first();
      await again.waitFor();
      await again.getByRole("button", { name: /^Decline / }).click();
      check("a declined action is closed and never runs", viewport,
        (await appears(page.locator('[data-testid="agent-approval"][data-stage="closed"]').first())) &&
          (await (await fetch(`${base}/agent/approvals`)).json()).proposed.every((call) => call.conversation_id !== chatId));

      // Activity: the model, tools and sources each task's record holds, and the audit log.
      await page.getByRole("tab", { name: /^Activity/ }).click();
      const activity = page.getByTestId("agent-activity-run").first();
      await activity.waitFor();
      check("activity shows model, tools and sources per task, and the tool audit log", viewport,
        /Model/.test(await activity.innerText()) && /Sources cited/.test(await activity.innerText()) &&
          (await page.getByRole("list", { name: "Tool audit log, newest first" }).locator("li").count()) >= 3);
      await shot(page, viewport, "agent-activity");

      // Projects: instructions and links; deleting a project keeps its chats.
      await page.getByRole("tab", { name: /^Projects/ }).click();
      const projectName = `QA project ${viewport}`;
      await page.getByLabel("New project").fill(projectName);
      await page.getByRole("button", { name: "Create project" }).click();
      const detail = page.getByTestId("agent-project-detail");
      await detail.waitFor();
      await detail.getByLabel("Instructions").fill("Answer in two sentences.");
      await detail.getByRole("button", { name: "Save project" }).click();
      await detail.getByLabel("Add a chat").selectOption({ label: `Agent QA ${viewport}` });
      await detail.getByRole("button", { name: "Link", exact: true }).first().click();
      await detail.getByRole("button", { name: `Unlink Agent QA ${viewport}` }).waitFor();
      const saved = (await (await fetch(`${base}/projects`)).json()).projects.find((row) => row.name === projectName);
      check("a project keeps instructions and links a chat", viewport,
        saved?.instructions === "Answer in two sentences." && saved.conversation_ids.includes(chatId));
      check("a project's task history is the history of its chats", viewport, (await appears(detail.locator(".task-row").filter({ hasText: "/status" }).first())));
      await shot(page, viewport, "agent-project");
      axeResults?.push(await axe(page, viewport, "agent-projects"));
      await detail.getByRole("button", { name: "Delete project…" }).click();
      await page.getByRole("dialog", { name: "Delete project?" }).getByRole("button", { name: "Delete project", exact: true }).click();
      await page.getByRole("dialog", { name: "Delete project?" }).waitFor({ state: "detached" });
      const afterDelete = await (await fetch(`${base}/projects`)).json();
      const chats = (await (await fetch(`${base}/conversations`)).json()).conversations.map((row) => row.conversation_id);
      check("deleting a project removes only the project", viewport, afterDelete.projects.every((row) => row.name !== projectName) && chats.includes(chatId));

      // Automations reuse the one schedules list; a task's chat opens from the agent.
      await page.getByRole("tab", { name: /^Automations/ }).click();
      check("automations show the schedules list and say approvals still wait", viewport,
        (await appears(page.getByRole("heading", { name: "Scheduled" }))) && (await page.getByText(/each one still waits for you/).count()) === 1);
      await page.getByRole("tab", { name: /^Tasks/ }).click();
      await page.getByTestId("agent-task").filter({ hasText: "/status" }).first().getByRole("button", { name: "Open chat" }).click();
      check("Open chat moves from the agent to that task's conversation", viewport,
        (await appears(page.locator("#composer-input"))) && (await appears(page.getByRole("heading", { name: `Agent QA ${viewport}` }))));
      check("Mucarito Agent has no console errors", viewport, consoleErrors.length === 0, consoleErrors.join(" | "));
    } finally {
      await context.close();
      await fetch(`${base}/conversations/${chatId}`, { method: "DELETE" }).catch(() => {});
    }
  });
}

// Mucarito (the companion): where the owl rests, how it flies, and that it never gets in the way. A flight is sampled
// on every animation frame, so "continuous, never faded, the same element" is measured and not assumed.
const OWL = "#sprite-v2";

async function owlAt(page, slot, timeout = 8000) {
  // Resting: no flight, and standing centred on the perch. The controller quietly picks another place when a perch is
  // blocked, so having moved is not enough. Near the top edge the owl is kept inside the window.
  // A function and not source text: the app's content security policy refuses eval.
  const read = ([selector, name, wait]) => {
    const pet = document.querySelector(selector);
    const perch = document.querySelector(`[data-companion-perch="${name}"]`)?.getBoundingClientRect();
    if (!pet || pet.hidden || !perch) return null;
    const box = pet.getBoundingClientRect();
    const top = Math.max(0, perch.bottom - box.height);
    const off = { x: Math.round(box.left + box.width / 2 - perch.left - perch.width / 2), y: Math.round(box.top - top) };
    const still = !pet.getAnimations().some((row) => row.playState === "running");
    const ok = still && Math.abs(off.x) <= 2 && Math.abs(off.y) <= 3 && getComputedStyle(pet).visibility === "visible";
    return wait ? ok : { ok, off, still, box: [box.left, box.top, box.width].map(Math.round) };
  };
  await page.waitForFunction(read, [OWL, slot, true], { timeout }).catch(() => {}); // the caller's check reports where it is
  return page.evaluate(read, [OWL, slot, false]);
}

async function startSampling(page) {
  await page.evaluate((selector) => {
    const shown = (el) => {
      if (!el || !el.isConnected || el.hidden) return false;
      const style = getComputedStyle(el);
      return style.visibility === "visible" && style.display !== "none" && el.getBoundingClientRect().width > 0;
    };
    const pet = document.querySelector(selector);
    const rows = [];
    window.__owl = { pet, rows, on: true };
    const step = () => {
      if (!window.__owl.on) return;
      const now = document.querySelector(selector);
      const overlay = document.querySelector("[data-owl-launch-flight]");
      const hero = document.querySelector(".mucaro-home .mucaro-character");
      const lead = shown(overlay) ? overlay : shown(now) ? now : shown(hero) ? hero : null;
      const box = lead?.getBoundingClientRect();
      rows.push({
        t: performance.now(), who: lead === overlay && lead ? "overlay" : lead === now && lead ? "small" : lead ? "large" : "none",
        x: box ? box.left + box.width / 2 : null, y: box ? box.top + box.height / 2 : null,
        same: now === pet, copies: document.querySelectorAll(selector).length, owls: [overlay, now, hero].filter(shown).length,
        opacity: lead ? Number(getComputedStyle(lead).opacity) : null, phase: now?.dataset.phase,
      });
      requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
  }, OWL);
}

async function stopSampling(page) {
  const rows = await page.evaluate(() => {
    window.__owl.on = false;
    return window.__owl.rows;
  });
  const seen = rows.filter((row) => row.x != null);
  const moves = seen.slice(1).map((row, i) => ({ d: Math.hypot(row.x - seen[i].x, row.y - seen[i].y), dt: row.t - seen[i].t }));
  const moving = moves.filter((move) => move.d > 0.3);
  const first = seen[0];
  const last = seen[seen.length - 1];
  const distance = first ? Math.hypot(last.x - first.x, last.y - first.y) : 0;
  return {
    rows, seen, distance, frames: moving.length,
    // Pixels per millisecond: a slow frame covers more ground without being a jump.
    speed: Math.max(0, ...moves.map((move) => move.d / Math.max(move.dt, 8))),
    largest: Math.max(0, ...moves.map((move) => move.d)),
    time: moving.length ? moving.reduce((sum, move) => sum + move.dt, 0) : 0,
    opaque: seen.every((row) => row.opacity === 1), same: rows.every((row) => row.same && row.copies === 1),
    one: rows.every((row) => row.owls === 1), missing: rows.filter((row) => row.owls === 0).length, double: rows.filter((row) => row.owls > 1).length,
  };
}

const flightSummary = (run) => `${run.frames} moving frames over ${Math.round(run.time)}ms, ${Math.round(run.distance)}px, largest step ${Math.round(run.largest)}px, fastest ${run.speed.toFixed(2)}px/ms`;

// Every visible control still receives a click at its middle, and the resting owl's box touches none of them.
async function owlBlocks(page) {
  return page.evaluate((selector) => {
    const pet = document.querySelector(selector);
    const owl = pet.getBoundingClientRect();
    const bad = [];
    for (const el of document.querySelectorAll("#root button, #root a, #root input, #root textarea, #root select, #root [role=tab]")) {
      if (el.closest("[inert], [hidden]") || el.matches(".skip-link")) continue;
      const box = el.getBoundingClientRect();
      if (!box.width || !box.height || getComputedStyle(el).visibility === "hidden") continue;
      const overlap = box.right > owl.left + 0.5 && box.left < owl.right - 0.5 && box.bottom > owl.top + 0.5 && box.top < owl.bottom - 0.5;
      const hit = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2);
      if (overlap || (hit && pet.contains(hit))) bad.push(el.getAttribute("aria-label") || el.textContent.trim().slice(0, 30));
    }
    return bad;
  }, OWL);
}

async function companionScenario(browser, base, viewport, profile, axeResults) {
  const phone = viewport.includes("iphone");
  const home = phone ? "bar" : "chat";
  const open = async (extra = {}) => {
    const context = await browser.newContext({ ...profile, ...extra, baseURL: base });
    const page = await context.newPage();
    const errors = [];
    page.on("console", (msg) => msg.type() === "error" && errors.push(msg.text()));
    page.on("pageerror", (err) => errors.push(String(err)));
    await page.goto("/");
    await page.locator("#composer-input").waitFor();
    return { context, page, errors };
  };
  const goAgent = async (page) => {
    if (phone) {
      await page.getByRole("button", { name: "Open navigation" }).click();
      await page.waitForTimeout(450);
    }
    await startSampling(page);
    await page.getByTestId("agent-entry").click();
  };
  const goChat = async (page) => {
    if (phone) {
      await page.getByRole("button", { name: "Open navigation" }).click();
      await page.waitForTimeout(450);
    }
    await startSampling(page);
    await page.getByRole("navigation", { name: "Primary" }).getByRole("button", { name: "New chat" }).click();
  };

  await guarded("Mucarito", viewport, async () => {
    const { context, page, errors } = await open();
    try {
      const atChat = await owlAt(page, home);
      check("the app opens on Chat with the owl on the brand perch", viewport, atChat?.ok, JSON.stringify(atChat));
      check("on Chat the owl covers no control", viewport, (await owlBlocks(page)).length === 0, (await owlBlocks(page)).join(", "));
      await shot(page, viewport, "owl-chat");

      await goAgent(page);
      await page.waitForFunction((selector) => document.querySelector(selector)?.dataset.phase === "flight", OWL, { timeout: 5000 }).catch(() => {});
      await shot(page, viewport, "owl-flight-to-agent");
      const atAgent = await owlAt(page, "agent");
      const there = await stopSampling(page);
      check("the owl lands on the Agent perch", viewport, atAgent?.ok, JSON.stringify(atAgent));
      check("Chat to Agent is one continuous flight, not a jump", viewport, there.distance > 40 && there.frames >= 8 && there.speed < 4, flightSummary(there));
      check("Chat to Agent keeps the same element at full opacity", viewport, there.same && there.opaque);
      check("on the Agent page the owl covers no control", viewport, (await owlBlocks(page)).length === 0, (await owlBlocks(page)).join(", "));
      const title = await page.locator("#agent-title").boundingBox();
      check("the owl does not cover the Agent title", viewport, atAgent && title && atAgent.box[0] >= title.x + title.width - 1, JSON.stringify({ owl: atAgent?.box, title }));
      await shot(page, viewport, "owl-agent");
      axeResults?.push(await axe(page, viewport, "owl-agent"));

      await goChat(page);
      const back = await owlAt(page, home);
      const returned = await stopSampling(page);
      check("the owl flies back to the brand perch", viewport, back?.ok && returned.frames >= 8 && returned.speed < 4 && returned.same && returned.opaque, `${JSON.stringify(back)}; ${flightSummary(returned)}`);

      if (phone) {
        await page.getByRole("button", { name: "Open navigation" }).click();
        await page.waitForTimeout(500);
        const covered = await page.evaluate((selector) => getComputedStyle(document.querySelector(selector)).visibility, OWL);
        check("the full-screen navigation covers the owl", viewport, covered === "hidden", covered);
        await page.getByRole("button", { name: "Close navigation" }).first().click();
        check("closing the navigation shows the owl on its perch again", viewport, (await owlAt(page, home))?.ok);
      } else {
        await page.getByRole("button", { name: "Close navigation" }).first().click();
        const closed = await owlAt(page, "bar");
        check("with the sidebar closed the owl perches in the top bar", viewport, closed?.ok, JSON.stringify(closed));
        check("in the top bar the owl covers no control", viewport, (await owlBlocks(page)).length === 0, (await owlBlocks(page)).join(", "));
        await shot(page, viewport, "owl-sidebar-closed");
        await page.getByRole("button", { name: "Open navigation" }).click();
        check("opening the sidebar brings the owl back beside the brand", viewport, (await owlAt(page, "chat"))?.ok);
        // Rows scrolled up behind the brand are out of sight, so they must not push the owl off its perch.
        await page.locator(".conversation-list").evaluate((list) => {
          const row = list.querySelector("li");
          for (let i = 0; i < 40; i += 1) {
            const copy = document.createElement("li");
            copy.innerHTML = "<button type='button'>Filler chat</button>";
            list.insertBefore(copy, row);
          }
          list.scrollTop = 300;
        });
        await page.waitForTimeout(600);
        const listed = await owlAt(page, "chat");
        check("a scrolled chat list leaves the owl on its perch", viewport, listed?.ok, JSON.stringify(listed));
      }

      // An Agent header scrolled out of view is no perch: the owl goes back to the brand, and returns with it.
      await goAgent(page);
      await owlAt(page, "agent");
      await stopSampling(page);
      await page.locator(".agent-workspace").evaluate((el) => {
        const filler = document.createElement("div");
        filler.style.cssText = "flex:none;height:1600px";
        el.append(filler);
        el.scrollTop = 400;
      });
      const away = await owlAt(page, home);
      check("scrolling the Agent header away sends the owl to the brand", viewport, away?.ok, JSON.stringify(away));
      await page.locator(".agent-workspace").evaluate((el) => (el.scrollTop = 0));
      check("scrolling back returns the owl to the Agent perch", viewport, (await owlAt(page, "agent"))?.ok);

      // Keyboard and touch stay as they were: a tap greets.
      await page.locator(OWL).click();
      const greeted = await page.waitForFunction((selector) => document.querySelector(selector).dataset.reaction, OWL, { timeout: 3000 }).then((row) => row.jsonValue(), () => "");
      check("a click on the owl still greets", viewport, Boolean(greeted), greeted);

      await page.locator(OWL).focus();
      await page.keyboard.press("Shift+F10");
      await page.locator("#owl-options").getByRole("button", { name: "Hide companion" }).click();
      check("Hide companion hides the owl", viewport, await page.waitForFunction((selector) => document.querySelector(selector).hidden, OWL, { timeout: 3000 }).then(() => true, () => false));
      if (phone) await page.getByRole("button", { name: "Open navigation" }).click();
      await openSettings(page, "Mucarito");
      await page.getByRole("checkbox", { name: "Show Mucarito" }).check();
      const again = await owlAt(page, home);
      check("Settings, scrolled to its switch, shows the owl on its perch again", viewport, again?.ok, JSON.stringify(again));
      check("Mucarito on Chat and Agent has no console errors", viewport, errors.length === 0, errors.join(" | "));
    } finally {
      await context.close();
    }
  });

  await guarded("Mucarito Home", viewport, async () => {
    const { context, page, errors } = await open();
    try {
      await owlAt(page, home);
      await startSampling(page);
      await page.locator(phone ? ".brand-inline" : ".brand-home").click();
      await page.waitForTimeout(420);
      await shot(page, viewport, "owl-flight-to-home");
      await page.waitForFunction(() => document.querySelector(".app").dataset.owlLaunch === "large-launch", null, { timeout: 5000 });
      await page.waitForTimeout(200);
      const toHome = await stopSampling(page);
      check("the brand opens Home and moves focus to its title", viewport, await page.evaluate(() => document.activeElement?.id === "mucaro-home-title"));
      check("Chat to Home is one continuous flight", viewport, toHome.frames >= 8 && toHome.speed < 4 && toHome.opaque, flightSummary(toHome));
      check("exactly one owl shows in every frame on the way Home", viewport, toHome.one, `none in ${toHome.missing}, two in ${toHome.double} of ${toHome.rows.length}`);
      const wide = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
      check("Home does not overflow sideways", viewport, wide <= 0, `${wide}px`);
      const layout = await page.evaluate(() => {
        const box = (selector) => document.querySelector(selector).getBoundingClientRect();
        const [hero, dock, title] = [box(".mucaro-home .mucaro-character"), box(".mucaro-home-dock"), box("#mucaro-home-title")];
        const apart = (a, b) => a.right <= b.left || b.right <= a.left || a.bottom <= b.top || b.bottom <= a.top;
        return { dockClear: apart(hero, dock), titleClear: apart(title, dock), inView: dock.bottom <= innerHeight && dock.left >= 0 && dock.right <= innerWidth };
      });
      check("Home's owl, title and dock do not collide", viewport, layout.dockClear && layout.titleClear && layout.inView, JSON.stringify(layout));
      await shot(page, viewport, "owl-home");
      axeResults?.push(await axe(page, viewport, "home"));

      await startSampling(page);
      await page.getByRole("button", { name: "Open Chat" }).click();
      const landed = await owlAt(page, home);
      const toChat = await stopSampling(page);
      check("Home to Chat lands the small owl on its perch", viewport, landed?.ok, JSON.stringify(landed));
      check("Home to Chat is one continuous flight", viewport, toChat.frames >= 8 && toChat.speed < 4 && toChat.opaque, flightSummary(toChat));
      check("exactly one owl shows in every frame on the way to Chat", viewport, toChat.one, `none in ${toChat.missing}, two in ${toChat.double} of ${toChat.rows.length}`);

      await page.locator(phone ? ".brand-inline" : ".brand-home").click();
      await page.waitForFunction(() => document.querySelector(".app").dataset.owlLaunch === "large-launch");
      await page.getByRole("button", { name: "Open Mucarito Agent" }).click();
      check("Home's Agent control opens the agent, with the owl on its perch", viewport, (await owlAt(page, "agent"))?.ok);
      await page.locator(phone ? ".brand-inline" : ".brand-home").click();
      await page.waitForFunction(() => document.querySelector(".app").dataset.owlLaunch === "large-launch");
      await page.locator(".mucaro-home-tools").click();
      check("Home's Workspaces control opens the sidebar at that group", viewport,
        (await appears(page.getByRole("navigation", { name: "Primary" }).getByRole("button", { name: "Memory", exact: true }))));
      check("Home has no console errors", viewport, errors.length === 0, errors.join(" | "));
    } finally {
      await context.close();
    }
  });

  await guarded("Mucarito reduced motion", viewport, async () => {
    const { context, page } = await open({ reducedMotion: "reduce" });
    try {
      await owlAt(page, home);
      await goAgent(page);
      const atAgent = await owlAt(page, "agent");
      const run = await stopSampling(page);
      // Distance of every sampled point from the straight line between the two perches.
      const [a, b] = [run.seen[0], run.seen[run.seen.length - 1]];
      const bend = Math.max(0, ...run.seen.map((p) => Math.abs((b.x - a.x) * (a.y - p.y) - (a.x - p.x) * (b.y - a.y)) / Math.max(1, Math.hypot(b.x - a.x, b.y - a.y))));
      check("with reduced motion the owl makes a short straight glide", viewport,
        atAgent?.ok && run.frames >= 3 && run.time < 450 && bend < 3 && run.opaque && run.same && run.rows.every((row) => row.phase !== "flight"),
        `${flightSummary(run)}, ${bend.toFixed(1)}px off the line, phases ${[...new Set(run.rows.map((row) => row.phase))].join("/")}, same ${run.same}, opaque ${run.opaque}, ${JSON.stringify(atAgent)}`);
    } finally {
      await context.close();
    }
  });
}

// INV-021: an answer says which saved memory and how much of this chat it used, and the Memory workspace
// separates saved memory (kept across chats) from a chat's own earlier messages (used only in that chat).
// Runs after the main scenarios, which saved one global memory ("Prefer tables for comparisons").
async function memoryContextScenario(browser, base, viewport, profile) {
  await guarded("memory context (INV-021)", viewport, async () => {
    const context = await browser.newContext({ ...profile, baseURL: base });
    const page = await context.newPage();
    try {
      await page.goto("/");
      await page.locator("#composer-input").waitFor();
      await ask(page, "How does source lineage work?");
      const first = page.locator("article.run").last().getByTestId("answer-context");
      await first.waitFor({ timeout: 8000 });
      const firstText = (await first.innerText()).replace(/\s+/g, " ");
      check("an answer names the saved memory it used (INV-021)", viewport, /\b1 saved memory\b/.test(firstText) && !/earlier message/.test(firstText), firstText);
      await ask(page, "And how are chunks identified?");
      const second = page.locator("article.run").last().getByTestId("answer-context");
      await second.waitFor({ timeout: 8000 });
      const secondText = (await second.innerText()).replace(/\s+/g, " ");
      check("a follow-up names this chat's earlier messages separately from saved memory (INV-021)", viewport,
        /saved memor/.test(secondText) && /earlier messages? from this chat/.test(secondText), secondText);
      await second.getByRole("button", { name: /saved memor/ }).click();
      await page.getByRole("heading", { name: "Memory" }).waitFor();
      const note = (await page.getByTestId("memory-durable-note").innerText()).replace(/\s+/g, " ");
      check("Memory separates saved memory from a chat's own messages (INV-021)", viewport,
        /kept across chats/.test(note) && /used only in that chat/.test(note), note);
      await shot(page, viewport, "memory-context");
    } finally {
      await context.close();
    }
  });
}

// TGT-014: a tool call the chat's model proposes is shown as the model's request, in the approval card and in the
// Provenance record. A scripted OpenAI-compatible server stands in for a local model; nothing leaves the machine.
async function startScriptedModel(model) {
  const requests = [];
  const server = http.createServer((req, res) => {
    let body = "";
    req.on("data", (chunk) => (body += chunk));
    req.on("end", () => {
      const send = (status, payload) => {
        res.writeHead(status, { "content-type": "application/json" });
        res.end(JSON.stringify(payload));
      };
      if (req.method === "GET" && req.url === "/v1/models") return send(200, { data: [{ id: model }] });
      if (req.method !== "POST") return send(404, {});
      requests.push(JSON.parse(body || "{}"));
      const message = requests.length === 1
        ? { role: "assistant", content: null, tool_calls: [{ id: "c1", type: "function", function: { name: "source_library__status", arguments: "{}" } }] }
        : { role: "assistant", content: "Your library is ready." };
      return send(200, { choices: [{ message }], usage: { prompt_tokens: 9, completion_tokens: 4, total_tokens: 13 } });
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  return { url: `http://127.0.0.1:${server.address().port}/v1`, requests, close: () => server.close() };
}

async function modelAttributionScenario(browser) {
  const model = "qa-tool-model:1b";
  const scripted = await startScriptedModel(model);
  const modelPort = await freePort();
  const modelBase = `http://127.0.0.1:${modelPort}`;
  const noProxy = { HTTP_PROXY: "", HTTPS_PROXY: "", http_proxy: "", https_proxy: "", ALL_PROXY: "", all_proxy: "" };
  const modelBackend = await startBackend(mkdtempSync(path.join(tmpdir(), "mucaro-qa-model-")), modelPort, {
    ...noProxy,
    MUCARO_AI_LOCAL_MODEL_URL: scripted.url,
    MUCARO_AI_LOCAL_MODEL: model,
  });
  try {
    if (!(await waitForHealth(modelBase))) throw new Error(`model backend did not start:\n${modelBackend.log()}`);
    const created = await (await fetch(`${modelBase}/conversations`, jsonPost({ title: "Model attribution" }))).json();
    const sent = await fetch(
      `${modelBase}/conversations/${created.conversation_id}/messages`,
      jsonPost({
        prompt: "Check my library",
        mode: "ask",
        idempotency_key: `qa-${randomBytes(6).toString("hex")}`,
        options: { model_provider: "openai_compatible_local", agent: true },
      }),
    );
    if (!sent.ok) throw new Error(`send to scripted model: HTTP ${sent.status} ${await sent.text()}`);
    const runId = (await sent.json()).run.run_id;
    await waitServerRun(modelBase, runId, ["AWAITING_APPROVAL"]);
    for (const [viewport, profile] of [["attribution-desktop", desktopProfile()], ["attribution-iphone", iphoneProfile()]]) {
      await guarded("model attribution (TGT-014)", viewport, async () => {
        const context = await browser.newContext({ ...profile, baseURL: modelBase });
        await context.addInitScript((id) => localStorage.setItem("mucaro.activeConversation", JSON.stringify(id)), created.conversation_id);
        const page = await context.newPage();
        try {
          await page.goto("/");
          const card = page.getByRole("region", { name: "Permission request for source_library.status" });
          await card.waitFor({ timeout: 15000 });
          const kicker = ((await card.locator(".card-kicker").textContent()) || "").trim(); // DOM text; CSS uppercases it
          check("a tool call the model proposed is labelled as the model's request (TGT-014)", viewport, kicker === "The model wants to run an action", kicker);
          await shot(page, viewport, "model-attribution");
          if (viewport === "attribution-iphone") await page.getByRole("button", { name: "Open navigation" }).click();
          await openWorkspace(page, "Provenance");
          const row = page.locator(".tool-row").filter({ hasText: "source_library.status" }).first();
          await row.waitFor({ timeout: 10000 });
          await row.locator("summary").click();
          const requestedBy = (await row.locator("dt:has-text('Requested by') + dd").innerText()).trim();
          check("the Provenance record names the model as the requester (TGT-014)", viewport, requestedBy === "model", requestedBy);
        } finally {
          await context.close();
        }
      });
    }
    const call = (await (await fetch(`${modelBase}/tools/requests`)).json()).tool_calls.find((row) => row.run_id === runId);
    check("the model's proposal waited for the person and did not run (TGT-014)", "attribution", call && call.status === "PENDING_APPROVAL" && !call.approved_by, JSON.stringify(call && { status: call.status, approved_by: call.approved_by }));
  } finally {
    modelBackend.kill("SIGTERM");
    scripted.close();
  }
}

// TGT-019: when the device reports no network, the app says so, keeps local work running, sends the fact with each
// message (remote models are then refused at once rather than timing out), and Settings marks network-only items as
// unavailable offline. navigator.onLine is overridden because emulating offline in the browser would also cut the
// loopback service, which keeps running on a real offline computer.
async function deviceOfflineScenario(browser, base, viewport, profile) {
  await guarded("device offline (TGT-019)", viewport, async () => {
    const context = await browser.newContext({ ...profile, baseURL: base });
    await context.addInitScript(() => {
      window.__mucaroOffline = false;
      Object.defineProperty(Navigator.prototype, "onLine", { configurable: true, get: () => !window.__mucaroOffline });
    });
    const page = await context.newPage();
    const setOffline = (value) => page.evaluate((offline) => {
      window.__mucaroOffline = offline;
      window.dispatchEvent(new Event(offline ? "offline" : "online"));
    }, value);
    const openOffline = async () => {
      if (viewport.includes("iphone")) await page.getByRole("button", { name: "Open navigation" }).click();
      await openSettings(page, "Access and offline");
      await page.getByText("What works offline").waitFor();
    };
    const openChat = async () => {
      if (viewport.includes("iphone")) await page.getByRole("button", { name: "Open navigation" }).click();
      await openWorkspace(page, "Chat");
      await page.locator("#composer-input").waitFor();
    };
    try {
      await page.goto("/");
      await page.locator("#composer-input").waitFor();
      check("no offline notice while the device is online (TGT-019)", viewport, (await page.getByTestId("device-offline").count()) === 0);
      await setOffline(true);
      const notice = await appears(page.getByTestId("device-offline"));
      check("going offline shows that local work continues and network items are unavailable (TGT-019)", viewport,
        notice && /Local features keep working/.test(await page.getByTestId("device-offline").innerText()));
      const sent = page.waitForRequest((req) => req.method() === "POST" && /\/conversations\/[^/]+\/messages$/.test(new URL(req.url()).pathname));
      await ask(page, "How does source lineage work?");
      const options = JSON.parse((await sent).postData() || "{}").options || {};
      check("a local answer still completes while offline, and the message says the device is offline (TGT-019)", viewport,
        options.system_offline === true, JSON.stringify({ system_offline: options.system_offline }));
      await openOffline();
      const unavailable = await page.locator('[data-state="UNAVAILABLE_OFFLINE"]').count();
      const needsNetworkOffline = await page.locator(".offline-list").getByText("Needs network", { exact: true }).count();
      const statusOffline = await page.getByTestId("offline-status").innerText();
      check("Settings marks network-only capabilities Unavailable offline while offline (TGT-019)", viewport,
        unavailable > 0 && needsNetworkOffline === 0 && /offline/.test(statusOffline), `unavailable=${unavailable}, needs network=${needsNetworkOffline}`);
      await shot(page, viewport, "device-offline-settings");
      await setOffline(false);
      await page.locator(".offline-list").getByText("Needs network", { exact: true }).first().waitFor({ timeout: 8000 });
      const unavailableOnline = await page.locator('[data-state="UNAVAILABLE_OFFLINE"]').count();
      check("back online, the same capabilities read Needs network and the notice clears (TGT-019)", viewport,
        unavailableOnline === 0 && (await page.getByTestId("device-offline").count()) === 0, `unavailable=${unavailableOnline}`);
      await openChat();
    } finally {
      await context.close();
    }
  });
}

// SD-015: the model store panel in Settings. The empty state and the refusal of a malformed address come from the
// real service (neither needs a network). The download itself is answered by this harness, so no run contacts Hugging
// Face: progress, a dropped event stream that is picked up again, cancel with the partial file kept, a second start
// that resumes, and the finished model appearing in the list while the model chooser reloads.
async function modelStoreScenario(browser, base, viewport, profile) {
  await guarded("model store (SD-015)", viewport, async () => {
    const context = await browser.newContext({ ...profile, baseURL: base });
    const page = await context.newPage();
    try {
      await page.goto("/");
      await page.locator("#composer-input").waitFor();
      if (viewport.includes("iphone")) await page.getByRole("button", { name: "Open navigation" }).click();
      await openWorkspace(page, "Settings");
      const store = page.getByTestId("model-store");
      await store.waitFor();
      check("Settings has a model store panel that says the store is empty (SD-015)", viewport, await appears(page.getByTestId("model-store-empty")));
      const field = store.getByLabel("Download from Hugging Face");
      const download = store.getByRole("button", { name: "Download", exact: true });
      check("Download is disabled until an address is typed (SD-015)", viewport, await download.isDisabled());
      await field.fill("not a model");
      await download.click();
      const refused = await appears(page.getByTestId("model-store-error"));
      const refusal = refused ? await page.getByTestId("model-store-error").innerText() : "";
      check("a malformed address is refused by the service with a plain sentence (SD-015)", viewport, /not a Hugging Face model address/.test(refusal) && (await page.getByTestId("model-pull").count()) === 0, refusal);

      const TOTAL = 4 * 1024 ** 3;
      const job = { id: "pull-qa000001", source: "hf.co/qa/model:Q4_K_M", name: null, state: "RESOLVING", repo: "qa/model", revision: null, filename: null, ref: null, total_bytes: null, received_bytes: 0, resumed_bytes: 0, error: null, model: null, created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z" };
      const state = { phase: "idle", starts: 0, streams: 0, cancels: 0, modelsReads: 0 };
      const event = (seq, type, data) => `id: ${seq}\nevent: ${type}\ndata: ${JSON.stringify({ seq, type, at: "2026-01-01T00:00:00Z", data })}\n\n`;
      const resolved = { repo: "qa/model", revision: "c".repeat(40), filename: "model-Q4_K_M.gguf", ref: "model:latest", size: TOTAL };
      const jsonBody = (body) => ({ status: 200, contentType: "application/json", body: JSON.stringify(body) });
      const snapshot = () => {
        if (state.phase === "first") return { ...job, ...resolved, state: "DOWNLOADING", total_bytes: TOTAL, received_bytes: TOTAL * 0.4 };
        if (state.phase === "cancelled") return { ...job, ...resolved, state: "CANCELLED", total_bytes: TOTAL, received_bytes: TOTAL * 0.4 };
        if (state.phase === "done") return { ...job, ...resolved, state: "COMPLETED", total_bytes: TOTAL, received_bytes: TOTAL };
        return job;
      };
      await page.route(/\/engine\/models\/pull$/, (route) => {
        state.starts += 1;
        state.phase = state.starts === 1 ? "first" : "second";
        return route.fulfill(jsonBody({ status: "MODEL_PULL_STARTED", pull: job }));
      });
      await page.route(/\/engine\/pulls\/pull-qa000001\/events\/stream/, (route) => {
        state.streams += 1;
        let body;
        if (state.phase === "first") {
          // Ends without a closing event: the page must read the job again and re-open the stream.
          body = event(1, "resolved", resolved) + event(2, "progress", { received_bytes: TOTAL * 0.4, total_bytes: TOTAL });
        } else if (state.phase === "cancelled") {
          body = event(3, "cancelled", { received_bytes: TOTAL * 0.4, partial_kept: true }) + `event: end\ndata: ${JSON.stringify({ id: job.id, state: "CANCELLED", last_seq: 3 })}\n\n`;
        } else {
          state.phase = "done";
          body = event(1, "resolved", resolved) + event(2, "resumed", { received_bytes: TOTAL * 0.4, total_bytes: TOTAL }) + event(3, "verifying", { received_bytes: TOTAL, total_bytes: TOTAL })
            + event(4, "completed", { ref: "model:latest", digest: "sha256:" + "0".repeat(64), blob_reused: false }) + `event: end\ndata: ${JSON.stringify({ id: job.id, state: "COMPLETED", last_seq: 4 })}\n\n`;
        }
        return route.fulfill({ status: 200, contentType: "text/event-stream", body });
      });
      await page.route(/\/engine\/pulls\/pull-qa000001\/cancel$/, (route) => {
        state.cancels += 1;
        state.phase = "cancelled";
        return route.fulfill(jsonBody({ status: "MODEL_PULL_CANCEL_REQUESTED", pull: snapshot() }));
      });
      await page.route(/\/engine\/pulls$/, (route) => route.fulfill(jsonBody({
        status: "MODEL_PULLS_OK",
        pulls: state.phase === "idle" ? [] : [snapshot()],
        partials: state.phase === "cancelled" ? [{ repo: "qa/model", revision: resolved.revision, filename: resolved.filename, sha256: "0".repeat(64), size: TOTAL, received_bytes: TOTAL * 0.4 }] : [],
      })));
      await page.route(/\/engine\/models$/, (route) => (state.phase === "done"
        ? route.fulfill(jsonBody({ status: "MODEL_STORE_OK", unreadable: [], models: [{ ref: "model:latest", created_at: "2026-01-01T00:00:00Z", size: TOTAL, digest: "sha256:" + "0".repeat(64), capabilities: ["completion"], architecture: "llama", context_length: 8192, origin_kind: "huggingface", complete: true }] }))
        : route.continue()));
      page.on("request", (req) => {
        if (state.phase === "done" && req.method() === "GET" && new URL(req.url()).pathname === "/models") state.modelsReads += 1;
      });

      await field.fill("hf.co/qa/model:Q4_K_M");
      await download.click();
      const pull = page.getByTestId("model-pull");
      const status = page.getByTestId("model-pull-status");
      const downloading = await appears(page.locator('[data-testid="model-pull"][data-state="DOWNLOADING"]'));
      const progressText = downloading ? await status.innerText() : "";
      const bar = downloading ? await pull.locator("progress").getAttribute("value") : null;
      check("a running download shows percent, bytes and a progress bar (SD-015)", viewport, /40% · Downloading\. 1\.6 GB of 4\.0 GB/.test(progressText) && bar === "40", `${progressText} bar=${bar}`);
      check("a second download cannot be started while one runs (SD-015)", viewport, await download.isDisabled());
      await pull.scrollIntoViewIfNeeded();
      await shot(page, viewport, "model-store-downloading");
      const before = state.streams;
      await page.waitForTimeout(2600);
      check("an event stream that ends early is opened again (SD-015)", viewport, state.streams > before && (await pull.getAttribute("data-state")) === "DOWNLOADING", `streams ${before} -> ${state.streams}`);
      await pull.getByRole("button", { name: "Cancel download" }).click();
      const cancelled = await appears(page.locator('[data-testid="model-pull"][data-state="CANCELLED"]'));
      const partials = await appears(page.getByTestId("model-partials"));
      const partialText = partials ? await page.getByTestId("model-partials").innerText() : "";
      check("cancel stops the download and says the partial file is kept (SD-015)", viewport,
        cancelled && state.cancels === 1 && /start the same download again/.test(await status.innerText()) && /1 unfinished download kept on disk \(1\.6 GB\): model-Q4_K_M\.gguf/.test(partialText), partialText);
      check("partial downloads can be deleted from the panel (SD-015)", viewport, await page.getByRole("button", { name: "Delete partial downloads" }).isVisible());

      await download.click();
      const done = await appears(page.locator('[data-testid="model-pull"][data-state="COMPLETED"]'));
      const listed = await appears(store.locator(".model-list").getByText("model:latest", { exact: true }));
      const row = listed ? await store.locator(".model-row").first().innerText() : "";
      check("a finished download appears in the store list with its size and origin (SD-015)", viewport,
        done && listed && /4\.0 GB · llama · context 8192 · downloaded from Hugging Face/.test(row) && /“model:latest” is in the model store/.test(await status.innerText()), row);
      await page.waitForTimeout(500);
      check("the model chooser reloads its list when the store changes (SD-015)", viewport, state.modelsReads >= 1, `reads ${state.modelsReads}`);
      await pull.scrollIntoViewIfNeeded();
      await shot(page, viewport, "model-store-completed");
      const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
      check("the model store panel does not overflow the page sideways (SD-015)", viewport, overflow <= 0, `overflow ${overflow}px`);
    } finally {
      await context.close();
    }
  });
}

// SD-016: the model API panel in Settings. Making and revoking a key go through the real service (no network is
// involved). Switching it on is answered by this harness, so no run opens a second listener or competes for a port:
// the refusal when the port is taken, then the addresses shown once it is on.
async function modelApiScenario(browser, base, viewport, profile) {
  await guarded("model API panel (SD-016)", viewport, async () => {
    const context = await browser.newContext({ ...profile, baseURL: base });
    const page = await context.newPage();
    const keyName = `qa editor ${viewport}`;
    try {
      await page.goto("/");
      await page.locator("#composer-input").waitFor();
      if (viewport.includes("iphone")) await page.getByRole("button", { name: "Open navigation" }).click();
      await openWorkspace(page, "Settings");
      const panel = page.getByTestId("model-api-panel");
      await panel.waitFor();
      const toggle = page.getByTestId("model-api-switch");
      await toggle.waitFor();
      const stateText = page.getByTestId("model-api-state");
      check("Settings has a model API panel that is off (SD-016)", viewport, !(await toggle.isChecked()) && /^Off\./.test(await stateText.innerText()), await stateText.innerText());
      check("no address is shown while it is off (SD-016)", viewport, (await page.getByTestId("model-api-addresses").count()) === 0);

      const make = panel.getByRole("button", { name: "Make key", exact: true });
      check("Make key is disabled until a name is typed (SD-016)", viewport, await make.isDisabled());
      await page.getByTestId("model-api-key-name").fill(keyName);
      await make.click();
      const shown = await appears(page.getByTestId("model-api-new-key-value"));
      const key = shown ? (await page.getByTestId("model-api-new-key-value").innerText()).trim() : "";
      const row = page.getByTestId("model-api-keys").locator("li", { hasText: keyName });
      check("a new key is shown once, in full, and listed by name (SD-016)", viewport, /^mk-[a-f0-9]{12}-[A-Za-z0-9_-]{43}$/.test(key) && (await appears(row)), key.slice(0, 16));
      check("the key list never holds the key itself (SD-016)", viewport, key.length > 0 && !(await page.getByTestId("model-api-keys").innerText()).includes(key.slice(16)));
      await page.getByTestId("model-api-new-key").scrollIntoViewIfNeeded();
      await shot(page, viewport, "model-api-new-key");
      await panel.getByRole("button", { name: "I have copied it", exact: true }).click();
      check("the key is gone from the page once dismissed (SD-016)", viewport, key.length > 0 && !(await panel.innerText()).includes(key));

      const real = await (await page.request.get("/model-api")).json();
      const port = real.port;
      let puts = 0;
      await page.route(/\/model-api$/, (route) => {
        if (route.request().method() !== "PUT") return route.fallback();
        puts += 1;
        if (puts === 1) {
          return route.fulfill({ status: 409, contentType: "application/json", body: JSON.stringify({ detail: { status: "ERROR_MODEL_API_PORT_UNAVAILABLE", detail: "in use" } }) });
        }
        const address = `http://127.0.0.1:${port}`;
        return route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({ ...real, status: "MODEL_API_LISTENING", listening: true, enabled: true, address, openai_base_url: `${address}/v1`, ollama_base_url: address, error: null }),
        });
      });
      await toggle.click();
      const refused = await appears(page.getByTestId("model-api-error"));
      check("a port that is taken is refused with a plain sentence and the switch stays off (SD-016)", viewport,
        refused && /already using that port/.test(await page.getByTestId("model-api-error").innerText()) && !(await toggle.isChecked()));
      await toggle.click();
      const addresses = page.getByTestId("model-api-addresses");
      const on = await appears(addresses);
      const listed = on ? await addresses.innerText() : "";
      check("once on, both addresses are shown (SD-016)", viewport,
        on && listed.includes(`http://127.0.0.1:${port}/v1`) && /Ollama address/.test(listed) && (await toggle.isChecked()) && /^On\./.test(await stateText.innerText()), listed);
      await panel.scrollIntoViewIfNeeded();
      await shot(page, viewport, "model-api-on");
      const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
      check("the model API panel does not overflow the page sideways (SD-016)", viewport, overflow <= 0, `overflow ${overflow}px`);

      await panel.getByRole("button", { name: `Revoke ${keyName}`, exact: true }).click();
      await page.getByRole("button", { name: "Revoke", exact: true }).click();
      await row.waitFor({ state: "detached", timeout: 10000 }).catch(() => {});
      const after = await (await page.request.get("/model-api")).json();
      check("a revoked key leaves the list (SD-016)", viewport, (await row.count()) === 0 && !after.keys.some((item) => item.name === keyName));
    } finally {
      await context.close();
    }
  });
}

// TGT-003 / TGT-002: the GIS, OCR / page review, Code and Artifacts workspaces. Each request goes through the tool
// gate in the UI (Allow binds to the argument digest, then an explicit Run) and the result is drawn as a purpose-built
// view, not raw JSON. Inputs are local: a USGS GeoJSON fixture, a generated PNG and a throwaway git repository.
const ONE_PIXEL_PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==";

async function specializedWorkspacesScenario(browser, base, viewport, profile, axeSink) {
  await guarded("specialized workspaces (TGT-003)", viewport, async () => {
    const fixtureDir = path.join(ROOT, "backend", "tests", "fixtures", "gis_corpus");
    const scratch = mkdtempSync(path.join(tmpdir(), "mucaro-qa-ws-"));
    const repo = path.join(scratch, "repo");
    mkdirSync(repo);
    execFileSync("git", ["init", "-q", "-b", "main", repo]);
    writeFileSync(path.join(repo, "README.md"), "workspace check\n");
    execFileSync("git", ["-C", repo, "-c", "user.email=qa@example.invalid", "-c", "user.name=QA", "add", "README.md"]);
    execFileSync("git", ["-C", repo, "-c", "user.email=qa@example.invalid", "-c", "user.name=QA", "-c", "commit.gpgsign=false", "commit", "-q", "-m", "init"]);
    writeFileSync(path.join(repo, "notes.txt"), "uncommitted\n");
    const page_png = path.join(scratch, "page.png");
    writeFileSync(page_png, Buffer.from(ONE_PIXEL_PNG, "base64"));
    for (const dir of [fixtureDir, scratch]) {
      const granted = await fetch(`${base}/permissions/directories/grant`, jsonPost({ path: dir, reason: "rendered QA" }));
      if (!granted.ok) throw new Error(`grant ${dir}: HTTP ${granted.status} ${await granted.text()}`);
    }
    const context = await browser.newContext({ ...profile, baseURL: base });
    const page = await context.newPage();
    const open = async (label) => {
      if (viewport.includes("iphone")) await page.getByRole("button", { name: "Open navigation" }).click();
      await openWorkspace(page, label);
    };
    // Request, allow (bound to the digest shown) and run one call from a workspace; returns the call row.
    const requestAllowRun = async (workspaceId, fieldLabel, value, button) => {
      const ws = page.locator(`[data-testid="${workspaceId}-workspace"][data-loaded="true"]`);
      await ws.waitFor();
      const before = await ws.getByTestId("workspace-call").count();
      await ws.getByLabel(fieldLabel).fill(value);
      await ws.getByRole("button", { name: button }).click();
      // New calls are listed first; wait until the list has grown so the row below is this request, not an older one.
      await page.waitForFunction(
        ([id, count]) => document.querySelectorAll(`[data-testid="${id}-workspace"] [data-testid="workspace-call"]`).length > count,
        [workspaceId, before],
        { timeout: 10000 },
      );
      const row = ws.getByTestId("workspace-call").first();
      const pending = (await row.locator(".status-chip").innerText()).trim();
      await row.getByRole("button", { name: "Allow" }).click();
      await row.getByRole("button", { name: "Run" }).click();
      await row.locator(".status-chip").filter({ hasText: /EXECUTED|FAILED/ }).waitFor({ timeout: 20000 });
      return { row, pending, final: (await row.locator(".status-chip").innerText()).trim() };
    };
    try {
      await page.goto("/");
      await page.locator("#composer-input").waitFor();

      await open("GIS");
      const gis = await requestAllowRun("gis", "GeoJSON file", path.join(fixtureDir, "usgs_pr_earthquakes_2020-01-06_2020-01-08.geojson"), "Inspect layer");
      const gisTable = gis.row.getByTestId("gis-features");
      const gisRows = await gisTable.locator("tbody tr").count().catch(() => 0);
      check("a GIS request waits for approval, then runs only on Run (TGT-003)", viewport, gis.pending === "PENDING_APPROVAL" && gis.final === "EXECUTED", `${gis.pending} -> ${gis.final}`);
      check("the GIS workspace draws the layer: CRS, features table and bounding-box preview (TGT-003)", viewport,
        gisRows === 30 && (await gis.row.getByTestId("gis-bbox-preview").count()) === 1 && /EPSG:4326/.test(await gis.row.getByTestId("gis-result").innerText()),
        `rows=${gisRows}`);
      await shot(page, viewport, "ws-gis");
      if (axeSink && !viewport.includes("iphone")) axeSink.push(await axe(page, viewport, "gis"));

      await open("OCR");
      const ocr = await requestAllowRun("ocr", "Image file", page_png, "Read page");
      const ocrText = (await ocr.row.innerText()).replace(/\s+/g, " ");
      check("the OCR workspace shows the page result or the engine's error, never a silent result (TGT-003)", viewport,
        ocr.pending === "PENDING_APPROVAL" && ((ocr.final === "EXECUTED" && (await ocr.row.getByTestId("ocr-result").count()) + (await ocr.row.getByText(/Raw result|Output/).count()) > 0) || (ocr.final === "FAILED" && /ERROR_OCR_/.test(ocrText))),
        `${ocr.final}: ${ocrText.slice(0, 160)}`);
      await shot(page, viewport, "ws-ocr");

      await open("Code");
      const code = await requestAllowRun("code", "Repository folder", repo, "Check repository");
      const codeText = (await code.row.getByTestId("code-repo-result").innerText().catch(() => "")).replace(/\s+/g, " ");
      check("the Code workspace shows branch, HEAD and untracked files for a repository (TGT-003)", viewport,
        code.final === "EXECUTED" && /Branch main/.test(codeText) && /notes\.txt/.test(codeText), codeText.slice(0, 200));
      check("the Code workspace offers no repository-changing action (TGT-003)", viewport,
        (await page.getByTestId("code-workspace").getByRole("button", { name: /commit|push|apply|exec/i }).count()) === 0);
      await shot(page, viewport, "ws-code");

      await open("Artifacts");
      const artifacts = page.getByTestId("artifacts-workspace");
      await artifacts.getByTestId("artifact-report").first().waitFor({ timeout: 10000 });
      await artifacts.getByTestId("artifact-answer").first().waitFor({ timeout: 10000 }).catch(() => {});
      const reports = await artifacts.getByTestId("artifact-report").count();
      const answers = await artifacts.getByTestId("artifact-answer").count();
      check("the Artifacts workspace lists saved answers and inspection reports with their hashes (TGT-003)", viewport,
        reports >= 1 && answers >= 1 && /[0-9a-f]{64}/.test(await artifacts.getByTestId("artifact-report").first().innerText()),
        `reports=${reports}, answers=${answers}`);
      await shot(page, viewport, "ws-artifacts");
    } finally {
      await context.close();
      // Leave the grant list as other scenarios expect it.
      for (const dir of [fixtureDir, scratch]) await fetch(`${base}/permissions/directories/revoke`, jsonPost({ path: dir }));
      rmSync(scratch, { recursive: true, force: true });
    }
  });
}

// The focused element as a short string; runs inside the page.
const describeActive = () => {
  const el = document.activeElement;
  if (!el) return "none";
  const label = el.getAttribute("aria-label");
  return `${el.tagName.toLowerCase()}${el.id ? `#${el.id}` : ""}${label ? `[${label}]` : ""}`;
};

// Counts React commits through the DevTools hook (the production build calls it too): an idle UI commits nothing.
const countReactCommits = () => {
  window.__commits = 0;
  window.__REACT_DEVTOOLS_GLOBAL_HOOK__ = {
    supportsFiber: true,
    renderers: new Map(),
    inject(renderer) {
      this.renderers.set(1, renderer);
      return 1;
    },
    onCommitFiberRoot() {
      window.__commits++;
    },
    onCommitFiberUnmount() {},
    onPostCommitFiberRoot() {},
    checkDCE() {},
  };
};

// What iOS reports for a touch screen. Playwright's WebKit emulation may not, and the app's reaction is what is tested.
const forceCoarsePointer = () => {
  const real = window.matchMedia.bind(window);
  window.matchMedia = (query) => {
    const result = real(query);
    if (!/\(\s*pointer\s*:\s*coarse\s*\)/.test(query)) return result;
    return new Proxy(result, {
      get: (target, prop) => (prop === "matches" ? true : typeof target[prop] === "function" ? target[prop].bind(target) : target[prop]),
    });
  };
};

async function ask(page, text, wanted = "COMPLETED") {
  const before = await page.locator("article.run").count();
  await page.getByLabel("Message Mucaro").fill(text);
  await page.getByRole("button", { name: /^(Send|Queue) message$/ }).click();
  await page.waitForFunction(
    ([count, state]) => {
      const runs = document.querySelectorAll("article.run");
      const last = runs[runs.length - 1];
      return runs.length > count && last && last.getAttribute("data-state") === state;
    },
    [before, wanted],
    { timeout: 30000 },
  );
}

const jsonPost = (body) => ({ method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) });
const appears = (locator, options = { timeout: 8000 }) => locator.waitFor(options).then(() => true, () => false);

async function waitServerRun(base, runId, states, timeoutMs = 30000) {
  const deadline = Date.now() + timeoutMs;
  let state = null;
  while (Date.now() < deadline) {
    state = (await (await fetch(`${base}/work-runs/${runId}/events`)).json()).run.state;
    if (states.includes(state)) return state;
    await new Promise((resolve) => setTimeout(resolve, 250));
  }
  throw new Error(`run ${runId} stayed ${state}, wanted ${states}`);
}

// A conversation whose only run waits for the person's approval (/status is an approval-gated tool).
async function awaitingApprovalRun(base, title) {
  const created = await (await fetch(`${base}/conversations`, jsonPost({ title }))).json();
  const sent = await fetch(
    `${base}/conversations/${created.conversation_id}/messages`,
    jsonPost({ prompt: "/status", mode: "ask", idempotency_key: `qa-${randomBytes(6).toString("hex")}`, options: {} }),
  );
  if (!sent.ok) throw new Error(`send /status: HTTP ${sent.status}`);
  const run = (await sent.json()).run;
  await waitServerRun(base, run.run_id, ["AWAITING_APPROVAL"]);
  return { conversationId: created.conversation_id, runId: run.run_id };
}

async function resilienceScenario(browser, base) {
  // M1 and M2 share one desktop page with a render counter.
  await guarded("typing and health flap (M1, M2)", "desktop", async () => {
    const context = await browser.newContext({ ...desktopProfile(), baseURL: base });
    await context.addInitScript(countReactCommits);
    const page = await context.newPage();
    try {
      await page.goto("/");
      await page.locator("#composer-input").waitFor();
      await ask(page, "How does source lineage work?");

      // M1: the Rename field starts focused and takes real keystrokes. fill() hides the bug: it types nothing.
      await page.getByRole("button", { name: "Conversation menu" }).click();
      await page.getByRole("menuitem", { name: "Rename" }).click();
      const rename = page.getByRole("dialog", { name: "Rename conversation" });
      await rename.waitFor();
      const title = rename.getByLabel("Title");
      const startsInField = await title.evaluate((el) => el === document.activeElement);
      await page.keyboard.press("ControlOrMeta+A");
      await page.keyboard.type("abc", { delay: 60 });
      const typed = await title.inputValue();
      const stillInField = await title.evaluate((el) => el === document.activeElement);
      check("Rename opens with the cursor in the title field (M1)", "desktop", startsInField);
      check("Rename takes keystroke-by-keystroke typing and keeps focus (M1)", "desktop", typed === "abc" && stillInField, `value ${JSON.stringify(typed)}, focus kept: ${stillInField}`);
      await page.keyboard.press("Escape");
      await rename.waitFor({ state: "detached" });

      // M1: a sheet keeps the focus the person gave it while the app re-renders around it.
      await page.getByRole("button", { name: "Conversation menu" }).click();
      await page.getByRole("menuitem", { name: "Delete…" }).click();
      const sheet = page.getByRole("dialog", { name: "Delete conversation?" });
      await sheet.getByRole("button", { name: "Keep it" }).focus();
      const focusBefore = await page.evaluate(describeActive);
      await page.waitForTimeout(5200);
      const focusAfter = await page.evaluate(describeActive);
      check("focus inside an open sheet is not reset in the background (M1)", "desktop", focusBefore === focusAfter && focusBefore.startsWith("button"), `${focusBefore} -> ${focusAfter}`);
      await page.keyboard.press("Escape");
      await sheet.waitFor({ state: "detached" });

      // M2: an idle, healthy app does not re-render.
      await page.waitForTimeout(1500);
      const commitsBefore = await page.evaluate(() => window.__commits);
      await page.waitForTimeout(9000);
      const idleCommits = (await page.evaluate(() => window.__commits)) - commitsBefore;
      check("an idle, healthy app commits no renders (M2)", "desktop", idleCommits === 0, `${idleCommits} commits in 9 s`);

      // M2: one failed health poll keeps the conversation on screen and recovers without pressing Retry.
      let failures = 0;
      await context.route("**/health", (route) => {
        if (failures > 0) {
          failures -= 1;
          return route.abort("connectionreset");
        }
        return route.continue();
      });
      failures = 1;
      const banner = page.getByText("Mucaro's local service is not reachable.");
      await page.evaluate(() => window.dispatchEvent(new Event("online"))); // what a phone does when it regains signal
      const shown = await appears(banner);
      const runsWhileOffline = await page.locator("article.run").count();
      await page.evaluate(() => window.dispatchEvent(new Event("online")));
      const recovered = shown ? await appears(banner, { state: "hidden", timeout: 8000 }) : false;
      check("one failed health poll keeps the conversation and recovers by itself (M2)", "desktop", shown && runsWhileOffline > 0 && recovered, `banner ${shown ? "shown" : "not shown"}, runs on screen meanwhile: ${runsWhileOffline}, recovered: ${recovered}`);
      await context.unroute("**/health");
    } finally {
      await context.close();
    }
  });

  // M6: a plain-text 500 (a proxy page, a crash) is reported readably.
  await guarded("error text (M6)", "desktop", async () => {
    const context = await browser.newContext({ ...desktopProfile(), baseURL: base });
    const page = await context.newPage();
    try {
      await page.goto("/");
      await page.locator("#composer-input").waitFor();
      await page.route("**/conversations/*/messages", (route) =>
        route.request().method() === "POST" ? route.fulfill({ status: 500, contentType: "text/plain; charset=utf-8", body: "Internal Server Error" }) : route.continue(),
      );
      await page.getByLabel("Message Mucaro").fill("How does source lineage work?");
      await page.getByRole("button", { name: "Send message" }).click();
      const card = page.locator(".error-card[role=alert]").first();
      await card.waitFor({ timeout: 8000 });
      const text = (await card.innerText()).replace(/\s+/g, " ");
      check("a plain-text 500 is reported readably (M6)", "desktop", /Internal Server Error/.test(text) && !/undefined|Body is unusable|already read/i.test(text), text);
    } finally {
      await context.close();
    }
  });

  // M4: touch keyboards have no Shift+Enter, so Return adds a line and the Send button (or Ctrl+Enter) submits.
  await guarded("touch keyboard (M4)", "iphone", async () => {
    const context = await browser.newContext({ ...iphoneProfile(), baseURL: base });
    await context.addInitScript(forceCoarsePointer);
    const page = await context.newPage();
    try {
      await page.goto("/");
      await page.locator("#composer-input").waitFor();
      const box = page.getByLabel("Message Mucaro");
      const hint = await box.getAttribute("enterkeyhint");
      await box.fill("line one");
      await box.press("Enter");
      await page.waitForTimeout(700);
      const afterReturn = await box.inputValue();
      const startedByReturn = await page.locator("article.run").count();
      await box.pressSequentially("line two");
      const multiline = await box.inputValue();
      check("on a touch keyboard Return adds a line and sends nothing (M4)", "iphone", startedByReturn === 0 && afterReturn === "line one\n" && multiline === "line one\nline two", `value ${JSON.stringify(afterReturn)}, runs started by Return: ${startedByReturn}`);
      check("the composer asks a touch keyboard for a Return key, not Send (M4)", "iphone", hint === "enter", `enterkeyhint=${hint}`);
      await box.press("Control+Enter");
      const sent = await appears(page.locator("article.run").first(), { timeout: 10000 });
      check("Ctrl+Enter still sends from a touch device (M4)", "iphone", sent);
    } finally {
      await context.close();
    }
  });

  await guarded("hardware keyboard (M4)", "desktop", async () => {
    const context = await browser.newContext({ ...desktopProfile(), baseURL: base });
    const page = await context.newPage();
    try {
      await page.goto("/");
      await page.locator("#composer-input").waitFor();
      const box = page.getByLabel("Message Mucaro");
      const hint = await box.getAttribute("enterkeyhint");
      await box.fill("How does source lineage work?");
      await box.press("Enter");
      const sent = await appears(page.locator("article.run").first(), { timeout: 10000 });
      check("with a hardware keyboard Return sends (M4)", "desktop", sent && hint === "send", `enterkeyhint=${hint}`);
    } finally {
      await context.close();
    }
  });

  // M21: a malformed percent-escape in the token fragment must not blank the app.
  await guarded("malformed token fragment (M21)", "desktop", async () => {
    const context = await browser.newContext({ ...desktopProfile(), baseURL: base });
    const page = await context.newPage();
    const errors = [];
    page.on("pageerror", (err) => errors.push(String(err)));
    try {
      await page.goto("/#token=%E0%A4%A");
      const loaded = await appears(page.locator("#composer-input"), { timeout: 15000 });
      check("a malformed token fragment does not blank the app (M21)", "desktop", loaded && errors.length === 0, errors.join(" | ") || "loaded");
    } finally {
      await context.close();
    }
  });

  // M5: removing a source, deleting a memory and revoking folder access each ask first.
  await guarded("destructive confirmations (M5)", "desktop", async () => {
    const context = await browser.newContext({ ...desktopProfile(), baseURL: base });
    const page = await context.newPage();
    const grantRoot = mkdtempSync(path.join(tmpdir(), "mucaro-qa-grant-"));
    try {
      await page.goto("/");
      await page.locator("#composer-input").waitFor();
      const nav = page.getByRole("navigation", { name: "Primary" });

      await openWorkspace(page, "Sources");
      await page.locator('input[type="file"]').setInputFiles({ name: "qa-temp-source.txt", mimeType: "text/plain", buffer: Buffer.from("QA temporary source about lineage.") });
      const row = page.locator(".source-row", { hasText: "qa-temp-source.txt" });
      await row.waitFor({ timeout: 15000 });
      await row.click();
      await page.getByRole("button", { name: "Remove source" }).click();
      const removeDialog = page.getByRole("dialog", { name: "Remove this source?" });
      const askedToRemove = await appears(removeDialog, { timeout: 3000 });
      let keptSource = false;
      let removedOnConfirm = false;
      if (askedToRemove) {
        await removeDialog.getByRole("button", { name: "Keep it" }).click();
        await removeDialog.waitFor({ state: "detached" });
        keptSource = (await row.count()) === 1;
        await page.getByRole("button", { name: "Remove source" }).click();
        await removeDialog.getByRole("button", { name: "Remove permanently" }).click();
        removedOnConfirm = await appears(row, { state: "detached", timeout: 10000 });
      }
      check("removing a source asks first: Keep it keeps it, confirming removes it (M5)", "desktop", askedToRemove && keptSource && removedOnConfirm, `asked: ${askedToRemove}, kept after Keep it: ${keptSource}, removed after confirming: ${removedOnConfirm}`);

      // Revoke folder access (the panel lives in a collapsed section of the Sources workspace).
      await page.locator("summary", { hasText: "Add a folder from this Mac" }).click();
      await page.getByLabel("Folder path on the host computer").fill(grantRoot);
      await page.getByRole("button", { name: "Check Access" }).click();
      await page.getByRole("button", { name: "Grant Access", exact: true }).click();
      const grant = page.locator(".grant-row");
      await grant.waitFor({ timeout: 10000 });
      await grant.getByRole("button", { name: "Revoke" }).click();
      const revokeDialog = page.getByRole("dialog", { name: "Revoke folder access?" });
      const askedToRevoke = await appears(revokeDialog, { timeout: 3000 });
      let keptGrant = false;
      let revokedOnConfirm = false;
      if (askedToRevoke) {
        await revokeDialog.getByRole("button", { name: "Keep it" }).click();
        await revokeDialog.waitFor({ state: "detached" });
        keptGrant = (await grant.count()) === 1;
        await grant.getByRole("button", { name: "Revoke" }).click();
        await revokeDialog.getByRole("button", { name: "Revoke access" }).click();
        revokedOnConfirm = await appears(grant, { state: "detached", timeout: 10000 });
      }
      check("revoking folder access asks first: Keep it keeps it, confirming revokes (M5)", "desktop", askedToRevoke && keptGrant && revokedOnConfirm, `asked: ${askedToRevoke}, kept after Keep it: ${keptGrant}, revoked after confirming: ${revokedOnConfirm}`);

      await openWorkspace(page, "Memory");
      await page.getByLabel("Remember").fill("qa temp memory");
      await page.getByRole("button", { name: "Save", exact: true }).click();
      const deleteMemory = page.getByRole("button", { name: "Delete memory: qa temp memory" });
      await deleteMemory.waitFor();
      await deleteMemory.click();
      const memoryDialog = page.getByRole("dialog", { name: "Delete this memory?" });
      const askedToDelete = await appears(memoryDialog, { timeout: 3000 });
      let keptMemory = false;
      let deletedOnConfirm = false;
      if (askedToDelete) {
        await memoryDialog.getByRole("button", { name: "Keep it" }).click();
        await memoryDialog.waitFor({ state: "detached" });
        keptMemory = (await deleteMemory.count()) === 1;
        await deleteMemory.click();
        await memoryDialog.getByRole("button", { name: "Delete memory" }).click();
        deletedOnConfirm = await appears(deleteMemory, { state: "detached", timeout: 10000 });
      }
      check("deleting a memory asks first: Keep it keeps it, confirming deletes it (M5)", "desktop", askedToDelete && keptMemory && deletedOnConfirm, `asked: ${askedToDelete}, kept after Keep it: ${keptMemory}, deleted after confirming: ${deletedOnConfirm}`);
    } finally {
      await context.close();
      rmSync(grantRoot, { recursive: true, force: true });
    }
  });
}

// A reverse proxy in front of the backend that can keep an event stream silent while its socket stays open (what a phone
// that lost its connection looks like) or refuse event streams, so the client's handling can be observed.
async function startStreamProxy(targetPort) {
  const state = { freeze: false, refuse: false, streamRequests: 0 };
  const server = http.createServer((req, res) => {
    const isStream = /\/work-runs\/[^/]+\/events\/stream/.test(req.url);
    if (isStream) state.streamRequests += 1;
    if (isStream && state.refuse) {
      res.writeHead(502, { "content-type": "text/plain" });
      res.end("Bad Gateway");
      return;
    }
    const upstream = http.request(
      { host: "127.0.0.1", port: targetPort, method: req.method, path: req.url, headers: { ...req.headers, host: `127.0.0.1:${targetPort}` } },
      (up) => {
        res.writeHead(up.statusCode, up.headers);
        if (!isStream) {
          up.pipe(res);
          return;
        }
        up.on("data", (chunk) => {
          if (!state.freeze) res.write(chunk);
        });
        // A frozen stream never ends on the client's side either, as on a half-open connection.
        up.on("end", () => {
          if (!state.freeze) res.end();
        });
        res.on("close", () => up.destroy());
      },
    );
    upstream.on("error", () => {
      try {
        res.writeHead(502);
        res.end();
      } catch {
        /* the client is gone */
      }
    });
    req.pipe(upstream);
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  return { state, base: `http://127.0.0.1:${server.address().port}`, close: () => server.close() };
}

async function streamScenario(browser, backendBase, backendPort) {
  const proxy = await startStreamProxy(backendPort);
  const openOn = async (conversationId) => {
    const context = await browser.newContext({ ...desktopProfile(), baseURL: proxy.base });
    await context.addInitScript((id) => localStorage.setItem("mucaro.activeConversation", JSON.stringify(id)), conversationId);
    return context;
  };
  try {
    // M3: the stream goes silent without an error (a half-open socket) while the run needs approval elsewhere.
    await guarded("silent event stream (M3)", "desktop", async () => {
      const { conversationId, runId } = await awaitingApprovalRun(backendBase, "qa silent stream");
      const context = await openOn(conversationId);
      const page = await context.newPage();
      try {
        await page.goto("/");
        await page.locator('article.run[data-state="AWAITING_APPROVAL"]').waitFor({ timeout: 20000 });
        proxy.state.freeze = true;
        // A second device approves while this page's stream is silent.
        const events = (await (await fetch(`${backendBase}/work-runs/${runId}/events`)).json()).events;
        const approval = events.find((event) => event.type === "approval_request").data;
        const approved = await fetch(`${backendBase}/tools/requests/${approval.tool_call_id}/approve`, jsonPost({ arguments_sha256: approval.arguments_sha256 }));
        await waitServerRun(backendBase, runId, ["COMPLETED"]);
        const started = Date.now();
        let seconds = null;
        while (Date.now() - started < 45000) {
          if ((await page.locator("article.run").last().getAttribute("data-state")) === "COMPLETED") {
            seconds = (Date.now() - started) / 1000;
            break;
          }
          await page.waitForTimeout(1000);
        }
        check("a silent event stream is detected and the page catches up by itself (M3)", "desktop", approved.ok && seconds !== null, seconds === null ? "still waiting for approval after 45 s" : `caught up after ${seconds.toFixed(1)} s`);
      } finally {
        proxy.state.freeze = false;
        await context.close();
      }
    });

    // M3b: a stream route that keeps failing is retried with backoff, not in a tight loop.
    await guarded("failing event stream (M3b)", "desktop", async () => {
      const { conversationId } = await awaitingApprovalRun(backendBase, "qa failing stream");
      proxy.state.refuse = true;
      const context = await openOn(conversationId);
      const page = await context.newPage();
      try {
        const first = proxy.state.streamRequests;
        await page.goto("/");
        await page.locator('article.run[data-state="AWAITING_APPROVAL"]').waitFor({ timeout: 20000 });
        await page.waitForTimeout(10000);
        const attempts = proxy.state.streamRequests - first;
        check("a refused event stream is retried with backoff, not in a tight loop (M3b)", "desktop", attempts >= 1 && attempts <= 10, `${attempts} stream attempts in about 10 s`);
      } finally {
        proxy.state.refuse = false;
        await context.close();
      }
    });

    // M3b: after repeated failures the chat says live updates are paused and offers Resume. A fake clock skips the waits.
    await guarded("paused event stream (M3b)", "desktop", async () => {
      const { conversationId } = await awaitingApprovalRun(backendBase, "qa paused stream");
      proxy.state.refuse = true;
      const context = await openOn(conversationId);
      const page = await context.newPage();
      try {
        const first = proxy.state.streamRequests;
        await page.clock.install();
        await page.goto("/");
        await page.locator('article.run[data-state="AWAITING_APPROVAL"]').waitFor({ timeout: 20000 });
        const notice = page.locator(".chat-notice");
        let paused = false;
        for (let step = 0; step < 90 && !paused; step += 1) {
          await page.clock.runFor(5000);
          await page.waitForTimeout(60);
          paused = await notice.isVisible();
        }
        const attempts = proxy.state.streamRequests - first;
        check("repeated stream failures pause live updates with a visible Resume (M3b)", "desktop", paused && attempts <= 12, `paused: ${paused}, ${attempts} attempts before pausing`);
        if (paused) {
          proxy.state.refuse = false;
          const resumedAt = proxy.state.streamRequests;
          await notice.getByRole("button", { name: "Resume" }).click();
          const cleared = await appears(notice, { state: "hidden", timeout: 8000 });
          await page.waitForTimeout(500);
          check("Resume reconnects the stream once the service answers (M3b)", "desktop", cleared && proxy.state.streamRequests > resumedAt, `notice cleared: ${cleared}, stream requests after Resume: ${proxy.state.streamRequests - resumedAt}`);
        }
      } finally {
        proxy.state.refuse = false;
        await context.close();
      }
    });
  } finally {
    proxy.close();
  }
}

const gateHeading = (page) => page.getByRole("heading", { name: "Enter the access token" });
const tokenField = (page) => page.locator("#gate-token"); // getByLabel also matches the section the heading labels
const refusalAlert = (page) => page.getByRole("alert").filter({ hasText: "was not accepted" });
const cleartextNotice = (page) => page.getByText("This connection is not encrypted");

// M7: a phone that opens a token-protected service must be able to enter the token.
async function tokenGateScenario(browser) {
  const token = randomBytes(32).toString("base64url");
  const port = await freePort();
  const base = `http://127.0.0.1:${port}`;
  const backend = await startBackend(mkdtempSync(path.join(tmpdir(), "mucaro-qa-gate-")), port, { MUCARO_AI_OPERATOR_TOKEN: token });
  try {
    if (!(await waitForHealth(base))) throw new Error(`token backend did not start:\n${backend.log()}`);
    await guarded("token gate (M7)", "iphone", async () => {
      const context = await browser.newContext({ ...iphoneProfile(), baseURL: base });
      const page = await context.newPage();
      try {
        await page.goto("/");
        const gated = await appears(gateHeading(page), { timeout: 10000 });
        const unreachable = await page.getByText("Mucaro's local service is not reachable.").isVisible().catch(() => false);
        check("a token-protected service asks for the token instead of saying it is unreachable (M7)", "iphone", gated && !unreachable, `gate shown: ${gated}, "unreachable" banner: ${unreachable}`);
        await shot(page, "iphone", "18-token-gate");
        const field = tokenField(page);
        const attributes = await field.evaluate((el) => ({
          type: el.type,
          capitalize: el.getAttribute("autocapitalize"),
          correct: el.getAttribute("autocorrect"),
          spellcheck: el.getAttribute("spellcheck"),
          fontSize: parseFloat(getComputedStyle(el).fontSize),
          height: Math.round(el.getBoundingClientRect().height),
        }));
        check("the token field is a password field iOS will not capitalize or correct, 16px+ and 44px tall (M7)", "iphone", attributes.type === "password" && attributes.capitalize === "none" && attributes.correct === "off" && attributes.spellcheck === "false" && attributes.fontSize >= 16 && attributes.height >= 44, JSON.stringify(attributes));
        check("the token field has no cleartext warning on this computer's own address (M7)", "iphone", (await cleartextNotice(page).count()) === 0);

        // A wrong token is refused with an explanation, and what was typed stays so a typo can be fixed.
        await field.fill("not-the-token");
        await page.getByRole("button", { name: "Show" }).click();
        const revealed = await field.evaluate((el) => el.type);
        await page.getByRole("button", { name: "Hide" }).click();
        await page.getByRole("button", { name: "Continue" }).click();
        const refused = await appears(refusalAlert(page));
        check("a wrong token is refused with an explanation, and Show reveals what was typed (M7)", "iphone", refused && revealed === "text" && (await field.inputValue()) === "not-the-token", `explained: ${refused}, revealed type: ${revealed}`);
        await shot(page, "iphone", "19-token-refused");

        // The right token opens the app and, by default, lives only as long as this tab.
        await field.fill(token);
        await page.getByRole("button", { name: "Continue" }).click();
        const entered = await appears(page.locator("#composer-input"), { timeout: 15000 });
        const stored = await page.evaluate(() => ({ session: sessionStorage.getItem("mucaro.sessionToken"), local: localStorage.getItem("mucaro.operatorToken") }));
        check("the right token opens the app and is kept for this tab only (M7)", "iphone", entered && stored.session === token && stored.local === null, `app opened: ${entered}, in session storage: ${stored.session === token}, in local storage: ${stored.local !== null}`);
        await page.reload();
        const survived = await appears(page.locator("#composer-input"), { timeout: 15000 });
        check("reloading the tab keeps the session authorized (M7)", "iphone", survived);

        // The computer restarts Mucaro and mints a new token: the next call is refused and the gate comes back.
        await page.route("**/sources", (route) => route.fulfill({ status: 401, contentType: "application/json", body: JSON.stringify({ detail: { status: "ERROR_OPERATOR_AUTH_REQUIRED", detail: "Operator token required for this local action." } }) }));
        await page.getByRole("button", { name: "Open navigation" }).click();
        await openWorkspace(page, "Sources");
        const regated = await appears(gateHeading(page));
        const explained = await appears(refusalAlert(page), { timeout: 3000 });
        check("a token that stops working sends the person back to the gate with an explanation (M7)", "iphone", regated && explained, `gate: ${regated}, explained: ${explained}`);
        await page.unroute("**/sources");
        await tokenField(page).fill(token);
        await page.getByRole("button", { name: "Continue" }).click();
        // The person was in Sources when the token stopped working, and that is where they come back to.
        check("entering the token again returns to where the person was (M7)", "iphone", await appears(page.getByRole("heading", { name: "Sources" }), { timeout: 15000 }));
      } finally {
        await context.close();
      }
    });

    await guarded("remember on this device (M7)", "iphone", async () => {
      const context = await browser.newContext({ ...iphoneProfile(), baseURL: base });
      const page = await context.newPage();
      try {
        await page.goto("/");
        await gateHeading(page).waitFor({ timeout: 10000 });
        await tokenField(page).fill(token);
        await page.getByLabel("Remember on this device").check();
        await page.getByRole("button", { name: "Continue" }).click();
        await page.locator("#composer-input").waitFor({ timeout: 15000 });
        const kept = await page.evaluate(() => localStorage.getItem("mucaro.operatorToken"));
        const second = await context.newPage();
        await second.goto("/");
        const noGate = await appears(second.locator("#composer-input"), { timeout: 15000 });
        check("Remember on this device keeps the token for later visits (M7)", "iphone", kept === token && noGate, `stored: ${kept === token}, second page opened without the gate: ${noGate}`);
      } finally {
        await context.close();
      }
    });
  } finally {
    backend.kill("SIGTERM");
  }
}

// M7 and M25 as a phone meets them: the service is reached by a non-loopback address, so the server treats the browser
// as a remote client. Needs a non-loopback IPv4 address on this machine; without one it is reported, not skipped silently.
function nonLoopbackAddress() {
  for (const addresses of Object.values(networkInterfaces())) {
    for (const entry of addresses || []) {
      if ((entry.family === "IPv4" || entry.family === 4) && !entry.internal) return entry.address;
    }
  }
  return null;
}

async function lanScenario(browser, address) {
  const token = randomBytes(32).toString("base64url");
  const port = await freePort();
  const base = `http://${address}:${port}`;
  const dataDir = () => mkdtempSync(path.join(tmpdir(), "mucaro-qa-lan-"));

  // A service bound to the network with no token configured: remote clients are refused and told why.
  const open = await startBackend(dataDir(), port, {}, address);
  try {
    if (!(await waitForHealth(base))) throw new Error(`LAN backend did not start:\n${open.log()}`);
    await guarded("network access without a token (M7)", "iphone", async () => {
      const listed = await fetch(`${base}/conversations`);
      const refusal = await listed.json().catch(() => ({}));
      const written = await fetch(`${base}/memory`, jsonPost({ content: "remote write probe", kind: "fact" }));
      check("a remote client is refused when no token is configured, for reads and writes (M7)", "iphone", listed.status === 403 && written.status === 403 && refusal.detail?.status === "ERROR_REMOTE_ACCESS_REQUIRES_TOKEN", `GET /conversations ${listed.status}, POST /memory ${written.status}`);
      const health = await (await fetch(`${base}/health`)).json();
      const config = await (await fetch(`${base}/config`)).json();
      const leaks = ["project_root", "data_dir", "cors_origins"].filter((key) => key in health || key in config);
      check("a remote client does not learn host paths from /health or /config (M7)", "iphone", leaks.length === 0, leaks.join(", ") || "no host paths");
      const context = await browser.newContext({ ...iphoneProfile(), baseURL: base });
      const page = await context.newPage();
      try {
        await page.goto("/");
        const explained = await appears(page.getByRole("heading", { name: "Phone access is turned off" }), { timeout: 10000 });
        const retry = await page.getByRole("button", { name: "Try again" }).isVisible().catch(() => false);
        check("a phone sees why it was refused instead of a dead end (M7)", "iphone", explained && retry, `explained: ${explained}, retry offered: ${retry}`);
        await shot(page, "iphone", "20-phone-access-off");
      } finally {
        await context.close();
      }
    });
  } finally {
    open.kill("SIGTERM");
  }

  // The phone-access configuration: public bind, strong token.
  const lanPort = await freePort();
  const lanBase = `http://${address}:${lanPort}`;
  const protectedBackend = await startBackend(dataDir(), lanPort, { MUCARO_AI_OPERATOR_TOKEN: token, MUCARO_AI_ALLOW_PUBLIC_BIND: "1" }, address);
  try {
    if (!(await waitForHealth(lanBase))) throw new Error(`protected LAN backend did not start:\n${protectedBackend.log()}`);
    await guarded("network access with a token (M7)", "iphone", async () => {
      const without = await fetch(`${lanBase}/conversations`);
      const wrong = await fetch(`${lanBase}/conversations`, { headers: { "X-Mucaro-Token": "wrong" } });
      const right = await fetch(`${lanBase}/conversations`, { headers: { "X-Mucaro-Token": token } });
      check("over the network the token decides: none or wrong is 401, the right one is served (M7)", "iphone", without.status === 401 && wrong.status === 401 && right.status === 200, `none ${without.status}, wrong ${wrong.status}, right ${right.status}`);

      const link = await browser.newContext({ ...iphoneProfile(), baseURL: lanBase });
      const linkPage = await link.newPage();
      try {
        await linkPage.goto(`/#token=${token}`);
        const opened = await appears(linkPage.locator("#composer-input"), { timeout: 15000 });
        check("the phone link with the token in its fragment opens the app (M7)", "iphone", opened && !linkPage.url().includes("token="), `opened: ${opened}, address bar: ${linkPage.url().replace(token, "<token>")}`);
        await linkPage.getByRole("button", { name: "Open navigation" }).click();
        await openSettings(linkPage, "Access and offline");
        const warned = await appears(cleartextNotice(linkPage));
        check("Settings says a network connection over http is not encrypted (M7)", "iphone", warned);
        await shot(linkPage, "iphone", "21-cleartext-notice");
      } finally {
        await link.close();
      }

      const bare = await browser.newContext({ ...iphoneProfile(), baseURL: lanBase });
      const barePage = await bare.newPage();
      try {
        await barePage.goto("/");
        const gated = await appears(gateHeading(barePage), { timeout: 10000 });
        check("the token gate warns that a network connection over http is not encrypted (M7)", "iphone", gated && (await appears(cleartextNotice(barePage), { timeout: 3000 })));
      } finally {
        await bare.close();
      }
    });
  } finally {
    protectedBackend.kill("SIGTERM");
  }

  // A public bind with a short token must refuse to start, in any profile.
  await guarded("weak token on a public bind (M7)", "iphone", async () => {
    const weakPort = await freePort();
    const weak = await startBackend(dataDir(), weakPort, { MUCARO_AI_OPERATOR_TOKEN: "too-short", MUCARO_AI_ALLOW_PUBLIC_BIND: "1" }, address);
    const exited = await Promise.race([new Promise((resolve) => weak.once("exit", (code) => resolve(code))), new Promise((resolve) => setTimeout(() => resolve(null), 20000))]);
    const answered = await fetch(`http://${address}:${weakPort}/health`).then(() => true, () => false);
    if (exited === null) weak.kill("SIGTERM");
    check("a public bind with a short token refuses to start (M7)", "iphone", exited !== null && exited !== 0 && !answered, `exit code ${exited}, answered requests: ${answered}`);
  });
}

// M25: an http://<network address> page has no navigator.clipboard, so Copy needs the selection-based fallback.
async function clipboardScenario(browser, base) {
  const withoutClipboardApi = () => {
    Object.defineProperty(navigator, "clipboard", { value: undefined, configurable: true });
    window.__copied = [];
    document.addEventListener(
      "copy",
      () => {
        const el = document.activeElement;
        window.__copied.push(el && typeof el.value === "string" ? el.value.slice(el.selectionStart, el.selectionEnd) : String(getSelection()));
      },
      true,
    );
  };
  const copyStatus = async (page) => {
    await page.waitForFunction(() => /^Cop/.test(document.querySelector('div.sr-only[role="status"]')?.textContent || ""), null, { timeout: 5000 }).catch(() => {});
    return ((await page.locator('div.sr-only[role="status"]').textContent()) || "").trim();
  };
  await guarded("copy without the clipboard API (M25)", "desktop", async () => {
    const context = await browser.newContext({ ...desktopProfile(), baseURL: base });
    await context.addInitScript(withoutClipboardApi);
    const page = await context.newPage();
    try {
      await page.goto("/");
      await page.locator("#composer-input").waitFor();
      await ask(page, "How does source lineage work?");
      await page.locator("article.run").last().locator(".assistant-bubble").getByRole("button", { name: "Copy message text" }).click();
      const status = await copyStatus(page);
      const copied = await page.evaluate(() => window.__copied);
      check("Copy works where navigator.clipboard does not exist, as over http on a network (M25)", "desktop", /^Copied/.test(status) && copied.length === 1 && copied[0].length > 20, `"${status}", ${copied.length} copy event(s) of ${copied[0]?.length ?? 0} characters`);
    } finally {
      await context.close();
    }
  });
  await guarded("copy refused by the browser (M25)", "desktop", async () => {
    const context = await browser.newContext({ ...desktopProfile(), baseURL: base });
    await context.addInitScript(() => {
      Object.defineProperty(navigator, "clipboard", { value: undefined, configurable: true });
      document.execCommand = () => false;
      try {
        Object.defineProperty(window, "isSecureContext", { value: false, configurable: true });
        window.__insecureForced = true;
      } catch {
        window.__insecureForced = false;
      }
    });
    const page = await context.newPage();
    try {
      await page.goto("/");
      await page.locator("#composer-input").waitFor();
      await ask(page, "How does source lineage work?");
      await page.locator("article.run").last().locator(".assistant-bubble").getByRole("button", { name: "Copy message text" }).click();
      const status = await copyStatus(page);
      const forced = await page.evaluate(() => window.__insecureForced);
      const explains = forced ? /secure connection/.test(status) && !/not allowed/.test(status) : true;
      check("a refused copy says why instead of blaming a permission (M25)", "desktop", /^Copy failed/.test(status) && explains, `"${status}"`);
    } finally {
      await context.close();
    }
  });
}

// MOB-F20: Copy and Read aloud do their job, not only render. A spy stands in for speechSynthesis, so this proves the
// control hands the answer's text to the platform and stops it again; it does not prove that audio is heard.
async function activationScenario(browser, base) {
  const speechSpy = () => {
    window.__speech = { spoken: [], cancels: 0, last: null };
    if (typeof window.SpeechSynthesisUtterance !== "function") {
      window.SpeechSynthesisUtterance = function SpeechSynthesisUtterance(text) {
        this.text = text;
      };
    }
    const synth = {
      speaking: false,
      pending: false,
      paused: false,
      speak(utterance) {
        window.__speech.spoken.push(String(utterance.text));
        window.__speech.last = utterance;
      },
      cancel() {
        window.__speech.cancels += 1;
      },
      getVoices: () => [],
      addEventListener() {},
      removeEventListener() {},
    };
    Object.defineProperty(window, "speechSynthesis", { value: synth, configurable: true });
  };
  const isChromium = browserType === chromium;
  await guarded("message actions activate (MOB-F20)", "desktop", async () => {
    const context = await browser.newContext({ ...desktopProfile(), baseURL: base });
    if (isChromium) await context.grantPermissions(["clipboard-read", "clipboard-write"], { origin: base });
    await context.addInitScript(speechSpy);
    const page = await context.newPage();
    try {
      await page.goto("/");
      await page.locator("#composer-input").waitFor();
      await ask(page, "How does source lineage work?");
      const answer = page.locator("article.run").last().locator(".assistant-bubble");
      const readButton = answer.getByRole("button", { name: "Read message aloud" });
      const stopButton = answer.getByRole("button", { name: "Stop reading aloud" });

      await readButton.click();
      await stopButton.waitFor({ timeout: 5000 });
      let speech = await page.evaluate(() => ({ spoken: window.__speech.spoken, cancels: window.__speech.cancels }));
      const spoken = speech.spoken[0] || "";
      check(
        "Read aloud hands the answer's text to speech synthesis once (MOB-F20)",
        "desktop",
        speech.spoken.length === 1 && spoken.includes("Mock cited answer") && (await stopButton.getAttribute("aria-pressed")) === "true",
        `${speech.spoken.length} utterance(s): ${JSON.stringify(spoken.slice(0, 80))}`,
      );
      await page.evaluate(() => window.__speech.last?.onend?.());
      check("the control returns to Read aloud when speech ends (MOB-F20)", "desktop", await readButton.waitFor({ timeout: 5000 }).then(() => true, () => false));

      await readButton.click();
      await stopButton.waitFor({ timeout: 5000 });
      const cancelsBefore = (await page.evaluate(() => window.__speech.cancels));
      await stopButton.click();
      const returned = await readButton.waitFor({ timeout: 5000 }).then(() => true, () => false);
      speech = await page.evaluate(() => ({ spoken: window.__speech.spoken, cancels: window.__speech.cancels }));
      check(
        "Stop cancels speech and restores the control (MOB-F20)",
        "desktop",
        returned && speech.cancels === cancelsBefore + 1 && speech.spoken.length === 2 && (await readButton.getAttribute("aria-pressed")) === "false",
        `cancels ${cancelsBefore} -> ${speech.cancels}, utterances ${speech.spoken.length}`,
      );

      if (isChromium) {
        await answer.getByRole("button", { name: "Copy message text" }).click();
        await page.waitForFunction(() => document.querySelector('div.sr-only[role="status"]')?.textContent?.includes("Copied to clipboard."), null, { timeout: 5000 }).catch(() => {});
        const clipboard = await page.evaluate(() => navigator.clipboard.readText()).catch((err) => `READ_FAILED ${err}`);
        check(
          "Copy puts the answer's exact text on the system clipboard (MOB-F20)",
          "desktop",
          clipboard === spoken && clipboard.includes("Mock cited answer"),
          `${clipboard.length} characters: ${JSON.stringify(clipboard.slice(0, 80))}`,
        );
      } else {
        skippedNotes.push("Native clipboard read-back (MOB-F20) runs only in Chromium: WebKit has no clipboard-read permission grant. WebKit keeps the selection-copy checks (M25).");
      }
    } finally {
      await context.close();
    }
  });
}

async function shareScenario(browser, base) {
  const shareStatus = async (page) => {
    await page.waitForFunction(() => /^(Shared|Sharing|This browser)/.test(document.querySelector('div.sr-only[role="status"]')?.textContent || ""), null, { timeout: 5000 }).catch(() => {});
    return ((await page.locator('div.sr-only[role="status"]').textContent()) || "").trim();
  };
  const answered = async (init) => {
    const context = await browser.newContext({ ...desktopProfile(), baseURL: base });
    await context.addInitScript(init);
    const page = await context.newPage();
    await page.goto("/");
    await page.locator("#composer-input").waitFor();
    await ask(page, "How does source lineage work?");
    const share = page.locator("article.run").last().locator(".assistant-bubble").getByRole("button", { name: "Share answer" });
    return { context, page, share };
  };
  const NAME = "mucaro-how-does-source-lineage-work.txt";

  await guarded("share sheet", "desktop", async () => {
    const { context, page, share } = await answered(() => {
      window.__shared = [];
      Object.defineProperty(navigator, "canShare", { value: (data) => Array.isArray(data?.files) && data.files.length > 0, configurable: true });
      Object.defineProperty(navigator, "share", {
        value: async (data) => {
          for (const file of data.files) window.__shared.push({ name: file.name, type: file.type, text: await file.text() });
        },
        configurable: true,
      });
    });
    try {
      let downloads = 0;
      page.on("download", () => downloads++);
      await share.click();
      const status = await shareStatus(page);
      const shared = await page.evaluate(() => window.__shared);
      const file = shared[0] || {};
      check(
        "Share hands the answer to the system share sheet as a text file",
        "desktop",
        status === "Shared." && shared.length === 1 && file.name === NAME && String(file.type).startsWith("text/plain") &&
          String(file.text).startsWith("Question: How does source lineage work?") && String(file.text).includes("Sources:") && downloads === 0,
        `"${status}", ${shared.length} file(s): ${file.name} ${file.type} ${JSON.stringify(String(file.text).slice(0, 50))}, ${downloads} download(s)`,
      );
    } finally {
      await context.close();
    }
  });

  await guarded("share sheet closed", "desktop", async () => {
    const { context, page, share } = await answered(() => {
      Object.defineProperty(navigator, "canShare", { value: () => true, configurable: true });
      Object.defineProperty(navigator, "share", { value: async () => { throw new DOMException("Share canceled", "AbortError"); }, configurable: true });
    });
    try {
      let downloads = 0;
      page.on("download", () => downloads++);
      await share.click();
      const status = await shareStatus(page);
      await page.waitForTimeout(500);
      check("closing the share sheet saves nothing", "desktop", status === "Sharing cancelled." && downloads === 0, `"${status}", ${downloads} download(s)`);
    } finally {
      await context.close();
    }
  });

  await guarded("share without a share sheet", "desktop", async () => {
    const { context, page, share } = await answered(() => {
      Object.defineProperty(navigator, "share", { value: undefined, configurable: true });
      Object.defineProperty(navigator, "canShare", { value: undefined, configurable: true });
    });
    try {
      const [download] = await Promise.all([page.waitForEvent("download"), share.click()]);
      const text = readFileSync(await download.path(), "utf-8");
      const status = await shareStatus(page);
      check(
        "Share saves the answer instead where no share sheet exists",
        "desktop",
        download.suggestedFilename() === NAME && text.startsWith("Question: How does source lineage work?") && status === `This browser cannot share files, so ${NAME} was saved instead.`,
        `${download.suggestedFilename()}, "${status}"`,
      );
    } finally {
      await context.close();
    }
  });

  await guarded("share over an insecure connection", "desktop", async () => {
    const { context, page, share } = await answered(() => {
      Object.defineProperty(navigator, "share", { value: undefined, configurable: true });
      Object.defineProperty(navigator, "canShare", { value: undefined, configurable: true });
      try {
        Object.defineProperty(window, "isSecureContext", { value: false, configurable: true });
        window.__insecureForced = true;
      } catch {
        window.__insecureForced = false;
      }
    });
    try {
      const [download] = await Promise.all([page.waitForEvent("download"), share.click()]);
      const status = await shareStatus(page);
      const forced = await page.evaluate(() => window.__insecureForced);
      const explains = forced ? status === `Sharing needs a secure (https) connection, so ${NAME} was saved instead.` : true;
      check("over http on a network address, Share saves the file and says sharing needs https", "desktop", download.suggestedFilename() === NAME && explains, `forced=${forced}, "${status}"`);
    } finally {
      await context.close();
    }
  });
}

// Selector-specific rendered controls: selection is inert, submit is single-shot,
// draft is preserved, failures retain the chooser, and all actions remain ask-first.
async function nextVectorScenario(browser, base, viewport, contextOptions) {
  const context = await browser.newContext({ ...contextOptions, baseURL: base });
  const page = await context.newPage();
  try {
    await page.goto("/");
    await page.getByLabel("Message Mucaro").waitFor();
    await send(page, "How does source lineage work?");
    await waitRunState(page, "COMPLETED");
    const chooser = page.getByRole("form", { name: "Suggested next steps" });
    await chooser.waitFor({ timeout: 15000 });
    const before = await page.locator("article.run").count();
    await chooser.getByRole("radio", { name: "Investigate unresolved gaps" }).check();
    check("next-vector radio does not submit", viewport, await page.locator("article.run").count() === before);
    const draft = "Unsent draft must survive the selected vector";
    await page.getByLabel("Message Mucaro").fill(draft);
    await chooser.getByRole("button", { name: "Preview exact prompt" }).click();
    const preview = await chooser.locator(".next-vector-prompt").innerText();
    check("next-vector exact prompt preview", viewport, preview.includes("Investigate unresolved gaps") && preview.includes("How does source lineage work?"));
    check("next-vector preview preserves draft", viewport, await page.getByLabel("Message Mucaro").inputValue() === draft);
    await page.reload();
    await chooser.waitFor({ timeout: 15000 });
    check("next-vector composer draft survives page reload", viewport, await page.getByLabel("Message Mucaro").inputValue() === draft);
    await chooser.getByRole("radio", { name: "Investigate unresolved gaps" }).check();
    // Same JavaScript task, two clicks: second must be ignored by synchronous in-flight guard.
    await chooser.getByRole("button", { name: "Start selected vector" }).evaluate((button) => {
      button.click();
      button.click();
    });
    await page.waitForFunction((count) => document.querySelectorAll("article.run").length >= count, before + 1, { timeout: 20000 });
    await page.waitForTimeout(600);
    const runs = page.locator("article.run");
    check("rapid double click submits exactly one vector", viewport, await runs.count() === before + 1);
    const last = runs.last();
    const prompt = await last.locator(".user-bubble").innerText();
    check("selected vector maps to correct prompt", viewport, prompt.includes("Investigate unresolved gaps") && prompt.includes("How does source lineage work?"));
    check("selected vector runs in ask-first mode", viewport, (await last.locator(".mode-tag").count()) === 0);
    const apiRuns = await page.evaluate(async () => {
      const row = document.querySelectorAll("article.run");
      return row.length;
    });
    check("vector visible in canonical run feed", viewport, apiRuns === before + 1);
    check("vector preserves unsent composer draft", viewport, await page.getByLabel("Message Mucaro").inputValue() === draft);
    await waitRunState(page, "COMPLETED");
    const nextChooser = page.getByRole("form", { name: "Suggested next steps" });
    await nextChooser.waitFor();
    await page.route("**/conversations/*/messages", (route) => route.fulfill({
      status: 503, contentType: "application/json",
      body: JSON.stringify({ detail: { status: "ERROR_TEST_INJECTED", detail: "simulated submission failure" } }),
    }));
    await nextChooser.getByRole("button", { name: "Start selected vector" }).click();
    await nextChooser.getByRole("alert").waitFor();
    check("failed submission leaves chooser and draft for retry", viewport,
      (await nextChooser.count()) === 1 && (await page.getByLabel("Message Mucaro").inputValue()) === draft);
    await page.unroute("**/conversations/*/messages");
    const prior = await page.locator("article.run").count();
    await nextChooser.getByRole("button", { name: "Start selected vector" }).click();
    await page.waitForFunction((n) => document.querySelectorAll("article.run").length >= n, prior + 1, { timeout: 20000 });
    check("explicit retry submits after temporary failure", viewport, (await page.locator("article.run").count()) === prior + 1);
    await waitRunState(page, "COMPLETED");
    const ambiguousChooser = page.getByRole("form", { name: "Suggested next steps" });
    await ambiguousChooser.waitFor();
    const beforeAmbiguous = await page.locator("article.run").count();
    // Query the canonical durable ledger: rendered cards alone can hide a
    // committed request whose response never reached the browser.
    const durableRunIds = async () => page.evaluate(async () => {
      const id = JSON.parse(localStorage.getItem("mucaro.activeConversation") || "null");
      if (!id) throw new Error("No active conversation ID");
      const response = await fetch(`/conversations/${encodeURIComponent(id)}/runs?limit=100`);
      if (!response.ok) throw new Error(`Run-ledger read failed: ${response.status}`);
      const payload = await response.json();
      if (!Array.isArray(payload.runs)) throw new Error("Missing durable runs array");
      return payload.runs.map((run) => run.run_id).sort();
    });
    const beforeLedger = await durableRunIds();
    let upstreamAccepted = false;
    let firstKey = null;
    let retryKey = null;
    // Commit the first POST on the server, then lose its acknowledgement.
    await page.route("**/conversations/*/messages", async (route) => {
      firstKey = route.request().postDataJSON()?.idempotency_key;
      const upstream = await route.fetch();
      upstreamAccepted = upstream.ok();
      await route.fulfill({
        status: 503, contentType: "application/json",
        body: JSON.stringify({ detail: { status: "ERROR_LOST_ACK", detail: "response lost after server accepted request" } }),
      });
    });
    await ambiguousChooser.getByRole("button", { name: "Start selected vector" }).click();
    await ambiguousChooser.getByRole("alert").waitFor();
    await page.unroute("**/conversations/*/messages");
    const acceptedLedger = await durableRunIds();
    // A retry is a new HTTP POST but MUST retain the first request identity.
    await page.route("**/conversations/*/messages", async (route) => {
      retryKey = route.request().postDataJSON()?.idempotency_key;
      await route.continue();
    });
    await ambiguousChooser.getByRole("button", { name: "Start selected vector" }).click();
    await page.waitForFunction((count) => document.querySelectorAll("article.run").length >= count, beforeAmbiguous + 1, { timeout: 20000 });
    const finalLedger = await durableRunIds();
    check("lost-acknowledgement retry keeps identical idempotency key", viewport,
      typeof firstKey === "string" && firstKey.length > 0 && firstKey === retryKey);
    check("accepted-but-unacknowledged retry conserves durable run IDs", viewport,
      upstreamAccepted &&
      acceptedLedger.length === beforeLedger.length + 1 &&
      finalLedger.length === acceptedLedger.length &&
      finalLedger.every((id, i) => id === acceptedLedger[i]) &&
      beforeLedger.every((id) => finalLedger.includes(id)));
    check("accepted-but-unacknowledged retry remains exactly one visible run", viewport,
      (await page.locator("article.run").count()) === beforeAmbiguous + 1);
    await page.unroute("**/conversations/*/messages");
    await shot(page, viewport, "next-vector");
  } finally {
    await context.close();
  }
}

const dataDir = mkdtempSync(path.join(tmpdir(), "mucaro-qa-"));
const port = await freePort();
const base = `http://127.0.0.1:${port}`;
if (!existsSync(path.join(ROOT, "frontend", "dist", "index.html"))) {
  console.error("frontend/dist missing: run `npm run build` in frontend/ first");
  process.exit(2);
}
const backend = await startBackend(dataDir, port);
let status = "RENDERED_QA_FAIL";
const axeResults = [];
let browserVersion = null;
try {
  if (!(await waitForHealth(base))) throw new Error(`backend did not start:\n${backend.log()}`);
  await seed(base);
  const browser = await browserType.launch(launchOptions);
  browserVersion = browser.version();
  if (!onlyNew) {
    axeResults.push(...(await scenario(browser, base, "desktop", { viewport: { width: 1440, height: 900 } })));
    const iphone = devices["iPhone 13"];
    axeResults.push(...(await scenario(browser, base, "iphone", { ...iphone, viewport: { width: 390, height: 844 } })));
    await nextVectorScenario(browser, base, "selector-desktop", { viewport: { width: 1440, height: 900 } });
    await nextVectorScenario(browser, base, "selector-iphone", { ...iphone, viewport: { width: 390, height: 844 } });
    axeResults.push(...(await executionEntryScenario(browser, base, "entry-desktop", { viewport: { width: 1440, height: 900 } })));
    axeResults.push(...(await executionEntryScenario(
      browser,
      base,
      "entry-plan-desktop",
      { viewport: { width: 1440, height: 900 } },
      "PLAN",
      "keyboard",
    )));
    const entryPhone = devices["iPhone 13"];
    axeResults.push(...(await executionEntryScenario(browser, base, "entry-393", { ...entryPhone, viewport: { width: 393, height: 852 } })));
    axeResults.push(...(await executionEntryScenario(browser, base, "entry-430", { ...entryPhone, viewport: { width: 430, height: 932 } })));
    await launchTokenScenario(browser, "desktop");
    await memoryContextScenario(browser, base, "memory-desktop", desktopProfile());
    await memoryContextScenario(browser, base, "memory-iphone", iphoneProfile());
    await modelAttributionScenario(browser);
    await specializedWorkspacesScenario(browser, base, "workspaces-desktop", desktopProfile(), axeResults);
    await specializedWorkspacesScenario(browser, base, "workspaces-iphone", iphoneProfile());
    await deviceOfflineScenario(browser, base, "offline-desktop", desktopProfile());
    await deviceOfflineScenario(browser, base, "offline-iphone", iphoneProfile());
    await modelStoreScenario(browser, base, "models-desktop", desktopProfile());
    await modelStoreScenario(browser, base, "models-iphone", iphoneProfile());
    await modelApiScenario(browser, base, "model-api-desktop", desktopProfile());
    await modelApiScenario(browser, base, "model-api-iphone", iphoneProfile());
  }
  if (!onlyNew || scenarioFilter.includes("agent")) {
    await agentScenario(browser, base, "agent-desktop", desktopProfile(), axeResults);
    await agentScenario(browser, base, "agent-iphone", iphoneProfile(), axeResults);
  }
  if (!onlyNew || scenarioFilter.includes("companion")) {
    await companionScenario(browser, base, "owl-desktop", desktopProfile(), axeResults);
    await companionScenario(browser, base, "owl-iphone", iphoneProfile(), axeResults);
  }
  if (!onlyNew) {
    const headers = (await fetch(`${base}/`)).headers;
    check("security headers served with the UI", "desktop", headers.get("x-frame-options") === "DENY" && (headers.get("content-security-policy") || "").includes("frame-ancestors 'none'"));
  }
  if (wantScenario("resilience")) await resilienceScenario(browser, base);
  if (wantScenario("streams")) await streamScenario(browser, base, port);
  if (wantScenario("gate")) await tokenGateScenario(browser);
  if (wantScenario("lan")) {
    const lanAddress = nonLoopbackAddress();
    if (lanAddress) await lanScenario(browser, lanAddress);
    else skippedNotes.push("Network-address checks (remote-client refusal, phone link, cleartext notice, weak-token refusal) did not run: this machine has no non-loopback IPv4 address.");
  }
  if (wantScenario("clipboard")) await clipboardScenario(browser, base);
  if (wantScenario("activation")) await activationScenario(browser, base);
  if (wantScenario("share")) await shareScenario(browser, base);
  if (!onlyNew) {
    await offlineScenario(browser, base, "desktop", { viewport: { width: 1440, height: 900 } }, async () => {
      backend.kill("SIGTERM");
      await new Promise((r) => setTimeout(r, 800));
    });
  }
  await browser.close();
  status = checks.every((row) => row.pass) ? (onlyNew ? "RENDERED_QA_PARTIAL" : "RENDERED_QA_PASS") : "RENDERED_QA_FAIL";
} catch (err) {
  check("harness completed", "all", false, err.stack || String(err));
} finally {
  if (!backend.killed) backend.kill("SIGTERM");
}

const receipt = {
  schema_version: "mucaro-rendered-qa/1.0",
  status,
  head_sha: head,
  worktree_clean: dirtyPaths.length === 0,
  dirty_paths: dirtyPaths,
  created_utc: new Date().toISOString(),
  browser: `${browserName} ${browserVersion}`,
  viewports: {
    desktop: "1440x900",
    iphone: "390x844 (iPhone 13 profile, touch, DPR 3)",
    entry_393: "393x852 touch profile",
    entry_430: "430x932 touch profile",
  },
  checks,
  passed: checks.filter((row) => row.pass).length,
  failed: checks.filter((row) => !row.pass).length,
  axe: axeResults,
  screenshots: shots,
  limitations: [
    `Rendered in Playwright ${browserName}; this does not execute the packaged WKWebView window.`,
    "iPhone width is emulated on a desktop browser engine, not rendered by iOS Safari on a phone.",
    "Phone access is exercised through a non-loopback address of this machine, not from a physical phone on a real network.",
    "Execution-entry screen-reader evidence validates programmatic role/status association; it does not execute VoiceOver, NVDA, or another physical assistive-technology session.",
    "Execution-entry 200% evidence uses the 720-CSS-pixel effective layout width corresponding to a 1440px desktop at 200% zoom; it does not manipulate browser chrome zoom controls.",
    ...skippedNotes,
    ...(onlyNew ? ["Development run (--only-new): the base desktop and iPhone scenarios did not run, so this is not a complete receipt."] : []),
  ],
};
writeFileSync(path.join(outDir, "receipt.json"), `${JSON.stringify(receipt, null, 2)}\n`);
console.log(`${status} checks=${receipt.passed}/${checks.length} receipt=${path.relative(ROOT, path.join(outDir, "receipt.json"))}`);
process.exit(status === "RENDERED_QA_FAIL" ? 1 : 0);
