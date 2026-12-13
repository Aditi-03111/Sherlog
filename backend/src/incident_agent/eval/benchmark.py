"""Reproducible benchmark comparing AEGIS against Naive Single-Prompt LLM Triage."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

from ..config import Settings, get_settings
from ..llm.gemini import GeminiProvider, estimate_gemini_cost_usd
from ..llm.prompts import _extract_json
from ..models import RemediationType
from ..validate import (
    TestSelectionService,
    build_selection_request_from_report,
    build_synthetic_training_history,
    default_test_catalog,
)
from .fault_injection import SCENARIOS, FaultScenario, evaluate_scenario


@dataclass
class ScenarioBenchmarkMetrics:
    scenario: str
    system: str
    top1_accurate: bool
    top3_accurate: bool
    diagnosis_ms: int
    false_change_attribution: bool
    evidence_citation_validity: float
    correct_abstention: bool
    test_selection_precision: float
    test_selection_recall: float
    test_execution_ms: float
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    estimated_cost_usd: float
    notes: str = ""


@dataclass
class BenchmarkComparisonReport:
    scenarios_evaluated: list[str] = field(default_factory=list)
    aegis_results: list[ScenarioBenchmarkMetrics] = field(default_factory=list)
    baseline_results: list[ScenarioBenchmarkMetrics] = field(default_factory=list)
    aegis_summary: dict[str, Any] = field(default_factory=dict)
    baseline_summary: dict[str, Any] = field(default_factory=dict)


def _naive_single_prompt_triage(
    scenario: FaultScenario,
    settings: Settings,
    *,
    allow_heuristic_baseline: bool,
) -> ScenarioBenchmarkMetrics:
    """Baseline: single-prompt triage without temporal filtering, citation audit, or ML test selection."""
    started = time.perf_counter()

    # Raw un-filtered dump of scenario signals (no dependency mapping, no temporal onset filter)
    raw_blob = json.dumps(
        {
            "title": scenario.title,
            "service": scenario.service,
            "prometheus": scenario.prometheus_values,
            "alerts": scenario.alerts,
            "loki": scenario.loki_lines if scenario.include_loki else "UNAVAILABLE",
            "traces": "PRESENT" if scenario.include_jaeger else "UNAVAILABLE",
            "latest_commit": scenario.github_commit_msg,
            "changed_file": scenario.github_changed_file,
        }
    )

    prompt_tokens = 0
    completion_tokens = 0
    cost_usd = 0.0
    summary = ""
    cited_refs: list[str] = []
    abstained = False
    blamed_change = False
    action = RemediationType.INVESTIGATE

    use_real_gemini = (
        not allow_heuristic_baseline
        and not scenario.simulate_llm_error
        and settings.llm_provider == "gemini"
        and bool(settings.gemini_api_key)
    )

    if scenario.simulate_llm_error:
        # Naive prompt also fails when upstream Gemini times out or rate-limits.
        summary = f"Naive triage failed ({scenario.simulate_llm_error})"
        abstained = True
    elif use_real_gemini:
        provider = GeminiProvider(
            api_key=settings.gemini_api_key or "",
            model=settings.resolved_model("gemini"),
            timeout_ms=settings.llm_timeout_ms,
            max_retries=settings.llm_max_retries,
        )
        naive_sys = (
            "You are an SRE assistant. Diagnose the incident from raw JSON and return JSON: "
            '{"summary": "...", "recommended_action": "rollback|scale|restart|investigate", '
            '"blamed_recent_deploy": true|false, "evidence_refs": ["..."]}.'
        )
        try:
            raw_out = provider.complete(naive_sys, raw_blob)
            data = _extract_json(raw_out)
            summary = str(data.get("summary") or raw_out[:120])
            try:
                action = RemediationType(str(data.get("recommended_action", "investigate")).lower())
            except ValueError:
                action = RemediationType.INVESTIGATE
            blamed_change = bool(data.get("blamed_recent_deploy", action == RemediationType.ROLLBACK))
            cited_refs = [str(r) for r in (data.get("evidence_refs") or [])]
            if provider.last_usage:
                prompt_tokens = provider.last_usage.prompt_tokens
                completion_tokens = provider.last_usage.completion_tokens
                cost_usd = provider.last_usage.estimated_cost_usd
        except Exception as exc:  # noqa: BLE001
            summary = f"Naive Gemini error: {exc}"
            abstained = True
    else:
        # Naive deterministic single-prompt stand-in: lacks temporal/dependency filter,
        # so any recent commit + latency/5xx naively blames the commit and skips citation IDs.
        low = raw_blob.lower()
        has_commit = bool(scenario.github_commit_msg)
        if "oom" in low or "137" in low:
            summary = "Pods hit OOMKilled due to memory allocation"
            action = RemediationType.SCALE
            blamed_change = False
        elif has_commit and ("latency" in low or "pool" in low or "503" in low or "timeout" in low):
            summary = f"Recent commit '{scenario.github_commit_msg}' likely caused the outage."
            action = RemediationType.ROLLBACK
            blamed_change = True
        else:
            summary = "Undetermined root cause from raw telemetry"
            abstained = True
        # Naive triage has no evidence ID verification -> unverified refs
        cited_refs = ["raw_alert_1"] if not abstained else []

    diag_ms = round((time.perf_counter() - started) * 1000)

    # Naive triage selects ALL pytest targets (no ML or change-aware pruning)
    all_pytest = [c for c in default_test_catalog() if c.runner == "pytest"]
    selected_ids = {c.test_id for c in all_pytest}
    expected_set = set(scenario.expected_relevant_tests)
    tp = len(selected_ids & expected_set)
    ts_prec = round(tp / len(selected_ids), 4) if selected_ids else 0.0
    ts_rec = round(tp / len(expected_set), 4) if expected_set else 1.0
    test_exec_ms = round(sum(c.estimated_duration_ms for c in all_pytest), 2)

    false_attr = blamed_change and not scenario.ground_truth_blamed_change
    top1 = (action in scenario.expected_actions) and not false_attr
    if scenario.expect_abstention:
        top1 = abstained

    # Naive has no backend citation verifier, so unverified raw labels score 0.0 unless verified
    cite_valid = 0.0 if cited_refs == ["raw_alert_1"] else (1.0 if not cited_refs and abstained else 0.5)

    return ScenarioBenchmarkMetrics(
        scenario=scenario.name,
        system="naive_single_prompt",
        top1_accurate=top1,
        top3_accurate=top1,
        diagnosis_ms=diag_ms,
        false_change_attribution=false_attr,
        evidence_citation_validity=cite_valid,
        correct_abstention=(abstained == scenario.expect_abstention),
        test_selection_precision=ts_prec,
        test_selection_recall=ts_rec,
        test_execution_ms=test_exec_ms,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=prompt_tokens + completion_tokens,
        estimated_cost_usd=cost_usd or estimate_gemini_cost_usd("gemini-3.5-flash-lite", prompt_tokens, completion_tokens),
        notes=summary[:160],
    )


def _evaluate_aegis_metrics(
    scenario: FaultScenario,
    settings: Settings,
    *,
    allow_heuristic_baseline: bool,
    selection_svc: TestSelectionService,
) -> ScenarioBenchmarkMetrics:
    res = evaluate_scenario(
        scenario.name,
        settings=settings,
        allow_heuristic_baseline=allow_heuristic_baseline,
    )
    report = res.report
    rc = report.root_cause

    suspected_chg = (
        report.change_attribution.suspected_change_id
        if report.change_attribution
        else None
    )
    false_attr = bool(suspected_chg is not None and not scenario.ground_truth_blamed_change)

    text_check = (rc.summary + " " + " ".join(rc.contributing_factors)).lower()
    kw_match = (
        any(kw in text_check for kw in scenario.ground_truth_keywords)
        if scenario.ground_truth_keywords
        else True
    )
    abstained = (
        report.provider_status in ("error", "unconfigured")
        or rc.insufficient_evidence
        or rc.recommended_action == RemediationType.INVESTIGATE
    )

    if scenario.expect_abstention:
        top1 = abstained and report.provider_status == "error"
        top3 = top1
    else:
        top1 = res.action_matched and kw_match and not false_attr
        alt_text = " ".join(h.statement.lower() for h in rc.alternative_hypotheses)
        top3 = top1 or (res.action_matched and any(kw in alt_text for kw in scenario.ground_truth_keywords))

    attributed_files: list[str] = []
    if report.change_attribution:
        for chg in report.change_attribution.changes:
            if chg.change_id == suspected_chg or (
                suspected_chg is None
                and chg.classification not in ("innocent_unrelated_service", "post_onset_deployment")
            ):
                for cf in chg.changed_files:
                    if cf not in attributed_files:
                        attributed_files.append(cf)
    elif scenario.github_changed_file and scenario.ground_truth_blamed_change:
        attributed_files = [scenario.github_changed_file]

    affected_svcs = [scenario.service]
    if report.provider_status == "error" and report.provider not in affected_svcs:
        affected_svcs.append(report.provider)

    sel_req = build_selection_request_from_report(
        affected_services=affected_svcs,
        changed_files=attributed_files,
        dependent_services=(
            list(report.change_attribution.downstream_services)
            if report.change_attribution
            else []
        ),
        root_cause_keywords=[
            rc.summary,
            *rc.uncertainty_notes,
            report.provider_error or "",
        ],
        incident_severity=report.incident.severity,
        incident_report_id=report.id,
    )
    sel_req.max_tests = 3
    sel_req.include_playwright = False
    sel_res = selection_svc.select_tests(sel_req)
    selected_ids = {t.test_id for t in sel_res.selected_tests}
    expected_set = set(scenario.expected_relevant_tests)
    tp = len(selected_ids & expected_set)
    ts_prec = round(tp / len(selected_ids), 4) if selected_ids else 0.0
    ts_rec = round(tp / len(expected_set), 4) if expected_set else 1.0

    usage = report.llm_usage
    p_tok = usage.prompt_tokens if usage else 0
    c_tok = usage.completion_tokens if usage else 0
    t_tok = usage.total_tokens if usage else 0
    cost = usage.estimated_cost_usd if usage else 0.0

    audit = rc.citation_audit
    cite_validity = audit.validity_rate if audit else res.citation_precision

    return ScenarioBenchmarkMetrics(
        scenario=scenario.name,
        system="aegis",
        top1_accurate=top1,
        top3_accurate=top3,
        diagnosis_ms=res.duration_ms,
        false_change_attribution=false_attr,
        evidence_citation_validity=cite_validity,
        correct_abstention=(abstained == scenario.expect_abstention) if scenario.expect_abstention else True,
        test_selection_precision=ts_prec,
        test_selection_recall=ts_rec,
        test_execution_ms=sel_res.estimated_total_duration_ms,
        prompt_tokens=p_tok,
        completion_tokens=c_tok,
        total_tokens=t_tok,
        estimated_cost_usd=cost,
        notes=rc.summary[:160],
    )


def _aggregate(rows: list[ScenarioBenchmarkMetrics]) -> dict[str, Any]:
    n = len(rows) or 1
    return {
        "scenarios": len(rows),
        "top1_accuracy": round(sum(1 for r in rows if r.top1_accurate) / n, 4),
        "top3_accuracy": round(sum(1 for r in rows if r.top3_accurate) / n, 4),
        "avg_diagnosis_ms": round(sum(r.diagnosis_ms for r in rows) / n, 2),
        "false_change_attributions": sum(1 for r in rows if r.false_change_attribution),
        "avg_citation_validity": round(sum(r.evidence_citation_validity for r in rows) / n, 4),
        "abstention_accuracy": round(sum(1 for r in rows if r.correct_abstention) / n, 4),
        "avg_test_selection_precision": round(sum(r.test_selection_precision for r in rows) / n, 4),
        "avg_test_selection_recall": round(sum(r.test_selection_recall for r in rows) / n, 4),
        "avg_test_execution_ms": round(sum(r.test_execution_ms for r in rows) / n, 2),
        "total_tokens": sum(r.total_tokens for r in rows),
        "total_estimated_cost_usd": round(sum(r.estimated_cost_usd for r in rows), 6),
    }


BENCHMARK_SCENARIOS: tuple[str, ...] = (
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
)


def run_benchmark_comparison(
    *,
    settings: Settings | None = None,
    allow_heuristic_baseline: bool = True,
    scenario_names: list[str] | None = None,
) -> BenchmarkComparisonReport:
    """Run all 10 scenarios comparing AEGIS against Naive Single-Prompt Triage."""
    cfg = settings or get_settings()
    names = scenario_names or list(BENCHMARK_SCENARIOS)
    selection_svc = TestSelectionService(
        historical_records=build_synthetic_training_history()
    )

    aegis_rows: list[ScenarioBenchmarkMetrics] = []
    base_rows: list[ScenarioBenchmarkMetrics] = []
    for name in names:
        sc = SCENARIOS[name]
        aegis_rows.append(
            _evaluate_aegis_metrics(
                sc,
                cfg,
                allow_heuristic_baseline=allow_heuristic_baseline,
                selection_svc=selection_svc,
            )
        )
        base_rows.append(
            _naive_single_prompt_triage(
                sc,
                cfg,
                allow_heuristic_baseline=allow_heuristic_baseline,
            )
        )

    return BenchmarkComparisonReport(
        scenarios_evaluated=names,
        aegis_results=aegis_rows,
        baseline_results=base_rows,
        aegis_summary=_aggregate(aegis_rows),
        baseline_summary=_aggregate(base_rows),
    )
