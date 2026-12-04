# Inicio prototype evidence

Base commit: 3aec6883e5708502f2acb7a5e421d8b9099c9fd3. The prototype reuses the repository's local owl icon as temporary artwork. The exact desk illustration and MP4 source bytes were unavailable in the implementation workspace. This ledger reconciles the transient states previously recorded in two-second contact sheets and scene-change review. Frame-level closure remains open.

| Recording / approximate elapsed time | Transient control or transition | Prototype disposition |
|---|---|---|
| Dec 2, 0–42 s | Selected choice, optional typed answer and keyboard, Next, back, close, second page, final Submit | Existing run decisions and freeform answers have backend coverage. Full two-page decision UI remains open. |
| Dec 2, 42–56 s | Submitted choices enter transcript, command count and working status update, queued message, stop | Reused Chat and work-run controller. Backend tests exercise queued work, stop during a tool and cancellation while approval is pending. |
| Nov 23, 0–9 s | Device offline, provider request, Sign in or Skip, provider method picker | Local availability and offline answering tested. Provider handoff remains open. |
| Nov 19, 0–32 s | Star, sort sheet, list menu, completed disclosure, recurring completion toast with Undo | Planner completion and recurrence undo remain open. |
| Nov 19, 32–71 s | Quick add, keyboard, save, subtask, calendar sheet, set time, grouped completion and undo | Planner editor remains open. Inicio implements reversible file selection before import. |
| Nov 14, 0–19 s | File chip removal, model and effort sheets, checkmark, keyboard, back, close and send | File removal and undo, prompt submission, model settings and evidence return use the live app. Provider-specific effort controls remain open. |

## Repeat the Linux rendered check or the hosted OS matrix

Build the frontend, install Python dependencies and Playwright, then run qa/inicio_journey.py. The harness starts its own loopback service with temporary data, disallows external page requests and marks the device offline. It compares the source digest and exported answer bytes before and after a backend restart. Local testing used the default mock model. Native packaged launch and machine-wide disconnected operation require separate receipts.

    npm --prefix frontend ci
    npm --prefix frontend run build
    python -m pip install -e ".[dev]" playwright==1.62.0
    python -m playwright install chromium
    python qa/inicio_journey.py
    python -m pytest -q backend/tests/test_work_runs.py backend/tests/test_agent_checkpoint_process_recovery.py backend/tests/test_offline_independence.py

Rollback: switch a disposable checkout back to the base commit. All QA application data lives in a temporary directory.
