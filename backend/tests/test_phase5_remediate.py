"""Phase 5 tests: human-controlled remediation plans, diffs, dry-run, gating, and audit trail."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import incident_agent.store as store_module
from incident_agent.main import create_app
from incident_agent.models import (
    RemediationDecisionRequest,
    RemediationExecuteRequest,
    TestCaseResult,
    TestSelectionResult,
    ValidationReport,
)
from incident_agent.remediate import (
    IsolatedDemoTarget,
    RemediationGateError,
    build_or_refresh_remediation_plan,
    execute_remediation,
    preview_dry_run,
    record_remediation_decision,
)
from incident_agent.validate import generate_proposed_fix


@pytest.fixture(autouse=True)
def _reset_store():
    store_module._store = None
    yield
    store_module._store = None


def test_pending_and_rejected_remediations_never_execute():
    client = TestClient(create_app())
    created = client.post(
        "/investigate",
        json={"title": "API latency spike", "service": "api", "namespace": "production"},
    ).json()
    rid = created["id"]

    # Plan initialized as pending / not_executed
    plan_resp = client.get(f"/reports/{rid}/remediation")
    assert plan_resp.status_code == 200
    plan = plan_resp.json()
    assert plan["approval_status"] == "pending"
    assert plan["execution_status"] == "not_executed"
    assert "SQLALCHEMY_POOL_SIZE" in plan["config_diff"]

    # Dry-run preview works without execution
    dry_resp = client.post(f"/reports/{rid}/remediation/dry-run?actor=alice")
    assert dry_resp.status_code == 200
    assert dry_resp.json()["execution_status"] == "dry_run_only"
    assert dry_resp.json()["dry_run_preview"]

    # Execution while pending MUST be blocked (409)
    blocked_pending = client.post(
        f"/reports/{rid}/remediation/execute",
        json={"actor": "alice"},
    )
    assert blocked_pending.status_code == 409

    # Reject explicitly
    rej_resp = client.post(
        f"/reports/{rid}/remediation/decision",
        json={"approved": False, "approver": "alice", "note": "Need manual DB check"},
    )
    assert rej_resp.status_code == 200
    assert rej_resp.json()["approval_status"] == "rejected"
    assert rej_resp.json()["approved_by"] == "alice"

    # Execution after rejection MUST never execute (409 + audit record persisted)
    blocked_rej = client.post(
        f"/reports/{rid}/remediation/execute",
        json={"actor": "alice"},
    )
    assert blocked_rej.status_code == 409
    after_plan = client.get(f"/reports/{rid}/remediation").json()
    assert after_plan["execution_status"] == "blocked_rejected"
    assert any(a["event"] == "execution_blocked" for a in after_plan["audit_records"])


def test_failed_validation_is_displayed_and_blocks_unacknowledged_approval(sample_incident):
    from incident_agent.agent import run_investigation
    from incident_agent.config import Settings

    report = run_investigation(sample_incident, Settings(mock_mode=True, llm_provider="mock"), use_langgraph=False)
    fix = generate_proposed_fix(report)
    report.validation_report = ValidationReport(
        report_id=report.id,
        proposed_fix=fix,
        affected_services=["api"],
        selection=TestSelectionResult(),
        test_results=[
            TestCaseResult(
                test_id="backend/tests/test_store.py::test_pool",
                runner="pytest",
                status="failed",
                duration_ms=10.0,
                failure_detail="AssertionError: pool limit failed",
            )
        ],
        status="fail",
        passed_count=0,
        failed_count=1,
        summary="Validation FAIL",
    )

    plan = build_or_refresh_remediation_plan(report)
    assert plan.validation_status == "fail"
    assert plan.validation_warning is not None
    assert "FAILED" in plan.validation_warning

    with pytest.raises(RemediationGateError):
        record_remediation_decision(
            report,
            RemediationDecisionRequest(approved=True, approver="bob", acknowledge_validation_failure=False),
        )
    # Even explicit override acknowledgement cannot bypass failed validation.
    with pytest.raises(RemediationGateError):
        record_remediation_decision(
            report,
            RemediationDecisionRequest(approved=True, approver="bob", acknowledge_validation_failure=True),
        )

    # Incomplete and missing validation must also reject approval.
    report.validation_report.status = "incomplete"
    with pytest.raises(RemediationGateError):
        record_remediation_decision(report, RemediationDecisionRequest(approved=True, approver="bob"))

    report.validation_report = None
    with pytest.raises(RemediationGateError):
        record_remediation_decision(report, RemediationDecisionRequest(approved=True, approver="bob"))


def _passing_validation(report):
    fix = generate_proposed_fix(report)
    return ValidationReport(
        report_id=report.id,
        proposed_fix=fix,
        affected_services=[report.incident.service or "api"],
        selection=TestSelectionResult(),
        test_results=[
            TestCaseResult(
                test_id="backend/tests/test_store.py::test_pool",
                runner="pytest",
                status="passed",
                duration_ms=10.0,
            )
        ],
        status="pass",
        passed_count=1,
        failed_count=0,
        summary="Validation PASS",
    )


def test_approved_allowlisted_remediation_executes_in_isolated_demo_with_audit(sample_incident):
    from incident_agent.agent import run_investigation
    from incident_agent.config import Settings

    report = run_investigation(sample_incident, Settings(mock_mode=True, llm_provider="mock"), use_langgraph=False)
    report.validation_report = _passing_validation(report)
    demo_target = IsolatedDemoTarget()
    assert demo_target.get_service_state("api")["healthy"] is False

    preview_dry_run(report, actor="sre-oncall")
    record_remediation_decision(
        report,
        RemediationDecisionRequest(
            approved=True,
            approver="sre-oncall",
            note="Validated rollback diff; proceeding in demo env",
        ),
    )
    executed = execute_remediation(
        report,
        RemediationExecuteRequest(actor="sre-oncall"),
        demo_target=demo_target,
    )
    assert executed.approval_status == "approved"
    assert executed.approved_by == "sre-oncall"
    assert executed.approved_at is not None
    assert executed.execution_status == "executed"
    assert executed.executed_at is not None
    assert demo_target.get_service_state("api")["healthy"] is True
    assert demo_target.get_service_state("api")["SQLALCHEMY_POOL_SIZE"] == 20
    events = [a.event for a in executed.audit_records]
    assert events == ["plan_generated", "dry_run_previewed", "approved", "executed"]

    # Duplicate execution returns idempotently without re-applying or adding audit rows.
    duplicate = execute_remediation(
        report,
        RemediationExecuteRequest(actor="sre-oncall"),
        demo_target=demo_target,
    )
    assert duplicate.executed_at == executed.executed_at
    assert [a.event for a in duplicate.audit_records] == events


def test_isolated_demo_target_persists_state_when_path_configured(tmp_path, sample_incident):
    from incident_agent.agent import run_investigation
    from incident_agent.config import Settings
    from incident_agent.remediate import get_demo_target

    state_file = tmp_path / "demo_state.json"
    report = run_investigation(sample_incident, Settings(mock_mode=True, llm_provider="mock"), use_langgraph=False)
    report.validation_report = _passing_validation(report)
    target1 = get_demo_target(state_file)
    preview_dry_run(report, actor="alice")
    record_remediation_decision(report, RemediationDecisionRequest(approved=True, approver="alice"))
    execute_remediation(report, RemediationExecuteRequest(actor="alice"), demo_target=target1)

    reloaded = IsolatedDemoTarget(state_path=state_file)
    assert reloaded.get_service_state("api")["healthy"] is True
    assert reloaded.get_service_state("api")["SQLALCHEMY_POOL_SIZE"] == 20
