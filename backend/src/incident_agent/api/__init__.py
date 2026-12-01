"""HTTP API routes."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import PlainTextResponse

from ..agent import run_investigation
from ..collectors import build_collectors
from ..config import get_settings
from ..models import (
    ApprovalRequest,
    Incident,
    InvestigateRequest,
    Report,
    ReportListResponse,
    ReportSummary,
)
from ..reporting import report_to_markdown
from ..store import get_store

router = APIRouter()


@router.get("/health", tags=["system"])
def health() -> dict:
    settings = get_settings()
    collectors = build_collectors(settings)
    store = get_store()
    return {
        "status": "ok",
        "app": settings.app_name,
        "mock_mode": settings.mock_mode,
        "llm_provider": settings.effective_provider(),
        "configured_llm_provider": settings.llm_provider,
        "provider_issue": settings.provider_issue(),
        "storage_backend": store.backend_name(),
        "storage_error": store.storage_error,
        "collectors_available": {c.name: c.available() for c in collectors},
    }


@router.post("/investigate", response_model=Report, tags=["incidents"])
def investigate(req: InvestigateRequest) -> Report:
    """Run a full incident investigation and return a root-cause report."""
    incident = Incident(
        title=req.title,
        description=req.description,
        severity=req.severity,
        service=req.service,
        namespace=req.namespace,
        labels=req.labels,
    )
    report = run_investigation(incident)
    get_store().save(report)
    return report


@router.get("/reports", response_model=ReportListResponse, tags=["incidents"])
def list_reports(
    limit: int = Query(20, ge=1, le=100, description="Max reports to return"),
    offset: int = Query(0, ge=0, description="Number of reports to skip"),
) -> ReportListResponse:
    """List previously generated reports, newest first, paginated."""
    reports, total = get_store().list_reports(limit=limit, offset=offset)
    return ReportListResponse(
        total=total,
        limit=limit,
        offset=offset,
        items=[ReportSummary.from_report(r) for r in reports],
    )


@router.get("/reports/{report_id}", response_model=Report, tags=["incidents"])
def get_report(report_id: str) -> Report:
    report = get_store().get(report_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Report not found")
    return report


@router.get(
    "/reports/{report_id}/markdown",
    response_class=PlainTextResponse,
    tags=["incidents"],
)
def get_report_markdown(report_id: str) -> PlainTextResponse:
    """Return a stored report rendered as Markdown."""
    report = get_store().get(report_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Report not found")
    return PlainTextResponse(
        content=report_to_markdown(report),
        media_type="text/markdown; charset=utf-8",
    )


@router.post(
    "/reports/{report_id}/approval", response_model=Report, tags=["incidents"]
)
def approve_report(report_id: str, req: ApprovalRequest) -> Report:
    """Human-in-the-loop gate. Nothing auto-executes; this records approval."""
    store = get_store()
    report = store.get(report_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Report not found")
    report.approved = req.approved
    if req.note:
        report.timeline.append(
            f"→ human {'approved' if req.approved else 'rejected'}: {req.note}"
        )
    else:
        report.timeline.append(
            f"→ human {'approved' if req.approved else 'rejected'} the recommendation"
        )
    store.save(report)
    return report
