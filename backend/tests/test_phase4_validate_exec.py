"""Phase 4 tests: isolated regression test execution (pytest + Playwright) and fix validation."""

from __future__ import annotations

import subprocess

from fastapi.testclient import TestClient

from incident_agent.agent import run_investigation
from incident_agent.config import Settings
from incident_agent.main import create_app
from incident_agent.models import (
    SelectedTest,
    ValidateReportRequest,
)
from incident_agent.validate import (
    IsolatedTestRunner,
    generate_proposed_fix,
    run_fix_validation,
)


def test_isolated_runner_rejects_arbitrary_commands_and_traversal():
    runner = IsolatedTestRunner()
    bad_targets = [
        SelectedTest(
            test_id="evil1",
            runner="pytest",
            target="backend/tests/test_store.py; rm -rf /",
            relevance_score=0.9,
        ),
        SelectedTest(
            test_id="evil2",
            runner="pytest",
            target="../../etc/passwd",
            relevance_score=0.9,
        ),
        SelectedTest(
            test_id="evil3",
            runner="playwright",
            target="arbitrary_script.py",
            relevance_score=0.9,
        ),
    ]
    results, meta = runner.execute_selected(bad_targets)
    assert len(results) == 3
    assert all(r.status == "rejected" for r in results)
    assert meta["production_env_stripped"] is True
    assert meta["mock_mode_forced"] is True


def test_isolated_runner_executes_real_pytest_in_sandbox(monkeypatch):
    # Ensure production secrets in parent process are stripped from child sandbox env
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaDoNotLeakIntoSandbox1234567890")
    runner = IsolatedTestRunner(timeout_seconds=45.0)
    target = SelectedTest(
        test_id="backend/tests/test_reporting.py",
        runner="pytest",
        target="backend/tests/test_reporting.py",
        relevance_score=0.95,
    )
    results, _ = runner.execute_selected([target])
    assert len(results) >= 2
    assert all(r.status == "passed" for r in results)
    assert all(r.duration_ms >= 0.0 for r in results)


def test_isolated_runner_handles_timeout_cleanly(monkeypatch):
    def _timeout_run(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="pytest", timeout=2.0)

    monkeypatch.setattr("incident_agent.validate.runner.subprocess.run", _timeout_run)
    runner = IsolatedTestRunner(timeout_seconds=2.0)
    target = SelectedTest(
        test_id="backend/tests/test_reporting.py",
        runner="pytest",
        target="backend/tests/test_reporting.py",
        relevance_score=0.9,
    )
    results, _ = runner.execute_selected([target])
    assert len(results) == 1
    assert results[0].status == "timeout"
    assert "timeout" in (results[0].failure_detail or "").lower()


def test_isolated_runner_runs_playwright_workbench_smoke():
    runner = IsolatedTestRunner(timeout_seconds=45.0)
    target = SelectedTest(
        test_id="playwright::workbench-ui",
        runner="playwright",
        target="workbench_smoke",
        relevance_score=0.9,
    )
    results, _ = runner.execute_selected([target])
    assert len(results) == 1
    assert results[0].status in ("passed", "incomplete")
    if results[0].status == "incomplete":
        assert results[0].failure_detail


def test_end_to_end_fix_validation_connects_investigate_and_validate(sample_incident):
    settings = Settings(mock_mode=True, llm_provider="mock")
    report = run_investigation(sample_incident, settings, use_langgraph=False)

    fix = generate_proposed_fix(report)
    assert fix.target_service == "api"
    assert fix.config_diff
    assert "SQLALCHEMY_POOL_SIZE" in fix.config_diff

    val_report = run_fix_validation(
        report,
        req=ValidateReportRequest(
            max_tests=2,
            budget_ms=1000.0,
            timeout_seconds=40.0,
            include_playwright=False,
        ),
    )
    assert val_report.report_id == report.id
    assert val_report.status == "pass"
    assert val_report.passed_count >= 1
    assert val_report.failed_count == 0
    assert "do not automatically prove" in val_report.disclaimer.lower()


def test_validate_report_endpoints_persist_validation_result():
    client = TestClient(create_app())
    created = client.post(
        "/investigate",
        json={"title": "API latency spike", "service": "api", "namespace": "production"},
    ).json()
    rid = created["id"]

    resp = client.post(
        f"/reports/{rid}/validate",
        json={"max_tests": 2, "budget_ms": 1000.0, "include_playwright": False},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "pass"
    assert body["passed_count"] >= 1

    fetched = client.get(f"/reports/{rid}/validation")
    assert fetched.status_code == 200
    assert fetched.json()["validation_id"] == body["validation_id"]


def test_validation_reports_fail_and_incomplete_statuses_honestly(sample_incident):
    from incident_agent.models import TestCaseResult

    settings = Settings(mock_mode=True, llm_provider="mock")
    report = run_investigation(sample_incident, settings, use_langgraph=False)

    class _FailingRunner(IsolatedTestRunner):
        def execute_selected(self, selected_tests):
            return (
                [
                    TestCaseResult(
                        test_id=selected_tests[0].test_id,
                        runner="pytest",
                        status="failed",
                        duration_ms=12.0,
                        failure_detail="AssertionError: pool size still 5",
                    )
                ],
                {"sandbox_mode": "isolated_temp_subprocess"},
            )

    fail_res = run_fix_validation(report, runner=_FailingRunner())
    assert fail_res.status == "fail"
    assert fail_res.failed_count == 1

    class _IncompleteRunner(IsolatedTestRunner):
        def execute_selected(self, selected_tests):
            return (
                [
                    TestCaseResult(
                        test_id=selected_tests[0].test_id,
                        runner="playwright",
                        status="incomplete",
                        duration_ms=5.0,
                        failure_detail="Browser binary missing",
                    )
                ],
                {"sandbox_mode": "isolated_temp_subprocess"},
            )

    inc_res = run_fix_validation(report, runner=_IncompleteRunner())
    assert inc_res.status == "incomplete"
    assert inc_res.incomplete_count == 1
