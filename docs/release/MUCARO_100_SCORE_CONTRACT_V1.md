# MUCARO_100_V1 — Strict Score and Certification Contract

Status: BINDING GOVERNANCE PROJECTION  
Adopted by project authority: 2026-10-20  
Artifact execution: NOT_APPLICABLE

## Purpose

MUCARO_100_V1 defines the terminal meaning of "100/100" without creating a third denominator and without changing historical scoring.

It composes two already-canonical ledgers:

1. The frozen 100-row capability denominator at `_architecture/mucaro_v1_denominator.json`.
2. The release-engineering denominator at `_architecture/release/`, currently 145 rows: 144 applicable requirements plus one formally justified `NOT_APPLICABLE` row (139 rows until denominator migration M-001, below).

## Fixed-denominator rule

The capability denominator remains exactly 100 stable IDs. The release denominator remains governed by the existing frozen checkpoint and scope-delta rules. Rows may not be deleted, merged, weakened, reclassified as N/A, or hidden merely to improve a score.

A legitimate future denominator migration must be explicit and versioned. It must preserve and report:

- INTERSECTION
- A_ONLY
- B_ONLY
- UNION
- SYMMETRIC_DIFFERENCE
- adoption authority
- provenance
- regression impact
- arithmetic closure

The current MUCARO_100_V1 terminal release target is 144/144 applicable release requirements PASS.

### Denominator migration M-001 (2026-12-02)

The release denominator moved from 139 to 145 rows when the built-in model runtime scope was adopted.

- A (before): the 139 rows at commit `3aec688`. B (after): 145 rows.
- INTERSECTION: 139 rows, every row of A, unchanged in text, scope state and acceptance state.
- A_ONLY: none. No row was deleted, merged, weakened or reclassified.
- B_ONLY: `SD-014`, `SD-015`, `SD-016`, `SD-017`, `SD-018`, `SD-019`.
- UNION: 145 rows. SYMMETRIC_DIFFERENCE: the six B_ONLY rows.
- Adoption authority: project-owner scope decision of 2026-12-02, recorded on each row in `_architecture/release/scope_delta_ledger_v1.json`.
- Provenance: Ollama capability-gap assessment of 2026-12-02; contradiction `RC-010` adjudicates the conflict with flagpole invariant 1 and assumption A3.
- Regression impact: PASS stays at 80 rows. OPEN rises from 31 to 37, so the strict release score falls from 80/138 to 80/144. No certified state changes.
- Arithmetic closure: 80 PASS + 37 OPEN + 22 PROVISIONAL + 5 BLOCKED + 0 FAIL + 1 NOT_APPLICABLE = 145.

The executable record is `RELEASE_DENOMINATOR_MIGRATIONS` in `backend/app/mucaro_100.py`.

## Strict certification score

Only `PASS` receives certification credit.

`PROVISIONAL`, `OPEN`, `BLOCKED`, `FAIL`, `UNVERIFIED`, `AUDIT_ONLY`, `NONCANONICAL`, `CANDIDATE_NOT_IDENTITY`, and `UNRESOLVED` receive zero strict credit.

Historical weighted or partial scores remain valid as historical engineering-progress metrics. They cannot satisfy MUCARO_100_V1.

## Terminal rule

MUCARO_100_V1 is certified only when all of the following are simultaneously true:

- capability denominator identity is exactly 100/100 frozen rows;
- all 100 capability rows are PASS;
- release denominator arithmetic closes at 145 total rows;
- exactly one release row is justified NOT_APPLICABLE;
- all 144 applicable release rows are PASS;
- the existing release terminal rule reports `MUCARO_AI_RELEASE_GRADE_CERTIFIED`;
- no required release FAIL, OPEN, PROVISIONAL, or BLOCKED residue remains;
- no active release blocker remains;
- no material contradiction remains unresolved;
- evidence is bound to the exact source and artifact identities required by the underlying ledgers.

## Non-equivalence invariants

GUI PASS is not backend PASS. Backend PASS is not product PASS. Desktop PASS is not mobile PASS. Chromium PASS is not WebKit PASS. Emulation PASS is not physical-device PASS. Build PASS is not package PASS. Package PASS is not install PASS. Install PASS is not upgrade PASS. Upgrade PASS is not rollback PASS. Local PASS is not hosted PASS. PR-head PASS is not main-head PASS. Source PASS is not distributed-artifact PASS. Historical PASS is not current-head PASS. Script success is not certification.

## Executable boundary

`python3 scripts/certify_mucaro_100.py --format text` reports the current strict projection without changing repository state.

`python3 scripts/certify_mucaro_100.py --strict --format text` exits nonzero until the complete terminal rule is satisfied.

The executable implementation must use the existing denominator and release-control modules. It must not maintain a parallel mutable requirement list.
