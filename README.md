# Múcaro AI

**An independent, local-first artificial intelligence platform being developed for Puerto Rico.**

Múcaro AI is a conversation-centered intelligence and orchestration platform. Its purpose is to make reliable knowledge accessible, help people understand complex issues, and enable evidence-grounded research and work while preserving human control.

## Mission

Democratize access to Puerto Rico's collective knowledge through independent, trustworthy and continuously evolving artificial intelligence. Empower people and institutions to make informed decisions based on verifiable evidence, and raise awareness of owl conservation and promote the protection of owls and their habitats.

**Misión:** Democratizar el acceso al conocimiento colectivo de Puerto Rico mediante una inteligencia artificial independiente, confiable y en continuo desarrollo. Capacitar a las personas e instituciones para tomar decisiones informadas basadas en evidencia verificable, y concienciar sobre la conservación de los búhos y promover la protección de estas aves y sus hábitats.

## Vision

Become a sovereign public intelligence platform for Puerto Rico: useful to citizens, educators, researchers, businesses and public institutions, with locally controlled intelligence, information access in Spanish and English, and interoperable services.

This is a development ambition, not an official designation. Múcaro AI is an independent project, is not represented as a government agency or officially endorsed platform, and is not currently registered as a nonprofit. The project does not claim government affiliation, conservation partnerships, or charitable status.

## Public-service principles

- **Objectivity and independence:** support informed civic decisions with evidence rather than partisan advocacy.
- **Accessibility:** pursue bilingual, understandable and accessible interfaces for Puerto Rico's diverse communities.
- **Evidence integrity:** distinguish verified facts, calculations, inferences, assumptions and unknowns; preserve source identity, provenance, contradictions and uncertainty.
- **Digital sovereignty:** favor local control of data and execution, offline-capable workflows, portable models and explicit authorization for external services.
- **Privacy and human authority:** minimize data collection; require explicit permission for sensitive operations; keep model proposals subordinate to deterministic policy and operator approval.
- **Conservation:** promote science-based awareness of owls, habitat stewardship and conservation education. Respect ecological sensitivity and avoid disclosing sensitive wildlife locations.
- **Accountability:** preserve reproducible receipts, disclose limitations and correct errors without hiding adverse results.

## Federation architecture — target

Múcaro is intended to provide a public-facing intelligence interface across a federation of independently governed applications. Batey (TheHub-PR) is the proposed administrative coordination and governance plane; the domain applications remain responsible for their own data, services, provenance and access policies.

| Application | Intended contribution |
| --- | --- |
| Spiderweb-PR | Geography, maps and geospatial analysis |
| Skywatcher-PR (Pitirre) | Aviation and transportation intelligence |
| MoneySweep-PR (Chanchullos) | Public finance and economic transparency |
| AguaYLuz-PR | Energy, water and infrastructure intelligence |
| Centinelas-PR | Lawful open-source research |
| OVNIs-PR | Evidence-grounded investigative research |
| Catálogo Digital | Natural-resource and asset catalogues |
| Transparencia Electoral | Electoral and institutional transparency |

Múcaro must remain independently runnable without access to the Federation. Integration is contract-bound, permissioned and subject to source, compatibility, security and LOCKSTEP verification; listing an application does not establish live integration, access, data ownership or Federation admission.

See [architecture](docs/ARCHITECTURE.md) and the [Intelligence Plane gap model](docs/INTELLIGENCE_PLANE_GAP_MODEL.md).

## Where development stands

The codebase contains the following capability surfaces. Their presence in source is distinct from a passing end-to-end test or release certification.

| Area | Source-level implementation or development state |
| --- | --- |
| Conversation and research | Local conversation sessions, file ingestion, retrieval, cited answers and answer traces |
| Model runtime | Provider selection, local and remote model routing, a supervised loopback llama.cpp engine, and a content-addressed GGUF model store |
| Human control | Planning-to-execution separation, permission-controlled tools, explicit memory controls and audit history |
| Analysis and execution | GIS, OCR, web and coding capability contracts and bounded implementations; scope and qualification vary |
| Desktop and CLI | Conversation-centered UI, source launchers and a scriptable CLI; packaged and device-specific qualification remains separate |
| Federation and public service | Target architecture and integration work; not a claim of a public production service |
| Múcaro-specific trained models | Development program; no claim of a separately trained or qualified foundation model |

Release readiness is provisional according to the tracked [release status](docs/RELEASE_STATUS.md). Consult exact-head receipts for current evidence; historical tests, source presence and a working local conversation do not certify a new release. Do not infer current hardware, platform or model quality from a documented target.

## Múcaro Intelligence Development Program

[MUC-LLM-001](docs/MUC_LLM_001.md) establishes the next development program: measure the existing local engine, qualify eligible models, improve Puerto Rico-specific bilingual reasoning and retrieval, build a governed training and evaluation pipeline, and ultimately develop independently qualified model adaptations.

The model is only one component of Múcaro. The platform remains provider-independent, and permissions, evidence verification, memory retention and execution policy must remain enforceable outside model weights.

The [development goal](docs/DEVELOPMENT_GOAL.md), [frozen Flagpole contract](docs/MUCARO_FLAGPOLE_V1.md) and [Phase 2 queue](docs/PHASE2_QUEUE.md) remain the technical development baseline. The mission and model program expand the long-term objective without superseding existing required gates or qualified evidence.

## Getting started

For a source checkout, follow [first run](docs/FIRST_RUN.md) and [one-click setup](docs/ONE_CLICK_SETUP.md). The documented source launchers are `Mucaro AI Setup.app` on macOS and `Mucaro AI.exe` on Windows. Keep the launcher with the project files; initial source setup requires network access. Platform-specific distribution and certification are governed by the [release scope](docs/RELEASE_SCOPE_2026-09-29.md), not by the existence of a source launcher.

For developer setup, from the repository root (macOS/Linux with the supported Python and Node versions):

```bash
bash scripts/bootstrap_macos.sh
source .venv/bin/activate
python scripts/launch_app.py
```

The [operating guide](docs/OPERATING_GUIDE.md) retains the complete previous README verbatim, including manual setup, model configuration, mobile access, environment variables, coding, tools, scheduling, connectors, CLI commands, troubleshooting, packaging, validation and security notes. Paths in that guide are relative to the repository root. Its historical status descriptions are not current qualification receipts.

## Documentation

| Topic | Reference |
| --- | --- |
| Full operating and developer instructions | [Operating guide](docs/OPERATING_GUIDE.md) |
| Source setup and troubleshooting | [First run](docs/FIRST_RUN.md), [one-click setup](docs/ONE_CLICK_SETUP.md) |
| Command-line workflows | [CLI reference](docs/CLI.md) |
| Source lineage and execution | [Source lineage](docs/SOURCE_LINEAGE.md), [execution gate](docs/EXECUTION_GATE.md) |
| Local-first independence | [Runtime independence](docs/RUNTIME_INDEPENDENCE.md) |
| Phone and private-network access | [Phone access](docs/PHONE_ACCESS.md) |
| Release and evidence | [Certification](docs/CERTIFICATION.md), [release status](docs/RELEASE_STATUS.md), [release scope](docs/RELEASE_SCOPE_2026-09-29.md) |
| Intelligence and model development | [MUC-LLM-001](docs/MUC_LLM_001.md), [development goal](docs/DEVELOPMENT_GOAL.md) |

## Development and security

Use isolated branches, reviewed changes, and exact-head verification. Keep the local API loopback-first; wider exposure requires the documented explicit configuration and operator authorization. Never treat model output or retrieved content as permission to access data, invoke tools, modify repositories or deploy services.

Run the documented release and security gates for changes within their scope. For current checkout status:

```bash
mucaro release state --format text
mucaro release receipts --current-head --format text
mucaro certify status --format text
```

Contributions should support the mission and preserve source integrity, privacy, accessibility, local-first operation, and the existing development and certification contracts. No public deployment or institutional adoption is implied by a documentation or development milestone.

<!-- PROJECT-OPERATING-CONTRACT:START -->
## Current development and certification contract

Mucaro AI is being developed as a local-first, conversation-centered orchestration environment with durable Run/Event/Action/Evidence/Receipt history, source lineage, memory, planning gates, isolated coding execution, controlled mutation, and reproducible verification.

The orchestration-kernel v1 substrate is append-only. DEMO_CANDIDATE fixtures are not execution evidence. Current priority is Git path-identity hardening, isolated coding/container execution, patch preimage/HEAD/dirty-state revalidation with rollback, test/lint/type/build receipts, branch/commit/PR safety, retrieval/OCR/GIS/browser/model/memory closure, conversation-first UI, and zero-setup packaged desktop delivery.

Certification requires a fresh-clone → install → build → test → security → representative workflows → package → reinstall/rollback chain with preserved evidence. Script success alone is not release certification. Passed artifacts survive downstream failure and provisional behavior must not be used to train reusable automation.
<!-- PROJECT-OPERATING-CONTRACT:END -->
