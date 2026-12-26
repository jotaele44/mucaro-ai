# MUC-LLM-001 — Múcaro Intelligence Development Program

Status: DEFINED DEVELOPMENT TARGET; implementation and qualification tracked separately.

## Objective

Establish independent, local-first model development and a reproducible intelligence baseline in support of [Múcaro's mission](../README.md). Improve trustworthy Puerto Rico-specific bilingual reasoning, evidence-grounded retrieval and governed tool use. The model program complements rather than replaces the existing provider-independent orchestration platform.

Do not equate a working chat interface with a trained Múcaro foundation model, a passed model benchmark or a certified release.

## Reuse the existing foundation

Before introducing dependencies or registries, inspect the actual working local chat build, source implementation and applicable contracts:

- [Model runtime](../schemas/model_runtime.schema.json) and [model manifest](../schemas/model_manifest.schema.json).
- [Model engine](../backend/app/model_engine.py), [model store](../backend/app/model_store.py) and [model router](../backend/app/model_router.py).
- [Capability policy](../backend/app/capability_policy.py), [retrieval](../backend/app/retrieval.py) and [memory](../backend/app/memory.py).
- [Flagpole](MUCARO_FLAGPOLE_V1.md), [runtime independence](RUNTIME_INDEPENDENCE.md) and [Intelligence Plane](INTELLIGENCE_PLANE_GAP_MODEL.md) contracts.

The existing content-addressed weights and supervised engine are canonical reuse candidates. Extend compatible contracts only where a verified gap exists. FED-CAP-001 and any Foundry implementation must be inspected at their actual source revisions; a program name is not proof of integration.

## Execution vectors

### A — Baseline recovery

01. Recover exact Mucaro-AI remote HEAD.
02. Inspect working local chat implementation.
03. Identify current inference runtime.
04. Identify loaded model and weight identity.
05. Verify model licensing.
06. Inspect tokenizer and context limits.
07. Measure available hardware resources.
08. Inspect existing inference benchmarks.
09. Inspect FED-CAP-001 integration contracts.
10. Inventory existing intelligence components.

### B — Intelligence architecture

11. Define canonical model abstraction.
12. Establish model lifecycle contracts.
13. Establish or extend the existing model registry.
14. Establish dataset registry.
15. Establish experiment registry.
16. Define cognitive orchestration boundaries.
17. Define knowledge retrieval contracts.
18. Define persistent memory contracts.
19. Define structured tool-use contracts.
20. Preserve deterministic authority controls.

### C — Foundation model qualification

21. Discover eligible open-weight models.
22. Evaluate compatibility with the actual development hardware and the supported Apple Silicon release target as separate lanes.
23. Evaluate licensing and redistribution.
24. Evaluate memory and storage requirements.
25. Establish reproducible inference benchmarks.
26. Measure current model performance.
27. Compare eligible foundation candidates.
28. Establish MúcaroBench v0.1.
29. Execute baseline intelligence evaluations.
30. Select a qualified initial foundation model.

### D — Model Foundry

31. Define Model Foundry architecture.
32. Reuse qualified Capability Foundry infrastructure.
33. Establish reproducible training pipeline.
34. Establish dataset qualification controls.
35. Establish LoRA adaptation capability.
36. Establish model evaluation pipeline.
37. Establish quantization pipeline.
38. Establish model versioning and rollback.

### E — Múcaro Core

39. Establish Puerto Rico knowledge perimeter.
40. Inventory Federation knowledge producers.
41. Identify eligible training datasets.
42. Establish bilingual evaluation corpus.
43. Establish evidence-grounded reasoning corpus.
44. Establish structured tool-use corpus.
45. Qualify initial training dataset.
46. Determine feasible training configuration.
47. Train an isolated pilot adapter when authorized.
48. Compare pilot against frozen baseline.
49. Preserve reproducible experiment receipts.
50. Advance qualified independent vectors.

## Model and knowledge development boundaries

- Prefer qualified open-weight models and parameter-efficient adaptation before considering training from scratch. No model family, weight identity, license, capacity or benchmark score is selected by this document.
- Keep changing facts in authoritative retrieval systems. Train language, reasoning and tool-use behavior with independently qualified datasets; do not substitute memorized model output for source evidence.
- Include Spanish and English, Puerto Rico history, geography, civic institutions, public finance, infrastructure, natural resources, and conservation education in the candidate evaluation perimeter. Use eligible authoritative sources and respect privacy and sensitive wildlife information.
- Record exact source, weights, tokenizer, runtime, license, hardware, context size, evaluation fixtures, experiment configuration, and positive and negative results. Separate synthetic, held-out and real-world evaluation; disclose what each establishes.
- Evaluate accuracy, reasoning, language, source integrity, structured output, uncertainty, memory, permissions and efficiency. A security or authority failure prevents promotion regardless of aggregate score.
- Preserve known-good model and application versions; make promotion and rollback explicit. Do not allow learning artifacts, retrieved content or model weights to confer execution authority.

## Constraints and acceptance

Reuse canonical infrastructure and preserve working local chat functionality. No duplicate inference engines, unqualified training data, implicit authority, uncontrolled self-modification, unauthorized external compute expenditure, destructive storage operations, main modifications or production deployment.

Accept a training or model candidate only after license and data-permission checks, model and dataset identity verification, feasible resource assessment, isolated reproducible execution and held-out evaluation have passed within the declared scope. Require explicit authorization for pilot training, promotion and release. Certification remains withheld pending qualification and the existing [release gates](CERTIFICATION.md).

This document defines work; it does not report training, benchmarking, deployment or certification results.
