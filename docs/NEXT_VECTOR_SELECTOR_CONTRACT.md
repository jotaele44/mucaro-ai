# Contextual Next-Vector Selector — candidate contract

Status: CANDIDATE / PROVISIONAL; not a new execution authority.
Source: `ChatView` passes the most recent completed run prompt, and that run's `next_vector` proposal if it has one, to `NextVectorPicker`.
Canonical submit: a proposed vector or alternative goes through `api.startNextVector` → `POST /conversations/{id}/next-vector` → `work_runs.start_next_vector`; a fixed choice goes through `ChatView.send(prompt, "ask")` → `api.sendMessage`. Both end in `work_runs.submit_message` in ask-first mode.

## Behavior
1. After a completed run, offer one main button and up to three one-tap choices beside it. The main button is **Run next vector** when the run has a valid proposal, otherwise **Continue**.
2. The choices beside it are the model's `ALTERNATIVES`. Without any, they are the fixed choices: gaps, independent verification, alternative approaches.
3. One tap sends that one step. Nothing is sent without a tap, and opening **More options** or an exact prompt sends nothing.
4. A flagged vector (review reasons below) is not sent by the first tap. That tap shows the reason and the exact prompt, and disables the main button; a separate **Run it anyway** sends it.
5. A synchronous in-flight guard ignores fast duplicate clicks. A retry of the same choice keeps its idempotency key, so a lost reply never starts a second run.
6. Do not render the choices while a run is active or a message is queued. A failed start keeps the choices and the composer draft.
7. A message sent by a tap shows as one line, **Next vector: label**, that opens to the exact text. Typed messages are unchanged.

## Reply format
- `RELAY_FORMAT_INSTRUCTION` in `backend/app/next_vector.py` asks for the line `PROCEED WITH NEXT VECTOR IN CHAT:` and one fenced block under it. `work_runs` adds it to the system prompt of every chat turn, with and without sources, and in the agent loop. Subagents, benchmarks and the CLI `ask` path do not get it.
- OpenAI-compatible servers get 600 more output tokens on those turns, so the block does not cut the answer short.
- The block is read as `KEY: VALUE` rows, `KEY:` sections and indented rows, not as YAML. The fence language does not matter. A fenced block without the heading directly above it is not a vector. The older `NEXT VECTOR:` form is still read.
- The label is `OBJECTIVE`, else `CHECKPOINT`, else the first `EXECUTE` step, else the first line. A `MODE:` row is text and grants nothing.

## Model-proposed vector (wired; `docs/VIDEO_VECTOR_RELAY_V1.md`)
- When a run's answer closes with a valid block, `work_runs` appends a `next_vector` event: a proposal record (`schemas/next_vector_proposal.schema.json`) with `authority: "NONE"`, the block text and its SHA-256, the model and run that wrote it, the gate rows as unverified claims, a `suggestion` and up to three `alternatives`, each `{id, label, prompt}`.
- `vectorChoices(request, proposal)` turns that record into the buttons.
- Review reasons are instruction-like text in the vector or in the run's sources, and a truncated answer. A block whose fence was never closed counts as truncated.
- **More options** says who wrote the vector, that it is a proposal, and shows claimed gates as not verified. **Copy vector** copies the bare block.
- The frontend checks the record again before offering it: `status` must be `PROPOSED`, `authority` must be `NONE`, each prompt must contain the block text, and no line of a prompt may start with `/`. Any failure falls back to the fixed choices.
- The service rejects a block that contains a line starting with `/`, control characters (including every character `str.splitlines()` breaks a line at), or anything past its bounds, and reports `WARN_NEXT_VECTOR_NOT_OFFERED` on the run instead of a proposal.
- A block that only repeats the vector its own prompt relayed is an echo and yields no proposal and no warning.

## Starting by reference
- The request names `run_id`, `vector_sha256`, `choice` and an idempotency key. It has no prompt field, and extra fields are refused.
- The service reads the prompt from the stored event and validates that record again. It refuses another chat's run, an unfinished run, a different hash, a choice the record does not have, a chat with an active or queued run, and a run that is no longer the newest in its chat (messages cancelled before they started do not count).
- The new run stores the full prompt and a `vector_ref`: source run, vector id, hash, label and choice. A retry keeps it; editing the queued message drops it.
- It approves nothing. Tool calls the run proposes still need their own approval (execution-entry case N14).

## Acceptance
- Run `npm run test:next-vectors`, full frontend build, current-head backend CI and rendered Chromium/WebKit QA.
- Run `node qa/rendered/relay_qa.mjs` for the model-proposed path (scripted answerer; desktop and iPhone width).
- Independently test keyboard use, exact prompts, submit-once, the review step, rapid double click, errors, composer-draft preservation and queue handling on desktop and phone.
- Capture exact-head and browser receipts. The existing general rendered QA PASS is not in itself proof these **new specific interactions** were exercised.
- The model-proposed path has not been run with a live model. Until it is, treat block adherence as unverified.
- Merge or production promotion only with independent review, exact-head green gates and explicit authorization.
