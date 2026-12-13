"""Phase 4 tests: isolated regression test execution (pytest + Playwright) and fix validation."""

from __future__ import annotations

import subprocess

from fastapi.testclient import TestClient

from incident_agent.agent import run_investigation
from incident_agent.config import Settings
from incident_agent.main import create_app
from incident_agent.models import (
    CandidateTest,
    SelectedTest,
    TestCaseResult,
    ValidateReportRequest,
)
from incident_agent.validate import (
    IsolatedTestRunner,
    TestSelectionService,
    generate_proposed_fix,
    run_fix_validation,
)
from incident_agent.validate.pipeline import compute_before_after_comparison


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
    assert {r.selected_test_id for r in results} == {target.test_id}


def test_comparison_does_not_treat_new_cases_or_timeouts_as_regressions():
    baseline = [
        TestCaseResult(test_id="same", status="failed"),
        TestCaseResult(test_id="interrupted", status="passed"),
    ]
    after = [
        TestCaseResult(test_id="same", status="passed"),
        TestCaseResult(test_id="interrupted", status="timeout"),
        TestCaseResult(test_id="new", status="passed"),
    ]
    comparison = compute_before_after_comparison(baseline, after, baseline_source="previous_run")
    assert comparison.matched_test_count == 1
    assert comparison.uncompared_count == 2
    assert comparison.newly_passing == ["same"]
    assert comparison.newly_failing == []


def test_runner_requires_conclusive_junit_results(monkeypatch):
    monkeypatch.setattr(
        "incident_agent.validate.runner.subprocess.run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], returncode=0),
    )
    results, _ = IsolatedTestRunner().execute_selected([SelectedTest(
        test_id="backend/tests/test_reporting.py",
        target="backend/tests/test_reporting.py",
        relevance_score=0.95,
    )])
    assert [result.status for result in results] == ["incomplete"]


def test_validate_cli_propagates_failed_execution(monkeypatch, capsys):
    from incident_agent.validate.cli import main

    monkeypatch.setattr(
        IsolatedTestRunner, "execute_selected",
        lambda self, tests: ([TestCaseResult(test_id=tests[0].test_id, status="failed")], {}),
    )
    assert main(["git-select", "--base-ref", "HEAD~1", "--max-tests", "1", "--execute"]) == 1
    assert "Workspace checks: FAIL" in capsys.readouterr().out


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


def test_before_after_fix_comparison_evidence_links_and_validate_cli(sample_incident, tmp_path):
    from incident_agent.models import TestCaseResult, ValidateReportRequest
    from incident_agent.validate.cli import main as validate_cli_main

    settings = Settings(mock_mode=True, llm_provider="mock")
    report = run_investigation(sample_incident, settings, use_langgraph=False)
    candidate = CandidateTest(
        test_id="backend/tests/test_api.py",
        target="backend/tests/test_api.py",
        services=["api"],
    )
    selector = TestSelectionService(test_catalog=[candidate])

    # First validation run simulates pre-fix failing test
    class _PreFixRunner(IsolatedTestRunner):
        def execute_selected(self, selected_tests):
            return (
                [
                    TestCaseResult(
                        test_id=selected_tests[0].test_id,
                        runner="pytest",
                        status="failed",
                        duration_ms=420.0,
                        failure_detail="Connection pool exhausted before fix",
                    )
                ],
                {"sandbox_mode": "isolated_temp_subprocess"},
            )

    before_val = run_fix_validation(report, runner=_PreFixRunner(), selection_service=selector)
    report.validation_report = before_val
    assert before_val.linked_evidence_refs == report.root_cause.evidence_refs
    assert before_val.linked_hypothesis == report.root_cause.summary

    # Second validation run simulates post-fix passing test -> automatic Before/After diff
    class _PostFixRunner(IsolatedTestRunner):
        def execute_selected(self, selected_tests):
            return (
                [
                    TestCaseResult(
                        test_id=selected_tests[0].test_id,
                        runner="pytest",
                        status="passed",
                        duration_ms=260.0,
                    )
                ],
                {"sandbox_mode": "isolated_temp_subprocess"},
            )

    after_val = run_fix_validation(
        report,
        req=ValidateReportRequest(git_base_ref="HEAD~1"),
        runner=_PostFixRunner(),
        selection_service=selector,
    )
    assert after_val.git_change_summary is not None
    assert after_val.before_after_comparison is not None
    cmp = after_val.before_after_comparison
    assert cmp.before_failed == 1 and cmp.after_passed == 1 and cmp.after_failed == 0
    assert cmp.matched_test_count == 1 and cmp.uncompared_count == 0
    assert after_val.test_results[0].test_id in cmp.newly_passing
    assert cmp.duration_delta_ms == -160.0

    # CI CLI git-select & retrain flow
    model_out = tmp_path / "ci_selector.joblib"
    rc1 = validate_cli_main(["git-select", "--base-ref", "HEAD~1", "--max-tests", "2", "--json"])
    assert rc1 == 0
    rc2 = validate_cli_main(
        ["retrain", "--use-benchmark-history", "--model-out", str(model_out), "--json"]
    )
    assert rc2 == 0
    assert model_out.is_file()
