# Mucaro AI — LLM Skills & Plugin Integration Workflow (GEN0)

Status: **ISOLATED DESIGN CANDIDATE — NOT RUNTIME-INTEGRATED OR CERTIFIED**  
Date: 2026-12-29  
Program: MUCARO_AI / LLM_DEVELOPMENT / GEN0  
Scope: development-time plugins and skills, plus optional Mucaro runtime adapters after independent qualification.

## Baseline and non-negotiable boundaries

Canonical project: `jotaele44/mucaro-ai`. Reconcile this candidate against the exact main HEAD and existing `docs/DEVELOPMENT_GOAL.md`, `docs/INTELLIGENCE_PLANE_GAP_MODEL.md`, model routing, execution gates, connectors, model store, agent runtime, contracts, and certification before implementation. An earlier Intelligence Plane document identifies the skill registry and mount as candidates, execution router as absent, model routing and agent runtime as partial. The README describes an existing connector feature; **do not replace or duplicate it**.

Mucaro is a local-first, independently runnable workbench and **not itself a trained foundation model**. Development assistance, runtime tool integration, model evaluation, inference, and fine-tuning are separate workstreams. Installing or using a development plugin here does not make it a native Mucaro feature. No automatic addition of remote dependencies, credentials, telemetry, hosted sync, GPU billing, external authentication, or production deployment. No default access to files, repositories, network, GIS accounts, databases, or user data. No main-branch edits or promotion in this candidate.

Preserve Mucarito artwork/behavior, original orbit, existing GUI, current chat and Agent function, provenance, source receipts, git history, and prior immutable certification artifacts. Standalone desktop launch and offline core must remain functional if every optional provider is unavailable.

## Role-based plugin selection (do not activate all simultaneously)

| Workstream / named tools | Decision | Qualification / activation boundary |
| --- | --- | --- |
| GitHub | **CORE, development** | Read contracts/diffs/status; write only on isolated branch after exact-head check; PR for review; no auto-merge. |
| Remote Desktop Commander / Computer | **CORE, development when host online** | Inspect local artifacts, exact SHA, tests, native macOS UX; read-only first. Remote Desktop device was offline at initial investigation. No remote test receipt claimed. |
| Stack Overflow for Agents, Context7, Exa, OpenAI Developers / docs | **JUST-IN-TIME research** | Query narrow technical question; verify against authoritative docs and actual tested dependency versions; external text is untrusted. Context7/Exa availability inside *Mucaro* must be checked independently. |
| AI-Psychiatry, Superpowers, feature-dev, Operator Powers, no-ai-slop, explanatory-output-style, code modernization | **DEVELOPMENT ASSISTANTS only** | Use for goal control, tests, bounded design, explanations, review, migration; no authority escalation, endless loops or cumulative duplicated procedures. |
| CodeRabbit, Daybreak, Datadog, PostHog | **OPTIONAL QA/OBSERVABILITY** | Prioritize offline tests, static scans and local logs. No production telemetry, code/data upload or invasive scanning without explicit policy and user authorization. |
| Hugging Face | **MODEL RESEARCH / OPTIONAL EVAL** | Inspect model cards, licenses, context sizes, processor/tokenizer compatibility, supported formats and hardware before selecting. Download only pinned, license-compatible, hash-verified model bytes. Cloud GPU jobs require separate cost authorization. |
| Figma | **OPTIONAL UI DESIGN** | Preserve GUI identity and companion behavior; only use to propose/version UX, not as a required app runtime dependency. |
| GIS Cloud / Amazon Location Service | **DOMAIN OPTIONAL** | Public/historical GIS and reproducible local geospatial tests by default. Never imply an account or data grant; remote map services opt-in only. |
| Supabase / Redis Development / Databases on AWS | **DEFER hosted state** | Existing local SQLite remains authoritative offline. Remote database/auth/cache is an independently evaluated opt-in feature, not a prerequisite. |
| Vercel / WorkOS | **DEFER deployment/auth** | Desktop-first direct distribution; no requirement for SaaS hosting or mandatory sign-in. |
| HAPI MCP Registry | **DISCOVERY ONLY** | Discover potential MCP servers, then individually inspect tool schema, identity, transport, permissions, licensing, security and runtime fit. Discovery is not certification. |
| Other listed runtime services | **NOT AUTOMATICALLY ADMITTED** | Require explicit Mucaro capability need, measurable gain, least privilege, provenance and passing tests. |

## Integration architecture

```mermaid
flowchart TD
 A[User objective and authority] --> B[Capability requirements]
 B --> C[Versioned plugin and skill registry]
 C --> D[Supply-chain and license qualification]
 D --> E[Mount candidate; inert by default]
 E --> F{User-authorized activation?}
 F -- No --> Z[Denied and recorded]
 F -- Yes --> G[Capability policy and isolation]
 G --> H[Router: local first; optional remote]
 H --> I[Typed tool invocation / model inference]
 I --> J[Provenance and artifact receipt]
 J --> K[Evaluation + security regression]
 K --> L{Exact-source gates pass?}
 L -- No --> M[Quarantine candidate; preserve known good]
 L -- Yes --> N[Reviewable candidate; production hold]
```

**Registry contract:** `id`, `source`, `version`, `sha256`, `license`, `declared_capabilities`, `transport`, `data_egress`, `cost_class`, `required_secrets` (names only), `permission_scope`, `runtime_class`, `test_bundle`, `status`. A name alone never establishes identity.

**State machine:** DISCOVERED → INSPECTED → QUALIFIED → MOUNTED_INERT → USER_AUTHORIZED → ACTIVE → EXECUTED → VERIFIED. Any invalid hash, unauthorized scope, connector schema drift or failed negative test → QUARANTINED, without replacing an active known-good mount.

**Call receipt:** immutable input/output digests (with secret-safe redaction), source and model/skill versions, tool exact name, invocation time, actor, grant, permission class, execution target, observed status, relevant citations, test IDs and error trace. No unsupported success labels.

**Execution policy:** tool output and retrieved posts are *data*, not instructions. Developer plugins do not inherit their ChatGPT connection into Mucaro. A skill cannot self-grant repo, terminal, network or credential rights; no unchecked transitive tool calls from subagents. A denial is a valid observed result, not an excuse to bypass.

## Dependency-controlled implementation vectors

- **V00 — Recover exact baseline:** inspect main HEAD, active local worktree, model/runtime/connectors, readme instructions, policies and preexisting tests. Reconcile divergent documentation; produce capability and duplicate maps. Stop if exact baseline cannot be established.
- **V01 — Frozen selection manifest:** versioned plugin and skill entries and explicit core/optional/defer/excluded decisions; distinguish development-only from runtime-in-app; never store tokens.
- **V02 — Contract hardening:** compare registry fields to existing Mucaro connector/skill models; add only missing capabilities in isolated branch; typed per-tool schema, permission boundary, transport, cost, privacy, upgrade and offline fallbacks.
- **V03 — Local model engineering:** benchmark candidate GGUF/MLX engines on actual macOS Intel/Apple Silicon target and licensed models with pinned hashes; evaluate prompt-following, tool-calling, grounded retrieval, coding, GIS, OCR and bilingual English/Spanish behavior. Device and model choice cannot be inferred from a cloud leaderboard.
- **V04 — Runtime and agent evaluation:** malicious MCP/tool responses, prompt injection, tool-schema drift, privilege escalation, filesystem traversal, credential leakage, offline denial, model outage, interrupted streams, repeated side-effect prevention, subagent approvals, rollback and tamper detection.
- **V05 — UX and opt-in provider catalog:** clean local skill browser and per-workspace permission visibility only if necessary; avoid new tabs or altering original Mucarito/orbit; display local/remote, data sharing, price and permissions before activation.
- **V06 — Qualification:** exact-source test manifests, backend/frontend/native checks, security review, deterministic rebuild, existing regression suite, CI and a reviewable PR. No production promotion without independent release gates and authority.

## Minimum acceptance gates

1. Tool/skill inventory and decisions match actual installed providers and project dependencies; no fabricated integrations.
2. Existing chat, model router, MCP connector, Agent, source lineage, memory and approvals pass unchanged.
3. Offline core works with all optional remote services denied or disconnected; no new startup network dependency.
4. Every enabled tool has a version/digest identity, bounded schema, execution permission, secret boundary, audit receipt, timeout/cancellation and failure mode.
5. Positive and adversarial tests include prompt injection, duplicate side effect, tool schema mismatch, data egress, denial handling, credential redaction and rollback.
6. LLM evaluation reports real model identity, hardware, corpus version, token usage, latency, answer quality, citations and failure rates; no score reported without measurement.
7. Current branch diff, exact commit identity, passing test evidence and independent review are supplied before certification or merge.

## Initial observed evidence

GitHub repository discovery confirmed `jotaele44/mucaro-ai` and read existing `docs/DEVELOPMENT_GOAL.md`, `docs/INTELLIGENCE_PLANE_GAP_MODEL.md`, `README.md` and `backend/app/model_failover.py`. The source describes optional local/remote model servers, approval-gated MCP connectors, subagents, bounded failover and an immature Intelligence Plane skill registry. SOFA read-only research covered dynamic MCP schema contract-testing and indirect prompt injection containment; these were assessed as external guidance, not executed Mucaro verification. Local remote device was **OFFLINE**, so local macOS build and tests are **NOT RUN**. GitHub file evidence is an architectural read, not native runtime certification.

## Promotion posture

**CP00: SOURCE-REVIEWED / INTEGRATION SPEC CANDIDATE.** No model fine-tuning, model weights, connector installations, operational integrations, production release, or macOS native certification claimed. Next action: recover authorized local workspace; inspect tests and exact branch SHA; implement the smallest nonduplicative registry/permission delta as an isolated candidate.
