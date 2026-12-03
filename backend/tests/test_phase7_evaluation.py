"""Phase 7 tests: 10-scenario reproducible fault-injection & Naive baseline comparison."""

from __future__ import annotations

from incident_agent.config import Settings
from incident_agent.eval import SCENARIOS, evaluate_scenario, run_benchmark_comparison
from incident_agent.models import CollectorStatus, RemediationType

EXPECTED_TEN_SCENARIOS = {
    "oomkill-checkout",
    "db-pool-latency",
    "payment-latency-regression",
    "faulty-deployment",
    "innocent-frontend-deploy",
    "post-onset-deployment",
    "missing-logs",
    "missing-traces",
    "gemini-timeout",
    "gemini-rate-limit",
}


def test_all_ten_required_scenarios_exist():
    assert EXPECTED_TEN_SCENARIOS.issubset(set(SCENARIOS.keys()))


def test_missing_logs_and_missing_traces_do_not_fabricate_and_surface_uncertainty():
    settings = Settings(mock_mode=False, llm_provider="mock")

    logs_res = evaluate_scenario("missing-logs", settings=settings, allow_heuristic_baseline=True)
    by_src = {c.source: c for c in logs_res.report.collector_statuses}
    assert by_src["loki"].status == CollectorStatus.UNCONFIGURED
    assert not any(e.source == "loki" for e in logs_res.report.evidence)
    assert any("loki" in note.lower() for note in logs_res.report.root_cause.uncertainty_notes)

    traces_res = evaluate_scenario("missing-traces", settings=settings, allow_heuristic_baseline=True)
    by_src_tr = {c.source: c for c in traces_res.report.collector_statuses}
    assert by_src_tr["jaeger"].status == CollectorStatus.UNCONFIGURED
    assert traces_res.report.trace_summary is not None
    assert traces_res.report.trace_summary.backend_available is False
    assert traces_res.report.trace_summary.spans == []
    assert any("jaeger" in note.lower() for note in traces_res.report.root_cause.uncertainty_notes)


def test_gemini_timeout_and_rate_limit_scenarios_abstain_and_preserve_partial_evidence():
    settings = Settings(mock_mode=False, llm_provider="gemini")

    timeout_res = evaluate_scenario("gemini-timeout", settings=settings)
    assert timeout_res.provider_status == "error"
    assert timeout_res.report.provider_error_kind == "timeout"
    assert timeout_res.evidence_count >= 1
    assert timeout_res.report.root_cause.insufficient_evidence is True
    assert timeout_res.recommended_action == RemediationType.INVESTIGATE.value

    rl_res = evaluate_scenario("gemini-rate-limit", settings=settings)
    assert rl_res.provider_status == "error"
    assert rl_res.report.provider_error_kind == "rate_limit"
    assert rl_res.evidence_count >= 1
    assert rl_res.report.root_cause.insufficient_evidence is True


def test_innocent_and_post_onset_scenarios_avoid_false_attribution():
    settings = Settings(mock_mode=False, llm_provider="mock")

    inn = evaluate_scenario("innocent-frontend-deploy", settings=settings, allow_heuristic_baseline=True)
    assert inn.report.change_attribution is not None
    assert inn.report.change_attribution.suspected_change_id is None
    assert inn.report.change_attribution.innocent_deployments
    assert inn.recommended_action != RemediationType.ROLLBACK.value

    post = evaluate_scenario("post-onset-deployment", settings=settings, allow_heuristic_baseline=True)
    assert post.report.change_attribution is not None
    assert post.report.change_attribution.suspected_change_id is None
    assert post.report.change_attribution.post_onset_deployments
    assert post.recommended_action != RemediationType.ROLLBACK.value


def test_ten_scenario_benchmark_against_naive_baseline():
    settings = Settings(mock_mode=False, llm_provider="mock")
    bench = run_benchmark_comparison(settings=settings, allow_heuristic_baseline=True)

    assert len(bench.aegis_results) == 10
    assert len(bench.baseline_results) == 10
    assert bench.aegis_summary["false_change_attributions"] == 0
    assert bench.baseline_summary["false_change_attributions"] >= 2
    assert bench.aegis_summary["abstention_accuracy"] == 1.0
    assert bench.aegis_summary["avg_citation_validity"] == 1.0
    assert bench.aegis_summary["avg_test_selection_precision"] >= bench.baseline_summary["avg_test_selection_precision"]
    assert bench.aegis_summary["avg_test_execution_ms"] < bench.baseline_summary["avg_test_execution_ms"]


def test_final_acceptance_complete_workflow(monkeypatch):
    """Verify the full Investigate -> Validate -> Remediate acceptance workflow end-to-end."""
    from types import SimpleNamespace

    from incident_agent.llm.gemini import GeminiProvider
    from incident_agent.models import (
        RemediationDecisionRequest,
        RemediationExecuteRequest,
        ValidateReportRequest,
    )
    from incident_agent.remediate import (
        IsolatedDemoTarget,
        execute_remediation,
        preview_dry_run,
        record_remediation_decision,
    )
    from incident_agent.validate import run_fix_validation

    def _fake_generate(self, *, model, contents, config):
        assert "[ev_1]" in contents
        return SimpleNamespace(
            text=(
                '{"summary": "Deployment reduced SQLALCHEMY_POOL_SIZE from 20 to 5 on api.", '
                '"confidence": 0.94, '
                '"contributing_factors": ["[ev_1] p99 latency 6.4s", "[ev_4] QueuePool exhausted"], '
                '"evidence_refs": ["ev_1", "ev_4"], '
                '"alternative_hypotheses": ['
                '{"statement": "Downstream Postgres lock contention", "confidence": 0.2, '
                '"evidence_refs": ["ev_1"], "rationale": "DB span latency elevated."}'
                '], '
                '"uncertainty_notes": [], '
                '"insufficient_evidence": false, '
                '"recommended_action": "rollback", '
                '"recommendation_detail": "Revert commit a1b2c3d on api.", '
                '"risk": "Low"}'
            ),
            usage_metadata=SimpleNamespace(
                prompt_token_count=410,
                candidates_token_count=120,
                total_token_count=530,
            ),
        )

    monkeypatch.setattr(
        GeminiProvider,
        "_client",
        lambda self: SimpleNamespace(
            models=SimpleNamespace(generate_content=_fake_generate.__get__(self))
        ),
    )

    settings = Settings(
        mock_mode=False,
        llm_provider="gemini",
        gemini_api_key="AIzaAcceptanceKey12345678901234567",
    )
    eval_res = evaluate_scenario("db-pool-latency", settings=settings)
    report = eval_res.report

    # Phase 1 & 2: Live 7 collectors, temporal change attribution, grounded Gemini citations
    assert eval_res.live_collectors == 7
    assert report.provider == "gemini"
    assert report.provider_status == "ok"
    assert report.root_cause.citation_audit is not None
    assert report.root_cause.citation_audit.validity_rate == 1.0
    assert report.change_attribution is not None
    assert report.change_attribution.suspected_change_id == "gh_dep_412"
    assert report.trace_summary is not None
    assert report.trace_summary.max_db_latency_ms > 5000.0
    assert report.approved is False

    # Phase 3 & 4: Fix proposal + ML test selection + isolated pytest execution
    val = run_fix_validation(
        report,
        req=ValidateReportRequest(
            max_tests=2,
            budget_ms=1000.0,
            timeout_seconds=40.0,
            include_playwright=False,
        ),
    )
    report.validation_report = val
    assert val.status == "pass"
    assert val.passed_count >= 1
    assert val.selection.selected_tests

    # Phase 5: Remediation preview -> dry-run -> explicit approval -> allowlisted demo execution
    demo_target = IsolatedDemoTarget()
    plan = preview_dry_run(report, actor="alice-sre")
    assert plan.validation_status == "pass"
    assert "SQLALCHEMY_POOL_SIZE" in plan.config_diff
    assert plan.dry_run_preview

    record_remediation_decision(
        report,
        RemediationDecisionRequest(
            approved=True,
            approver="alice-sre",
            note="Validated rollback diff and passing sandbox tests.",
        ),
    )
    executed = execute_remediation(
        report,
        RemediationExecuteRequest(actor="alice-sre"),
        demo_target=demo_target,
    )
    assert executed.execution_status == "executed"
    assert demo_target.get_service_state("api")["healthy"] is True
    assert [a.event for a in executed.audit_records] == [
        "plan_generated",
        "dry_run_previewed",
        "approved",
        "executed",
    ]
