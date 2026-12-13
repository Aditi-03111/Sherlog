"""Phase 3 tests: Aegis Validate ML test selection, explanations, fallback, and baseline eval."""

from __future__ import annotations

from fastapi.testclient import TestClient

from incident_agent.main import create_app
from incident_agent.models import TestSelectionRequest
from incident_agent.validate import (
    TestSelectionService,
    build_synthetic_training_history,
    parse_junit_history,
)


def test_insufficient_history_uses_explicit_deterministic_fallback():
    service = TestSelectionService(historical_records=[], min_training_samples=12)
    req = TestSelectionRequest(
        changed_files=["services/checkout/db.py"],
        affected_services=["checkout"],
    )
    res = service.select_tests(req)
    assert res.selection_mode == "deterministic_fallback"
    assert res.fallback_reason is not None
    assert "insufficient" in res.fallback_reason.lower()
    assert res.selected_tests
    top = res.selected_tests[0]
    assert top.reasons
    assert "checkout" in " ".join(top.services + top.reasons).lower()
    # Playwright must NOT be selected for backend DB change
    assert all(t.runner != "playwright" for t in res.selected_tests)


def test_sklearn_ml_selection_ranks_relevant_tests_with_explanations():
    history = build_synthetic_training_history()
    service = TestSelectionService(historical_records=history, min_training_samples=12)
    req = TestSelectionRequest(
        changed_files=["backend/src/incident_agent/llm/gemini.py"],
        changed_components=["llm"],
        affected_services=["gemini"],
        previous_failures=["backend/tests/test_llm.py"],
    )
    res = service.select_tests(req, include_baseline_eval=True)
    assert res.selection_mode == "sklearn_logistic"
    assert res.fallback_reason is None
    assert res.selected_tests
    selected_ids = [t.test_id for t in res.selected_tests]
    assert "backend/tests/test_llm.py" in selected_ids
    llm_entry = next(t for t in res.selected_tests if t.test_id == "backend/tests/test_llm.py")
    assert llm_entry.reasons
    assert llm_entry.feature_contributions
    assert res.baseline_comparison is not None
    assert res.baseline_comparison.ml_active is True
    assert res.baseline_comparison.sample_count == len(history)


def test_playwright_selected_only_when_ui_files_or_frontend_affected():
    history = build_synthetic_training_history()
    service = TestSelectionService(historical_records=history, min_training_samples=12)

    backend_res = service.select_tests(
        TestSelectionRequest(
            changed_files=["backend/src/incident_agent/store.py"],
            affected_services=["postgres"],
        )
    )
    assert all(t.runner != "playwright" for t in backend_res.selected_tests)

    ui_res = service.select_tests(
        TestSelectionRequest(
            changed_files=["frontend/app.js"],
            affected_services=["frontend"],
        )
    )
    assert any(t.runner == "playwright" for t in ui_res.selected_tests)


def test_high_risk_change_triggers_broad_regression_coverage():
    service = TestSelectionService(historical_records=[])
    res = service.select_tests(
        TestSelectionRequest(
            changed_files=["pyproject.toml"],
            affected_services=["api"],
            include_playwright=False,
        )
    )
    assert res.high_risk_change is True
    assert len(res.selected_tests) >= 9


def test_junit_history_parser_reads_outcomes_without_synthesizing_labels(tmp_path):
    xml = tmp_path / "junit.xml"
    xml.write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<testsuite tests="3">
  <testcase classname="tests.test_store" name="test_pool" time="0.125"/>
  <testcase classname="tests.test_api" name="test_latency" time="0.450">
    <failure message="assertion failed">trace</failure>
  </testcase>
  <testcase classname="tests.test_ui" name="test_skip">
    <skipped message="skipped"/>
  </testcase>
</testsuite>""",
        encoding="utf-8",
    )
    records = parse_junit_history(
        xml,
        commit_sha="abc1234",
        changed_files=["backend/src/incident_agent/store.py"],
        affected_services=["api"],
    )
    assert len(records) == 3
    assert records[0].outcome == "passed" and records[0].duration_ms == 125.0
    assert records[1].outcome == "failed" and records[1].duration_ms == 450.0
    assert records[2].outcome == "skipped" and records[2].duration_ms is None


def test_validate_select_api_endpoint():
    client = TestClient(create_app())
    resp = client.post(
        "/validate/select?use_benchmark_history=true&include_baseline_eval=true",
        json={
            "changed_files": ["backend/src/incident_agent/collectors/jaeger.py"],
            "affected_services": ["jaeger", "api"],
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["selection_mode"] == "sklearn_logistic"
    assert body["selected_tests"]
    assert body["baseline_comparison"]["ml_active"] is True


def test_persisted_validation_history_and_junit_dir_feed_ml_selector(tmp_path):
    from incident_agent.models import (
        Incident,
        ProposedFix,
        Report,
        RootCause,
        Severity,
        TestCaseResult,
        ValidationReport,
    )
    from incident_agent.validate import append_validation_history, load_persisted_test_history

    junit_dir = tmp_path / "junit"
    junit_dir.mkdir()
    junit_xml = junit_dir / "ci.xml"
    lines = ['<?xml version="1.0" encoding="utf-8"?><testsuite tests="10">']
    for i in range(10):
        fail_block = "<failure>err</failure>" if i % 3 == 0 else ""
        lines.append(
            f'<testcase classname="backend.tests.test_collectors" name="test_{i}" time="0.2">{fail_block}</testcase>'
        )
    lines.append("</testsuite>")
    junit_xml.write_text("\n".join(lines), encoding="utf-8")

    history_file = tmp_path / "validation_history.json"
    report = Report(
        incident=Incident(title="Orders 503", service="orders", severity=Severity.HIGH),
        root_cause=RootCause(summary="Orders regression"),
    )
    vr = ValidationReport(
        report_id=report.id,
        proposed_fix=ProposedFix(
            target_service="orders",
            title="Rollback orders",
            summary="Rollback",
            changed_files=["services/orders/config.yaml"],
        ),
        affected_services=["orders"],
        selection=TestSelectionService(historical_records=[]).select_tests(
            TestSelectionRequest(affected_services=["orders"], max_tests=2)
        ),
        test_results=[
            TestCaseResult(test_id="backend/tests/test_collectors.py", runner="pytest", status="failed", duration_ms=320.0),
            TestCaseResult(test_id="backend/tests/test_agent.py", runner="pytest", status="passed", duration_ms=190.0),
        ],
        status="fail",
        passed_count=1,
        failed_count=1,
    )
    append_validation_history(history_file, report, vr)

    combined = load_persisted_test_history(history_path=history_file, junit_dir=junit_dir)
    assert len(combined) == 12

    service = TestSelectionService(historical_records=combined, min_training_samples=12)
    sel = service.select_tests(
        TestSelectionRequest(
            changed_files=["services/orders/config.yaml"],
            affected_services=["orders"],
            max_tests=3,
        )
    )
    assert sel.selection_mode == "sklearn_logistic"
    selected_ids = [t.test_id for t in sel.selected_tests]
    assert "backend/tests/test_collectors.py" in selected_ids


def test_joblib_model_persistence_retrain_and_incident_aware_selection(tmp_path):
    from incident_agent.models import Severity
    from incident_agent.validate import analyze_git_changes, retrain_selection_model

    model_file = tmp_path / "selector.joblib"
    history = build_synthetic_training_history()
    svc = TestSelectionService(historical_records=history, min_training_samples=12)
    saved_path = svc.save_model(model_file)
    assert saved_path.is_file()

    # Load saved joblib pipeline without passing training records
    reloaded = TestSelectionService(historical_records=[], model_path=saved_path)
    assert reloaded._pipeline is not None

    req = TestSelectionRequest(
        changed_files=["services/api/handler.py"],
        affected_services=["api"],
        dependent_services=["jaeger"],
        root_cause_keywords=["trace", "jaeger", "latency"],
        incident_severity=Severity.CRITICAL,
        incident_report_id="rpt_inc_1",
        code_change_metadata={"change_magnitude": 140},
    )
    res = reloaded.select_tests(req)
    assert res.selection_mode == "sklearn_logistic"
    assert res.selected_tests
    assert any(
        "downstream dependent service" in r or "aegis investigate root-cause hypothesis" in r.lower()
        for t in res.selected_tests
        for r in t.reasons
    )

    retrain_out = retrain_selection_model(
        model_path=tmp_path / "retrained.joblib",
        use_benchmark_history=True,
    )
    assert retrain_out.ml_active is True
    assert retrain_out.model_path is not None
    assert retrain_out.sample_count >= 12
    assert retrain_out.baseline_comparison is not None

    # Local Git diff analyzer reads actual repo commits/diffs safely
    git_summary = analyze_git_changes(base_ref="HEAD~1", include_working_tree=False)
    assert git_summary.head_sha
    assert git_summary.recent_commits

    client = TestClient(create_app())
    r_git = client.get("/validate/git-diff?base_ref=HEAD~1")
    assert r_git.status_code == 200
    assert r_git.json()["head_sha"]
    r_ret = client.post("/validate/retrain?use_benchmark_history=true")
    assert r_ret.status_code == 200
    assert r_ret.json()["ml_active"] is True


def test_ml_selection_decouples_duration_bias_and_covers_demo_services():
    history = build_synthetic_training_history()
    svc = TestSelectionService(historical_records=history, min_training_samples=12)
    assert svc._pipeline is not None
    assert svc._feature_coefs[-1] == 0.0

    comp = svc.evaluate_against_baseline(history)
    assert comp.ml_active is True
    assert comp.ml_recall == 1.0
    assert comp.ml_f1 >= comp.baseline_f1

    pay_res = svc.select_tests(
        TestSelectionRequest(
            changed_files=["services/payment-service/config.py"],
            affected_services=["payment-service"],
            max_tests=3,
            include_playwright=False,
        )
    )
    assert "backend/tests/test_store.py" in [t.test_id for t in pay_res.selected_tests]

    orders_res = svc.select_tests(
        TestSelectionRequest(
            changed_files=["services/orders/config.yaml"],
            affected_services=["orders"],
            max_tests=2,
            include_playwright=False,
        )
    )
    assert any(
        t.test_id in ("backend/tests/test_collectors.py", "backend/tests/test_agent.py")
        for t in orders_res.selected_tests
    )
