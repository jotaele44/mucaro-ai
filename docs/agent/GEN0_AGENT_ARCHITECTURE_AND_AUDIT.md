# Múcaro AI — GEN0 Agent Architecture and Capability Audit

**Program:** MUCARO_AI  
**Project:** ADVANCED_AGENT_ENGINEERING / MU_LLM_UPGRADE  
**Generation:** GEN0  
**State:** INITIAL ARCHITECTURE ESTABLISHED; CAPABILITY AUDIT IN PROGRESS  
**Autonomy:** CONTROLLED  
**Deployment:** HYBRID, LOCAL-FIRST  
**Branch:** `audit/mu-llm-agent-gen0-20261226`  
**Baseline commit:** `5dc1b06923521fa5047405ea2a8e1cce6f2e4ff3`  
**Production promotion:** PROHIBITED

## 1. Purpose and scope

Establish a measured, extensible agent architecture for Múcaro AI while preserving the existing application, model runtime, SQLite schema v5, and all prior receipts. GEN0 is an audit and architecture phase. It does not authorize replacement of the existing runtime, model downloads, schema migrations, dependency installation, production changes, or promotion.

The uploaded transcript is preserved as source evidence. Exact source SHA-256:

`ef8535ebd1da64ddaaac6bd4e1c8cea0e94460295b3b5a6a390a5929332a58a6`

Source: `Pasted text(20261226-201850).txt`  
Size: 138,459 bytes; 1,219 lines; 20,345 words.

The transcript is behavioral evidence, not automatically trusted training data. It must be curated, de-duplicated, privacy-screened, classified by failure domain, and converted into explicit expected outcomes before use in optimization or fine-tuning.

## 2. Governing design decisions

1. **Controlled autonomy.** The model may reason, plan, and propose. The application owns authorization and execution. Only explicitly permitted low-risk operations may run without per-action approval under the existing policy. Consequential, mutating, external, or otherwise non-preapproved actions remain approval-gated.
2. **Hybrid deployment, local-first.** Preserve the local built-in engine and local OpenAI-compatible providers. Remote OpenAI-compatible and Anthropic providers remain optional, explicitly configured, and gated per chat/request. A remote provider must never be selected implicitly or receive private content merely because it is available.
3. **Existing stack first.** Extend and qualify the established Python/FastAPI, SQLite, model-routing, retrieval, work-run, checkpoint, permission, and tool systems. Do not introduce a replacement agent framework before a capability-gap comparison proves that the current implementation cannot meet a requirement.
4. **Evidence before optimization.** Freeze a reproducible evaluation corpus and baseline before prompt optimization, model comparison, or fine-tuning.
5. **No implicit authority.** Model output, retrieved documents, connector responses, subagent output, and generated plans are untrusted data. None can grant permissions, change policy, or attest that an action occurred.

## 3. Baseline architecture observed at the pinned source commit

The following are source-level observations from commit `5dc1b06923521fa5047405ea2a8e1cce6f2e4ff3`. They are not claims of current native Intel-Mac runtime certification.

### 3.1 Request and context path

`User request → work-run state machine → context assembly → retrieval/memory selection → model routing → model response or tool proposal → governed tool runtime → result/context update → citation validation and response trace`

Relevant existing surfaces include:

- `backend/app/work_runs.py`: persisted conversational execution state machine, ordered run events, queueing, idempotency, interruption/recovery, approvals, stop behavior, and next-vector proposals.
- `backend/app/agent_loop.py`: model-facing tool catalogue and prompt/transcript shaping. The model proposes tool calls; this module does not approve or execute them.
- `backend/app/tools.py`, `permission_engine.py`, and related permission/lease modules: tool registry, request/approval/execution lifecycle, authorization, and audit.
- `backend/app/execution_router.py`: authorized IN_PROCESS, LOCAL_WORKER, and CONTAINER routes.
- `backend/app/agent_checkpoints.py` and `backend/app/agent_task_dag.py`: versioned checkpoints, constrained state transitions, task dependency DAG validation and progression.
- `backend/app/model_router.py` and `backend/app/model_routing_policy.py`: provider adapters, model readiness, capability constraints, locality, and explicit live-provider routing.
- `backend/app/services.py`, retrieval modules, and citation validators: retrieval-grounded answering, no-source handling, citation validation, and answer traces.
- `backend/app/memory_policy.py`: explicit, bounded, deduplicated and scope-filtered memory selection.

### 3.2 Persistence and contracts

- SQLite schema version is **5** at the pinned baseline.
- Existing tables include `conversations`, `agent_checkpoints`, `work_runs`, `run_events`, `agent_messages`, `agent_conversations`, and execution-artifact/decision tables, alongside source and run records.
- Checkpoint and task-DAG payloads use versioned contracts and validated transitions.
- Work-run events are ordered and append-oriented; run state and approvals are application-owned.
- Existing release architecture uses registered shared contracts for permission, execution, source, provenance, memory, model routing, artifacts, citations, and certification.

**Preservation rule:** do not alter schema v5, migrations, database contents, contract registries, or prior receipts in GEN0. Any future schema proposal must be a separately reviewed, backward-compatible design and is outside this audit's write scope.

### 3.3 Existing controlled-autonomy behavior

The source declares three run modes:

- `plan`: show a plan and proposed actions; execute nothing.
- `ask`: ask before every action.
- `auto`: pre-approve only local, non-mutating actions; network and state-changing actions still require approval.

The work-run state machine records queued, running, approval/input waits, completion, failure, cancellation, and interruption. A failed tool action is not implicitly retried. A next-vector block is recorded as a proposal; it is not submitted automatically. The agent loop has bounded step and subagent limits. The subagent tests verify that a subagent's proposed tool action still requires approval and that subagents do not inherit the parent conversation's history, memory, or sources.

These are important existing capabilities to preserve and test; GEN0 must not build a second parallel authorization or workflow system.

### 3.4 Hybrid model deployment

The source declares these provider families:

- deterministic mock provider (test/offline answerer, not a conversational foundation model);
- built-in local llama.cpp engine using Múcaro's model store;
- local OpenAI-compatible server (loopback);
- remote OpenAI-compatible server;
- Anthropic remote API.

The local model server is loopback-constrained. Remote providers require explicit configuration and per-request/per-chat live permission; remote content leaves the device. No silent remote fallback is permitted by this architecture.

The local AI declaration sets an Apple Silicon macOS 14+ hardware release baseline with 16 GB RAM and 10 GB free storage. The user's Intel Mac test environment is therefore a separate compatibility/engineering target and must not be conflated with the declared Apple Silicon release baseline.

## 4. Existing evaluation assets and what they prove

The pinned source already contains more evaluation infrastructure than the earlier high-level proposal assumed:

- retrieval fixture evaluation across lexical, TF-IDF, BM25, hybrid, persistent and semantic strategies, with recall, binding, precision, top-1 and no-context measures;
- answer-trace validation and citation-falsification tests;
- tool, permission, agent-loop, work-run, checkpoint, task-DAG, MCP, and subagent tests;
- release-scope and exact-head certification receipts;
- TGT-008 local live-model certification, TGT-009 remote-model evaluation, TGT-010 model routing, and MATRIX-012 model-routing benchmark references in the release architecture.

### TGT-008 limitation

The existing release ledger records a six-case live local-model certification using Qwen2.5-3B-Instruct GGUF Q4_K_M on a GitHub-hosted Apple M1 virtual runner with approximately 7.5 GB memory. It exercised the app's real local pipeline, citation behavior, streaming, no-source behavior, approval gating, and a loopback-only network guard. The recorded grounded answer took 7.8 seconds at 5.1 output tokens/second.

That receipt demonstrates an end-to-end local inference path under its declared conditions. It explicitly does **not** establish comparative answer quality across models, quality on the user's Intel Mac, or performance against the declared 16 GB hardware baseline. Preserve the receipt and its exact scope; do not overstate it.

### Transcript observations requiring controlled reproduction

The uploaded transcript reports:
- a small SmolLM2 135M QA model producing repetitive responses;
- a later SmolLM3 3B Q4_K_M candidate passing three English/Spanish interaction checks without repetition, with a reported 8-second greeting and 28–36-second responses for other prompts;
- a later simple greeting taking 2 minutes 11 seconds on the same named model, with model selection/provider state and QA profile separation also appearing in the surrounding conversation.

These are historical observations, not a controlled benchmark. The apparent latency variance must be decomposed into model identity/hash, engine build, context length, prompt length, cold/warm state, generation settings, streaming behavior, host load, and profile/model-store identity before drawing a model-quality or performance conclusion.

## 5. GEN0 target architecture

Retain the current runtime as the authoritative execution substrate. Add no duplicate state machine.

1. **Conversation and intent layer** — identify task type, language, constraints, requested outcome, and whether source grounding is required.
2. **Context assembly layer** — combine bounded conversation context, explicitly saved scoped memory, user-granted source retrieval, and approved workspace context. Preserve provenance and separate memory from source evidence.
3. **Model routing layer** — select among eligible local and explicitly authorized remote providers using task requirements, locality, context capacity, modality, readiness, and user preference. Record the resolved provider/model and routing reason.
4. **Planning layer** — produce a structured task DAG with acceptance conditions, dependencies, risk class, required capabilities, and stop conditions. A plan is data, not authority.
5. **Governance layer** — validate tool name and schema; bind exact arguments; apply capability policy, permission leases, approval requirements, and distribution restrictions. Only the application can authorize.
6. **Execution layer** — dispatch through existing execution routes; use bounded timeouts, idempotency, checkpoints, cancellation, and explicit failure/retry handling.
7. **Evidence and verification layer** — treat tool outputs as untrusted; preserve source provenance; verify claimed effects through read-back or tests; distinguish proposed, attempted, completed, and independently verified.
8. **Evaluation and observability layer** — record model/provider, prompt and context sizes, latency, token usage where available, tool proposals, approvals, results, retrieval/citation metrics, failure codes, and environment identity without logging secrets or unnecessary private content.

### Hybrid privacy contract

- Local is the default for private or user-granted source material.
- Remote use requires an explicit per-chat/request choice and visible locality.
- No implicit remote failover, provider switching, model downloads, or outbound transfer.
- Before remote transmission, disclose that the question and selected source excerpts leave the device.
- Secrets, credentials, private keys, and unrelated local files are never model context.
- Network-denial tests must prove local-only runs do not attempt non-loopback connections.

## 6. Framework/tool disposition

No framework is approved for runtime adoption in GEN0.

| Candidate | GEN0 disposition | Comparison target |
|---|---|---|
| LangGraph | Audit/reference only | Existing work-run state machine, checkpoints, DAG, pause/resume and approval semantics |
| Pydantic AI | Audit/reference only | Existing typed tool schemas, provider routing and validation |
| DSPy | Candidate for isolated prompt-optimization experiment after benchmark freeze | Reproducible improvement over fixed prompts and held-out evaluation |
| Promptfoo | Candidate evaluator, not presumed necessary | Coverage versus existing pytest, CLI evaluation and certification fixtures |
| Phoenix | Candidate observability tool | Coverage versus existing answer traces, run events and local logs |
| MCP | Existing capability; audit and reuse | Connector isolation, schema safety, explicit approval and provenance |

Do not install packages, introduce external services, or add a second agent runtime during this audit. The existing Múcaro stack is established; any adoption must demonstrate a concrete capability or quality gain that cannot be achieved more simply within the current architecture.

## 7. Capability and evaluation audit work packages

### A. Agent lifecycle and orchestration
- Map every state transition, checkpoint, task-DAG operation, pause/resume path, cancellation path and retry rule.
- Reconcile the declared limits with implementation and tests.
- Identify duplicate orchestration or state ownership.
- Verify recovery after process restart and stale/duplicate event handling.

### B. Controlled autonomy and security
- Inventory all model-proposable tools, schemas, risk classes and required capabilities.
- Test plan mode executes zero actions.
- Test model proposals cannot self-approve, alter policy, or forge completion.
- Test remote/network/write/destructive operations remain approval-gated.
- Test untrusted tool output, retrieved documents, attachments and subagent responses cannot inject instructions.
- Verify subagent scope isolation and bounded delegation.

### C. Context, memory and retrieval
- Map conversation truncation and context-budget behavior.
- Verify global/workspace/conversation memory scoping, disabled-memory exclusion and size limits.
- Reuse the existing retrieval and answer-trace benchmarks.
- Measure source selection, context precision, citation correctness, no-context behavior and cross-turn continuity.
- Preserve the distinction between memory context and cited evidence.

### D. Model/provider capability and hybrid routing
- Inventory exact model IDs, revisions, quantization, weight hashes, engine/server versions, context limits, modalities and tool-call support.
- Compare built-in, local OpenAI-compatible, remote OpenAI-compatible and Anthropic paths where already configured.
- Verify local-only routing, remote explicit consent, remote data disclosure, no silent fallback and network isolation.
- Separate provider readiness from response quality.

### E. Behavioral benchmark derived from the transcript
Curate test cases for:
- instruction hierarchy and constraint retention;
- English/Spanish parity and code-switching;
- concise versus detailed response adaptation;
- non-repetition and loop detection;
- task decomposition and dependency ordering;
- grounded facts versus inference/assumption/unknown;
- tool choice, argument correctness and approval compliance;
- proposed action versus executed action versus verified result;
- checkpoint continuity and recovery;
- memory relevance and scope;
- source citation, unsupported claims and no-source answers;
- latency and graceful provider failure.

For each case retain source span, normalized input, expected behavior, failure category, severity, test split, and adjudication status. Remove personal/contact information not necessary to the test. Keep the original transcript unchanged. Split by conversation/project, not random individual turns, to avoid leakage between train/tune and held-out evaluation sets.

### F. Performance and host compatibility
- Record host CPU architecture, OS, physical memory and available memory.
- Measure cold-start and warm-start latency, time-to-first-token, total latency, output tokens/second, input/output tokens, peak memory, CPU use, and failure rate.
- Run repeated samples with fixed prompts and generation settings.
- Report distributions (median and p95), not single best-case values.
- Treat Intel Mac qualification separately from the Apple Silicon release baseline.

## 8. Acceptance gates

GEN0 may close only when all applicable gates have evidence:

- **G01_SOURCE:** baseline commit, transcript bytes/hash and inherited receipts are pinned.
- **G02_INVENTORY:** model, agent, memory, retrieval, tool, execution, schema and evaluation capabilities are mapped to exact source files and tests.
- **G03_PRESERVATION:** application, model, SQLite schema v5 and prior receipts remain unchanged.
- **G04_GOVERNANCE:** controlled-autonomy positive and negative cases are specified and mapped to existing tests.
- **G05_HYBRID_PRIVACY:** local/remote boundaries and explicit consent behavior are verified.
- **G06_EVALUATION:** curated behavioral benchmark, splits, metrics, baselines and failure adjudication rules are defined.
- **G07_PERFORMANCE:** reproducible Intel-host and provider-specific measurement protocol is ready; actual host measurements remain OPEN until executed.
- **G08_FRAMEWORK:** framework adoption/rejection decisions are evidence-based and do not duplicate existing capabilities.
- **G09_RELEASE:** no production promotion; no runtime or schema modification in GEN0.

A design document or passing unit test alone does not certify the complete agent. Any unexecuted native, live-provider, or host-specific check remains OPEN.

## 9. Immediate next vector

1. Complete the source-level capability inventory against the exact baseline commit.
2. Read the relevant tests and release receipts for work-runs, agent-loop, checkpoint/DAG, model routing, TGT-008/009/010, MATRIX-012, retrieval quality and answer traces.
3. Build the transcript case index using the pinned source hash; classify model, orchestration, context, UI, provider, and host failures separately.
4. Establish the evaluation matrix and exact denominators.
5. Record unresolved gaps and recommend the smallest isolated follow-up experiments.

**GEN0 status:** architecture established at source-design level; initial capability audit in progress; no runtime implementation, model change, schema change, or production promotion authorized.


## 10. Initial source-to-test mapping

The following test files were inspected at the pinned baseline. This is a source inventory only; none of these test suites was executed during this remote GitHub audit.

| Capability | Existing test surface | Coverage observed in test names/source |
|---|---|---|
| Agent tool proposals | `backend/tests/test_agent_loop.py` | approval and denial; local read-only Auto policy; remote approval; plan mode; malformed/unknown tool rejection; untrusted tool-output fencing; step budget; scoped memory; agent trace |
| Run lifecycle | `backend/tests/test_work_runs.py` | ordered event stream; persisted turns; idempotency; plan/ask/auto semantics; explicit retry; stop/cancel; FIFO queue; restart recovery; event replay |
| Durable checkpoints | `backend/tests/test_agent_checkpoints.py` | valid state transitions; crash/resume; stale-sequence conflicts; concurrent resumers; idempotent completion; contradictions and adjudication; corrupt payload rejection |
| Task dependency DAG | `backend/tests/test_agent_task_dag.py` | deterministic graph construction; invalid graph rejection; dependency unlocking; downstream blocking after failure; definition hash; checkpoint ownership |
| Hybrid model routing | `backend/tests/test_model_routing_policy.py` | safe offline default; explicit live permission; no silent fallback; allowlist and conflicting-constraint rejection |
| Memory selection | `backend/tests/test_memory_policy.py` | disabled-item exclusion; duplicate removal; kind and size bounds; no silent truncation |
| Subagent isolation | `backend/tests/test_subagents.py` | delegated task approval; child tool approvals; bounded delegation; parent context isolation; cancellation and result provenance |
| Retrieval quality | `scripts/evaluate_retrieval.py` and retrieval fixtures | deterministic retrieval strategy comparison and reported retrieval/citation metrics |

### Initial audit conclusions

- **Do not replace the current orchestration with LangGraph in GEN0.** Múcaro already has a persistent work-run state machine, a separately versioned checkpoint contract, a task DAG, pause/resume behavior, and explicit approval handling. A new framework would duplicate state and authority unless a specific unmet requirement is demonstrated.
- **Do not add Pydantic AI as a second agent runtime.** First compare its typed interface benefits with the existing JSON-schema validation, provider router and shared contract registry. A narrow adapter may be considered only if it removes a measured gap without taking over persistence or authorization.
- **Do not assume Promptfoo or Phoenix is required.** The repository already has pytest-based agent/security regressions, CLI evaluations, retrieval certification, run events and answer traces. Determine whether external evaluation/observability adds distinct coverage before introducing dependencies or services.
- **DSPy is the most plausible isolated experiment for prompt optimization**, but only after the six transcript cases are expanded, expected outcomes are adjudicated, and a conversation-level held-out set is frozen. Optimization must not train against the held-out cases.
- **The largest identified evaluation gap is comparative assistant behavior quality**, not absence of agent plumbing. Existing retrieval and authorization tests do not prove that the selected model gives useful, concise, non-repetitive, bilingual answers or creates relevant plans.
- **The Intel performance evidence is unresolved.** The transcript reports SmolLM3 3B results on the Intel Mac, but the measurements are not reproducible from the transcript. The release declaration's official baseline is Apple Silicon. Keep Intel engineering qualification distinct.
- **The 2m11 response must not be attributed to model weights alone.** The transcript also shows separate QA model-store profiles and routing/readiness problems. Measure model generation, queueing, engine lifecycle, context construction and app orchestration independently.

No runtime tests, native Mac actions, model downloads, model replacement, SQLite migration, application changes, or production promotion occurred in this audit.
