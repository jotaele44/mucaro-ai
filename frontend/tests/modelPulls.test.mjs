import { test } from "node:test";
import assert from "node:assert/strict";
import { applyPullEvent, formatBytes, isFinished, originText, pullErrorText, pullPercent, pullStateText } from "../src/modelPulls.js";

const job = (extra = {}) => ({ id: "pull-1", state: "RESOLVING", total_bytes: null, received_bytes: 0, resumed_bytes: 0, error: null, ref: null, ...extra });
const ev = (seq, type, data = {}) => ({ seq, type, at: "2026-01-01T00:00:00Z", data });

test("sizes are written in binary units", () => {
  assert.equal(formatBytes(0), "0 bytes");
  assert.equal(formatBytes(1), "1 byte");
  assert.equal(formatBytes(1536), "1.5 KB");
  assert.equal(formatBytes(1185376), "1.1 MB");
  assert.equal(formatBytes(4.2 * 1024 ** 3), "4.2 GB");
  assert.equal(formatBytes(150 * 1024 ** 2), "150 MB");
  assert.equal(formatBytes(-1), "unknown size");
  assert.equal(formatBytes("x"), "unknown size");
});

test("a download is followed from resolving to done", () => {
  let pull = job();
  assert.equal(pullPercent(pull), null);
  pull = applyPullEvent(pull, ev(1, "resolved", { repo: "o/r", revision: "abc", filename: "m.gguf", ref: "m:latest", size: 1000 }));
  assert.equal(pull.state, "DOWNLOADING");
  assert.equal(pull.total_bytes, 1000);
  pull = applyPullEvent(pull, ev(2, "progress", { received_bytes: 250, total_bytes: 1000 }));
  assert.equal(pullPercent(pull), 25);
  assert.match(pullStateText(pull), /^Downloading\. 250 bytes of 1000 bytes$/);
  pull = applyPullEvent(pull, ev(3, "verifying", { received_bytes: 1000, total_bytes: 1000 }));
  assert.equal(pull.state, "VERIFYING");
  pull = applyPullEvent(pull, ev(4, "completed", { ref: "m:latest", digest: "sha256:0", blob_reused: false }));
  assert.equal(pull.state, "COMPLETED");
  assert.ok(isFinished(pull));
  assert.equal(pullPercent(pull), 100);
  assert.match(pullStateText(pull), /“m:latest” is in the model store/);
});

test("events replayed after a reconnect change nothing", () => {
  let pull = applyPullEvent(job({ total_bytes: 1000 }), ev(5, "progress", { received_bytes: 600, total_bytes: 1000 }));
  const again = applyPullEvent(pull, ev(4, "progress", { received_bytes: 400, total_bytes: 1000 }));
  assert.equal(again, pull);
  assert.equal(applyPullEvent(pull, ev(5, "progress", { received_bytes: 600, total_bytes: 1000 })), pull);
  assert.equal(applyPullEvent(pull, null), pull);
  assert.equal(applyPullEvent(null, ev(1, "progress")), null);
});

test("resume, retry and restart are shown as they happen", () => {
  let pull = applyPullEvent(job({ total_bytes: 1000 }), ev(1, "resumed", { received_bytes: 300, total_bytes: 1000 }));
  assert.equal(pull.resumed_bytes, 300);
  assert.equal(pullPercent(pull), 30);
  pull = applyPullEvent(pull, ev(2, "retrying", { attempt: 2, reason: "ERROR_MODEL_PULL_NETWORK", received_bytes: 450 }));
  assert.match(pullStateText(pull), /trying again \(attempt 2\)/);
  pull = applyPullEvent(pull, ev(3, "progress", { received_bytes: 500, total_bytes: 1000 }));
  assert.equal(pull.retry, null);
  pull = applyPullEvent(pull, ev(4, "restarted", { discarded_bytes: 500 }));
  assert.equal(pull.received_bytes, 0);
  assert.equal(pullPercent(pull), 0);
});

test("a cancelled download says the partial file is kept", () => {
  const pull = applyPullEvent(job({ state: "DOWNLOADING", total_bytes: 2048, received_bytes: 1024 }), ev(9, "cancelled", { received_bytes: 1024, partial_kept: true }));
  assert.equal(pull.state, "CANCELLED");
  assert.match(pullStateText(pull), /What was downloaded is kept; start the same download again/);
});

test("a finished download is not reopened by a late event", () => {
  const done = job({ state: "FAILED", last_seq: 3, error: { status: "ERROR_MODEL_PULL_NETWORK", detail: "" } });
  assert.equal(applyPullEvent(done, ev(4, "progress", { received_bytes: 1, total_bytes: 2 })).state, "FAILED");
});

test("each refusal has a plain sentence, with the backend's detail when it adds something", () => {
  const failed = applyPullEvent(job(), ev(1, "failed", { status: "ERROR_MODEL_PULL_AMBIGUOUS", detail: "more than one file matches; name one after a colon. Matches: a-Q4_K_M.gguf, a-Q8_0.gguf" }));
  assert.equal(failed.state, "FAILED");
  assert.equal(pullStateText(failed), "More than one file matches. Add the file name or quantization after a colon. Matching files: a-Q4_K_M.gguf, a-Q8_0.gguf");
  assert.equal(pullErrorText({ status: "ERROR_MODEL_PULL_AMBIGUOUS", detail: "no list here" }), "More than one file matches. Add the file name or quantization after a colon.");
  assert.match(pullErrorText({ status: "ERROR_MODEL_PULL_AUTH_REQUIRED", detail: "meta-llama/Llama-2-7b" }), /needs a Hugging Face sign-in/);
  assert.match(pullErrorText({ status: "ERROR_MODEL_PULL_NETWORK", detail: "" }), /kept; start the same download again to continue\.$/);
  assert.doesNotMatch(pullErrorText({ status: "ERROR_MODEL_PULL_DIGEST_MISMATCH", detail: "" }), /kept/);
  // An ApiError carries `message` instead of `detail`.
  assert.match(pullErrorText({ status: "ERROR_MODEL_PULL_SOURCE_INVALID", message: "a pull source starts with hf.co/" }), /not a Hugging Face model address.*quantization\.$/);
  assert.match(pullErrorText({ status: "ERROR_MODEL_EXISTS", message: "library/m:latest" }), /already in the store.*\(library\/m:latest\)$/);
  assert.equal(pullErrorText({ status: "ERROR_SOMETHING_NEW", detail: "why" }), "ERROR_SOMETHING_NEW: why");
  assert.equal(pullErrorText({ status: "ERROR_SOMETHING_NEW" }), "ERROR_SOMETHING_NEW");
  assert.equal(pullErrorText(null), "The download failed.");
});

test("where a model came from is put in words", () => {
  assert.equal(originText("huggingface"), "downloaded from Hugging Face");
  assert.equal(originText("local_import"), "added from a file on this computer");
  assert.equal(originText("derived"), "made from another model");
  assert.equal(originText("other"), "other");
  assert.equal(originText(null), "");
});
