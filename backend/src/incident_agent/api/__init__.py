"""HTTP API routes."""

from __future__ import annotations

from functools import wraps
from threading import Lock

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import PlainTextResponse

from ..agent import run_investigation
from ..collectors import build_collectors
from ..config import get_settings
from ..eval.fault_injection import SCENARIOS, evaluate_payment_challenge, evaluate_scenario
from ..eval.payment_demo import DEGRADED_POOL_SIZE, HEALTHY_POOL_SIZE, measure_checkout
from ..models import (
    ApprovalRequest,
    EvalRunRequest,
    EvalRunResponse,
    EvalScenarioInfo,
    GitChangeSummary,
    Incident,
    InvestigateRequest,
    PaymentDemoRecovery,
    RemediationDecisionRequest,
    RemediationExecuteRequest,
    RemediationPlan,
    Report,
    ReportListResponse,
    ReportSummary,
    TestSelectionRequest,
    TestSelectionResult,
    ValidateReportRequest,
    ValidationReport,
    ValidationRetrainResponse,
)
from ..remediate import (
    RemediationGateError,
    build_or_refresh_remediation_plan,
    execute_remediation,
    get_demo_target,
    preview_dry_run,
    record_remediation_decision,
)
from ..reporting import report_to_markdown
from ..security import (
    collect_runtime_secrets,
    emit_audit_event,
    redact_value,
    require_api_auth,
)
from ..store import ReportStoreUnavailable, get_store
from ..validate import (
    TestSelectionService,
    analyze_git_changes,
    build_synthetic_training_history,
    load_persisted_test_history,
    retrain_selection_model,
    run_fix_validation,
)

router = APIRouter()
_REPORT_UPDATE_LOCKS = tuple(Lock() for _ in range(64))


def _serialize_report_update(endpoint):
    """Protect read/modify/save operations in the Workbench's single worker."""
    @wraps(endpoint)
    def locked(report_id: str, *args, **kwargs):
        with _REPORT_UPDATE_LOCKS[hash(report_id) % len(_REPORT_UPDATE_LOCKS)]:
            return endpoint(report_id, *args, **kwargs)

    return locked


@router.get("/health", tags=["system"])
def health(response: Response) -> dict:
    settings = get_settings()
    collectors = build_collectors(settings)
    store = get_store()
    try:
        store.check_database()
        status = "ok"
    except ReportStoreUnavailable:
        response.status_code = 503
        status = "degraded"
    return {
        "status": status,
        "app": settings.app_name,
        "app_env": settings.app_env,
        "auth_enabled": bool(settings.api_auth_token),
        "mock_mode": settings.mock_mode,
        "llm_provider": settings.llm_provider if settings.provider_issue() else settings.effective_provider(),
        "configured_llm_provider": settings.llm_provider,
        "provider_issue": settings.provider_issue(),
        "storage_backend": store.backend_name(),
        "storage_error": store.health_error(),
        "collectors_available": {c.name: c.available() for c in collectors},
    }


@router.post(
    "/investigate",
    response_model=Report,
    tags=["incidents"],
    dependencies=[Depends(require_api_auth)],
)
def investigate(req: InvestigateRequest) -> Report:
    """Run a full incident investigation and return a root-cause report."""
    settings = get_settings()
    incident = Incident.model_validate(redact_value(req.model_dump(), collect_runtime_secrets(settings)))
    if req.incident_timestamp is not None:
        incident.created_at = req.incident_timestamp
    report = run_investigation(incident, settings=settings)
    get_store().save(report)
    emit_audit_event(
        "investigation.completed",
        target=report.id,
        details={
            "service": incident.service,
            "mode": report.mode,
            "provider": report.provider,
            "provider_status": report.provider_status,
            "confidence": report.root_cause.confidence,
        },
        settings=settings,
    )
    return report


@router.get(
    "/reports",
    response_model=ReportListResponse,
    tags=["incidents"],
    dependencies=[Depends(require_api_auth)],
)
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


@router.get(
    "/reports/{report_id}",
    response_model=Report,
    tags=["incidents"],
    dependencies=[Depends(require_api_auth)],
)
def get_report(report_id: str) -> Report:
    report = get_store().get(report_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Report not found")
    return report


@router.get(
    "/reports/{report_id}/markdown",
    response_class=PlainTextResponse,
    tags=["incidents"],
    dependencies=[Depends(require_api_auth)],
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
    "/reports/{report_id}/approval",
    response_model=Report,
    tags=["incidents"],
    dependencies=[Depends(require_api_auth)],
)
@_serialize_report_update
def approve_report(report_id: str, req: ApprovalRequest) -> Report:
    """Human-in-the-loop gate. Nothing auto-executes; this records approval."""
    store = get_store()
    report = store.get(report_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Report not found")
    decision_req = RemediationDecisionRequest(
        approved=req.approved,
        approver=req.approver,
        note=req.note,
        acknowledge_validation_failure=req.acknowledge_validation_failure,
    )
    try:
        record_remediation_decision(report, decision_req)
    except RemediationGateError as exc:
        store.save(report)
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    store.save(report)
    return report


@router.get(
    "/eval/scenarios",
    response_model=list[EvalScenarioInfo],
    tags=["evaluation"],
    dependencies=[Depends(require_api_auth)],
)
def list_eval_scenarios() -> list[EvalScenarioInfo]:
    """List reproducible fault-injection evaluation scenarios."""
    return [
        EvalScenarioInfo(
            name=s.name,
            title=s.title,
            service=s.service,
            namespace=s.namespace,
            severity=s.severity,
            expected_actions=[a.value for a in s.expected_actions],
        )
        for s in SCENARIOS.values()
    ]


@router.post(
    "/eval/payment-demo",
    response_model=Report,
    tags=["evaluation"],
    dependencies=[Depends(require_api_auth)],
)
def start_payment_demo() -> Report:
    """Start a local checkout incident and record its failure under burst load."""
    store = get_store()
    store.check_database()
    baseline = measure_checkout(HEALTHY_POOL_SIZE)
    degraded = measure_checkout(DEGRADED_POOL_SIZE)
    settings = get_settings().model_copy(update={"llm_provider": "mock"})
    report = evaluate_payment_challenge(settings).report
    report.payment_demo_recovery = PaymentDemoRecovery(
        status="degraded", before=degraded, healthy_baseline=baseline
    )
    store.save(report)
    return report


@router.post(
    "/eval/run",
    response_model=EvalRunResponse,
    tags=["evaluation"],
    dependencies=[Depends(require_api_auth)],
)
def run_eval_scenario(req: EvalRunRequest) -> EvalRunResponse:
    """Trigger a reproducible fault-injection scenario in LIVE collector mode."""
    if req.scenario not in SCENARIOS:
        raise HTTPException(
            status_code=404,
            detail=f"Unknown scenario '{req.scenario}'. Available: {list(SCENARIOS)}",
        )
    res = evaluate_scenario(
        req.scenario,
        allow_heuristic_baseline=req.allow_heuristic_baseline,
    )
    get_store().save(res.report)
    return EvalRunResponse(
        scenario=res.scenario,
        mode=res.mode,
        provider=res.provider,
        provider_status=res.provider_status,
        provider_error=res.provider_error,
        duration_ms=res.duration_ms,
        live_collectors=res.live_collectors,
        total_collectors=res.total_collectors,
        evidence_count=res.evidence_count,
        anomalous_count=res.anomalous_count,
        valid_citations=res.valid_citations,
        unverified_citations=res.unverified_citations,
        citation_precision=res.citation_precision,
        recommended_action=res.recommended_action,
        expected_actions=res.expected_actions,
        action_matched=res.action_matched,
        human_gate_preserved=res.human_gate_preserved,
        report=res.report,
    )


@router.post(
    "/eval/benchmark",
    tags=["evaluation"],
    dependencies=[Depends(require_api_auth)],
)
def run_eval_benchmark(
    allow_heuristic_baseline: bool = Query(True),
) -> dict:
    """Run all 10 scenarios comparing AEGIS against Naive Single-Prompt LLM Triage."""
    from dataclasses import asdict

    from ..eval.benchmark import run_benchmark_comparison

    settings = get_settings()
    if allow_heuristic_baseline:
        settings = settings.model_copy(update={"llm_provider": "mock"})
    bench = run_benchmark_comparison(
        settings=settings,
        allow_heuristic_baseline=allow_heuristic_baseline,
    )
    return asdict(bench)


@router.post(
    "/validate/select",
    response_model=TestSelectionResult,
    tags=["validate"],
    dependencies=[Depends(require_api_auth)],
)
def select_regression_tests(
    req: TestSelectionRequest,
    use_benchmark_history: bool = Query(
        False,
        description="Optional demo/eval flag to load historical CI records; otherwise uses empty history and deterministic fallback.",
    ),
    include_baseline_eval: bool = Query(False),
) -> TestSelectionResult:
    """Select and prioritize regression tests with explainable ML or deterministic fallback."""
    settings = get_settings()
    if settings.aegis_ml_enabled or req.selection_strategy:
        from ..validate.integrated import select
        return select(req, settings)
    persisted = load_persisted_test_history(
        history_path=settings.test_history_path,
        junit_dir=settings.junit_reports_dir,
    )
    synthetic = build_synthetic_training_history() if use_benchmark_history else []
    history = [*persisted, *synthetic]
    service = TestSelectionService(
        historical_records=history,
        model_path=settings.test_model_path,
    )
    return service.select_tests(req, include_baseline_eval=include_baseline_eval)


@router.get(
    "/validate/git-diff",
    response_model=GitChangeSummary,
    tags=["validate"],
    dependencies=[Depends(require_api_auth)],
)
def inspect_validate_git_diff(
    base_ref: str = Query("HEAD~1"),
) -> GitChangeSummary:
    """Inspect modified files and commit history used to seed Aegis Validate."""
    return analyze_git_changes(base_ref=base_ref)


@router.post(
    "/validate/retrain",
    response_model=ValidationRetrainResponse,
    tags=["validate"],
    dependencies=[Depends(require_api_auth)],
)
def retrain_validate_model(
    use_benchmark_history: bool = Query(False),
) -> ValidationRetrainResponse:
    """Retrain the ML test selector from accumulated test execution history & export Joblib model."""
    settings = get_settings()
    return retrain_selection_model(
        history_path=settings.test_history_path,
        junit_dir=settings.junit_reports_dir,
        model_path=settings.test_model_path,
        use_benchmark_history=use_benchmark_history,
    )


@router.post(
    "/reports/{report_id}/validate",
    response_model=ValidationReport,
    tags=["validate"],
    dependencies=[Depends(require_api_auth)],
)
@_serialize_report_update
def validate_report_fix(
    report_id: str,
    req: ValidateReportRequest | None = None,
) -> ValidationReport:
    """Run Aegis Validate (fix proposal + ML test selection + isolated execution) for a report."""
    settings = get_settings()
    store = get_store()
    report = store.get(report_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Report not found")

    from ..validate.pipeline import StalePlan
    try:
        validation = run_fix_validation(report, req=req, settings=settings)
    except StalePlan as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if report.validation_report:
        report.validation_history = [*report.validation_history[-9:], report.validation_report]
    report.validation_report = validation
    if report.remediation_plan is not None:
        build_or_refresh_remediation_plan(report)
    report.timeline.append(
        f"→ validate ({validation.status}): {validation.passed_count} passed, "
        f"{validation.failed_count} failed, {validation.incomplete_count} incomplete"
    )
    store.save(report)
    emit_audit_event(
        "validate.executed",
        target=report_id,
        details={
            "validation_id": validation.validation_id,
            "status": validation.status,
            "passed": validation.passed_count,
            "failed": validation.failed_count,
        },
        settings=settings,
    )
    return validation


@router.get(
    "/reports/{report_id}/validation",
    response_model=ValidationReport,
    tags=["validate"],
    dependencies=[Depends(require_api_auth)],
)
def get_report_validation(report_id: str) -> ValidationReport:
    """Fetch the latest Aegis Validate result for a report."""
    report = get_store().get(report_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Report not found")
    if report.validation_report is None:
        raise HTTPException(status_code=404, detail="Validation has not been run for this report")
    return report.validation_report


@router.get(
    "/reports/{report_id}/remediation",
    response_model=RemediationPlan,
    tags=["remediate"],
    dependencies=[Depends(require_api_auth)],
)
@_serialize_report_update
def get_remediation_plan(report_id: str) -> RemediationPlan:
    """Build or retrieve the structured remediation plan, config diff, and validation status."""
    store = get_store()
    report = store.get(report_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Report not found")
    plan = build_or_refresh_remediation_plan(report)
    store.save(report)
    return plan


@router.post(
    "/reports/{report_id}/remediation/dry-run",
    response_model=RemediationPlan,
    tags=["remediate"],
    dependencies=[Depends(require_api_auth)],
)
@_serialize_report_update
def dry_run_remediation(
    report_id: str,
    actor: str = Query("sre-operator"),
) -> RemediationPlan:
    """Preview dry-run remediation steps without mutating any state."""
    store = get_store()
    report = store.get(report_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Report not found")
    plan = preview_dry_run(report, actor=actor)
    store.save(report)
    return plan


@router.post(
    "/reports/{report_id}/remediation/decision",
    response_model=RemediationPlan,
    tags=["remediate"],
    dependencies=[Depends(require_api_auth)],
)
@_serialize_report_update
def decide_remediation(
    report_id: str,
    req: RemediationDecisionRequest,
) -> RemediationPlan:
    """Record explicit human approval or rejection with operator identity and timestamp."""
    store = get_store()
    report = store.get(report_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Report not found")
    try:
        plan = record_remediation_decision(report, req)
    except RemediationGateError as exc:
        store.save(report)
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    store.save(report)
    return plan


@router.post(
    "/reports/{report_id}/remediation/execute",
    response_model=RemediationPlan,
    tags=["remediate"],
    dependencies=[Depends(require_api_auth)],
)
@_serialize_report_update
def execute_report_remediation(
    report_id: str,
    req: RemediationExecuteRequest,
) -> RemediationPlan:
    """Execute an approved, allowlisted remediation in the isolated demo environment."""
    store = get_store()
    report = store.get(report_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Report not found")
    settings = get_settings()
    try:
        plan = execute_remediation(
            report,
            req,
            demo_target=get_demo_target(settings.remediation_state_path),
        )
    except RemediationGateError as exc:
        store.save(report)
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    store.save(report)
    return plan


@router.get("/validate/model", tags=["validate"], dependencies=[Depends(require_api_auth)])
def validate_model_health():
    from ..validate.integrated import health
    return health(get_settings())


@router.post("/reports/{report_id}/validate/preview", response_model=TestSelectionResult,
             tags=["validate"], dependencies=[Depends(require_api_auth)])
def preview_validation(report_id: str, req: ValidateReportRequest):
    from ..validate.pipeline import prepare_validation
    report = get_store().get(report_id)
    if not report:
        raise HTTPException(404, "Report not found")
    return prepare_validation(report, req, preview=True)[0]


@router.get("/reports/{report_id}/validation/history", response_model=list[ValidationReport],
            tags=["validate"], dependencies=[Depends(require_api_auth)])
def validation_history(report_id: str):
    report = get_store().get(report_id)
    if not report:
        raise HTTPException(404, "Report not found")
    return ([report.validation_report] if report.validation_report else []) + list(reversed(report.validation_history))
