"""Task plans, workbench plans and approvals.

Moved verbatim from create_app; registered in the original order by main.create_app."""
from __future__ import annotations

from fastapi import Depends, FastAPI

from ..db import upsert_payload
from ..development_workbench import WorkbenchPlanError
from ..development_workbench import compile_plan as compile_workbench_plan
from ..execution_gate import analyze_task, approve_execution
from ..execution_workbench import create_plan as create_workbench_execution_plan
from ..main import api_error
from ..models import ApprovalRequest, PlanRequest, WorkbenchPlanRequest
from ..runtime_identity import current_git_head
from ._context import RouteContext


def register(app: FastAPI, ctx: RouteContext) -> None:
    cfg = ctx.cfg
    require_auth = ctx.require_auth
    @app.post("/plan")
    def plan(req: PlanRequest, _auth: dict = Depends(require_auth)) -> dict:
        gate = analyze_task(req.user_request, inputs_available=req.inputs_available, approval_state=req.approval_state)
        upsert_payload("execution_gates", "task_id", gate, cfg.sqlite_path)
        return gate

    @app.post("/workbench/plan")
    def workbench_plan(req: WorkbenchPlanRequest, _auth: dict = Depends(require_auth)) -> dict:
        """Compile a user-visible workbench plan without granting execution authority."""
        observed_source_head = current_git_head(cfg.project_root)
        claimed_source_head = req.source_commit.lower() if req.source_commit else None
        if claimed_source_head is not None:
            if observed_source_head is None:
                raise api_error(
                    "ERROR_WORKBENCH_SOURCE_IDENTITY_UNAVAILABLE",
                    "A source commit was supplied but the running Mucaro source identity is unavailable.",
                    status_code=422,
                )
            if claimed_source_head != observed_source_head.lower():
                raise api_error(
                    "ERROR_WORKBENCH_SOURCE_IDENTITY_MISMATCH",
                    "The supplied source commit does not match the running Mucaro source identity.",
                    status_code=409,
                    claimed_source_commit=claimed_source_head,
                    observed_source_commit=observed_source_head.lower(),
                )

        try:
            compiled = compile_workbench_plan(
                req.user_request,
                source_commit=claimed_source_head,
                features=req.features,
                approval=False,
            )
            execution_plan = create_workbench_execution_plan(
                req.profile,
                req.network,
                req.hardware,
                req.platforms,
            )
        except (WorkbenchPlanError, ValueError) as exc:
            raise api_error("ERROR_WORKBENCH_PLAN_INVALID", str(exc), status_code=422) from exc

        gate = analyze_task(
            req.user_request,
            inputs_available=req.inputs_available,
            approval_state="NOT_REQUESTED",
        )
        upsert_payload("execution_gates", "task_id", gate, cfg.sqlite_path)

        evidence_status = {
            item: {
                "state": (
                    "PASS"
                    if item == "source_commit" and claimed_source_head is not None
                    else "OPEN"
                ),
                "evidence_ref": (
                    observed_source_head.lower()
                    if item == "source_commit" and claimed_source_head is not None and observed_source_head
                    else None
                ),
            }
            for item in compiled["missing_evidence"]
        }
        missing_certification_evidence = [
            item for item, row in evidence_status.items() if row["state"] != "PASS"
        ]
        return {
            "status": "WORKBENCH_PLAN_READY",
            "authority": {
                "planning_compiler": "development_workbench",
                "execution_gate": "execution_gate",
                "run_runtime": "work_runs",
                "plan_only": True,
                "execution_authorized": False,
            },
            "source_identity": {
                "claimed_source_commit": claimed_source_head,
                "observed_source_commit": observed_source_head.lower() if observed_source_head else None,
                "status": "VERIFIED_MATCH" if claimed_source_head is not None else "NOT_CLAIMED",
            },
            "evidence_status": evidence_status,
            "missing_certification_evidence": missing_certification_evidence,
            "gate": gate,
            "workbench_plan": compiled,
            "execution_plan": {
                "profile": execution_plan.profile,
                "network": execution_plan.network,
                "hardware": execution_plan.hardware,
                "platforms": list(execution_plan.platforms),
                "lanes": list(execution_plan.lanes),
                "model_lanes": list(execution_plan.model_lanes),
                "blocked_lanes": list(execution_plan.blocked_lanes),
                "lane_status": [list(row) for row in execution_plan.lane_status],
                "catalog_status": execution_plan.catalog_status,
                "catalog_ref": execution_plan.catalog_ref,
                "state": execution_plan.state,
                "certification": execution_plan.certification,
            },
        }

    @app.post("/approve")
    def approve(req: ApprovalRequest, _auth: dict = Depends(require_auth)) -> dict:
        try:
            gate = approve_execution(req.gate, req.approved_mode)
        except ValueError as exc:
            raise api_error("ERROR_INVALID_APPROVAL_MODE", str(exc)) from exc
        upsert_payload("execution_gates", "task_id", gate, cfg.sqlite_path)
        return gate
