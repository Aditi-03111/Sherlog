"""Fix validation pipeline connecting Aegis Investigate and Aegis Validate."""

from __future__ import annotations

from typing import Optional

from ..config import Settings, get_settings
from ..models import (
    BeforeAfterFixComparison,
    GitChangeSummary,
    ProposedFix,
    RemediationType,
    Report,
    TestCaseResult,
    ValidateReportRequest,
    ValidationReport,
)
from .catalog import append_validation_history, load_persisted_test_history
from .git_diff import analyze_git_changes
from .runner import IsolatedTestRunner
from .selector import (
    TestSelectionService,
    build_selection_request_from_report,
    build_synthetic_training_history,
    retrain_selection_model,
)


def generate_proposed_fix(report: Report) -> ProposedFix:
    """Derive a structured fix preview and before/after config diff from a Report."""
    rc = report.root_cause
    svc = report.incident.service or "api"
    ns = report.incident.namespace or "default"
    action = rc.recommended_action

    suspected = None
    if report.change_attribution and report.change_attribution.suspected_change_id:
        suspected = next(
            (
                c
                for c in report.change_attribution.changes
                if c.change_id == report.change_attribution.suspected_change_id
            ),
            None,
        )

    changed_files = list(suspected.changed_files) if suspected else []
    if action == RemediationType.ROLLBACK and suspected is not None:
        target_svc = (suspected.affected_services or [svc])[0]
        before_cfg: dict[str, object] = {
            "deployment_id": suspected.deployment_id or suspected.change_id,
            "commit_sha": suspected.commit_sha or "current",
        }
        after_cfg: dict[str, object] = {
            "deployment_id": f"rollback_{suspected.change_id}",
            "commit_sha": "previous_known_good",
        }
        diff_lines = [
            f"--- a/services/{target_svc}/release.yaml",
            f"+++ b/services/{target_svc}/release.yaml",
            f"-active_change: {suspected.change_id}",
            "+active_change: previous_known_good",
        ]
        if suspected.config_changes:
            for item in suspected.config_changes[:6]:
                if "SQLALCHEMY_POOL_SIZE" in item and "= 10" in item:
                    before_cfg["SQLALCHEMY_POOL_SIZE"] = 10
                    after_cfg["SQLALCHEMY_POOL_SIZE"] = 100
                    diff_lines.extend(["-SQLALCHEMY_POOL_SIZE = 10", "+SQLALCHEMY_POOL_SIZE = 100"])
                    break
                if "SQLALCHEMY_POOL_SIZE" in item and "5" in item:
                    before_cfg["SQLALCHEMY_POOL_SIZE"] = 5
                    after_cfg["SQLALCHEMY_POOL_SIZE"] = 20
                    diff_lines.extend(["-SQLALCHEMY_POOL_SIZE = 5", "+SQLALCHEMY_POOL_SIZE = 20"])
                    break
                if "DB_POOL_SIZE" in item and "= 10" in item:
                    before_cfg["DB_POOL_SIZE"] = 10
                    after_cfg["DB_POOL_SIZE"] = 100
                    diff_lines.extend(["-DB_POOL_SIZE = 10", "+DB_POOL_SIZE = 100"])
                    break
        return ProposedFix(
            action_type=RemediationType.ROLLBACK,
            target_service=target_svc,
            namespace=ns,
            title=f"Rollback {target_svc} change {suspected.change_id}",
            summary=rc.recommendation_detail or f"Revert change {suspected.change_id} on {target_svc}.",
            changed_files=changed_files or [f"services/{target_svc}/config.py"],
            before_config=before_cfg,
            after_config=after_cfg,
            config_diff="\n".join(diff_lines),
            impact_assessment=(
                f"Reverts {target_svc} in namespace '{ns}' to prior validated artifact/config; "
                "brief rolling restart expected."
            ),
            rollback_plan=f"Re-apply {suspected.change_id} if rollback does not resolve symptoms.",
            risk_level="low",
        )

    if action == RemediationType.SCALE:
        before_mem = "256Mi"
        after_mem = "512Mi"
        return ProposedFix(
            action_type=RemediationType.SCALE,
            target_service=svc,
            namespace=ns,
            title=f"Scale memory limits for {svc}",
            summary=rc.recommendation_detail or f"Increase memory limit for {svc} from {before_mem} to {after_mem}.",
            changed_files=changed_files or [f"k8s/{svc}/deployment.yaml"],
            before_config={"resources.limits.memory": before_mem, "replicas": 2},
            after_config={"resources.limits.memory": after_mem, "replicas": 3},
            config_diff=(
                f"--- a/k8s/{svc}/deployment.yaml\n"
                f"+++ b/k8s/{svc}/deployment.yaml\n"
                f"-      memory: {before_mem}\n"
                f"+      memory: {after_mem}\n"
                "-  replicas: 2\n"
                "+  replicas: 3"
            ),
            impact_assessment=(
                f"Triggers rolling update of {svc} in '{ns}' with higher memory headroom."
            ),
            rollback_plan="Revert deployment manifest limits to 256Mi and 2 replicas.",
            risk_level="medium",
        )

    if action == RemediationType.RESTART:
        return ProposedFix(
            action_type=RemediationType.RESTART,
            target_service=svc,
            namespace=ns,
            title=f"Controlled rollout restart for {svc}",
            summary=rc.recommendation_detail or f"Perform rolling restart of {svc} pods in {ns}.",
            changed_files=changed_files or [f"k8s/{svc}/deployment.yaml"],
            before_config={"rollout_restart_annotation": "none"},
            after_config={"rollout_restart_annotation": "aegis-remediation-pending"},
            config_diff=(
                f"--- a/k8s/{svc}/deployment.yaml\n"
                f"+++ b/k8s/{svc}/deployment.yaml\n"
                "+        aegis.io/restartedAt: pending-approval"
            ),
            impact_assessment=f"Recycles pods in {svc} ({ns}) one by one honoring PodDisruptionBudget.",
            rollback_plan="Pause rollout if readiness probes fail on new pods.",
            risk_level="low",
        )

    return ProposedFix(
        action_type=action,
        target_service=svc,
        namespace=ns,
        title=f"Targeted diagnostic & config verification for {svc}",
        summary=rc.recommendation_detail or rc.summary,
        changed_files=changed_files or [f"services/{svc}/config.py"],
        before_config={"status": "unverified_incident_state"},
        after_config={"status": "requires_targeted_fix"},
        config_diff=(
            f"# No automatic configuration mutation proposed ({action.value}).\n"
            f"# Inspect {svc} in namespace {ns} before modifying live settings."
        ),
        impact_assessment="Read-only diagnostic verification; zero infrastructure impact.",
        rollback_plan="No state mutated.",
        risk_level="low",
    )


def compute_before_after_comparison(
    before_results: list[TestCaseResult],
    after_results: list[TestCaseResult],
) -> BeforeAfterFixComparison:
    """Compare regression test outcomes before vs. after a proposed fix."""
    before_map = {r.test_id: r for r in before_results}
    after_map = {r.test_id: r for r in after_results}
    before_passed = sum(1 for r in before_results if r.status == "passed")
    before_failed = sum(
        1 for r in before_results if r.status in ("failed", "error", "timeout", "rejected")
    )
    after_passed = sum(1 for r in after_results if r.status == "passed")
    after_failed = sum(
        1 for r in after_results if r.status in ("failed", "error", "timeout", "rejected")
    )

    newly_passing: list[str] = []
    newly_failing: list[str] = []
    unchanged: list[str] = []
    for tid in sorted(set(before_map) | set(after_map)):
        b_res = before_map.get(tid)
        a_res = after_map.get(tid)
        if b_res and a_res:
            b_ok = b_res.status == "passed"
            a_ok = a_res.status == "passed"
            if not b_ok and a_ok:
                newly_passing.append(tid)
            elif b_ok and not a_ok:
                newly_failing.append(tid)
            else:
                unchanged.append(tid)
        elif a_res and a_res.status == "passed":
            newly_passing.append(tid)
        elif a_res:
            newly_failing.append(tid)

    before_dur = sum(r.duration_ms for r in before_results)
    after_dur = sum(r.duration_ms for r in after_results)
    delta_ms = round(after_dur - before_dur, 2)
    summary = (
        f"Before={before_passed} passed/{before_failed} failed -> "
        f"After={after_passed} passed/{after_failed} failed "
        f"(newly_passing={len(newly_passing)}, newly_failing={len(newly_failing)}, "
        f"duration_delta={delta_ms:+.1f} ms)."
    )
    return BeforeAfterFixComparison(
        before_passed=before_passed,
        before_failed=before_failed,
        after_passed=after_passed,
        after_failed=after_failed,
        newly_passing=newly_passing,
        newly_failing=newly_failing,
        unchanged=unchanged,
        duration_delta_ms=delta_ms,
        summary=summary,
    )


def run_fix_validation(
    report: Report,
    req: ValidateReportRequest | None = None,
    *,
    runner: IsolatedTestRunner | None = None,
    selection_service: TestSelectionService | None = None,
    settings: Settings | None = None,
) -> ValidationReport:
    """Connect Aegis Investigate -> Fix proposal -> ML test selection -> Isolated execution."""
    cfg = req or ValidateReportRequest()
    proposed_fix = generate_proposed_fix(report)

    affected: list[str] = []
    for svc in [
        report.incident.service,
        proposed_fix.target_service,
    ]:
        if svc and svc not in affected:
            affected.append(svc)
    dependent_services: list[str] = []
    linked_change_id: Optional[str] = None
    if report.change_attribution:
        dependent_services.extend(report.change_attribution.downstream_services)
        linked_change_id = report.change_attribution.suspected_change_id
        if linked_change_id:
            for chg in report.change_attribution.changes:
                if chg.change_id == linked_change_id:
                    for svc in chg.affected_services:
                        if svc not in affected:
                            affected.append(svc)
    if not affected:
        affected = ["api"]

    git_summary: Optional[GitChangeSummary] = None
    changed_files = list(proposed_fix.changed_files)
    change_magnitude = 0
    if cfg.git_base_ref is not None:
        git_summary = analyze_git_changes(base_ref=cfg.git_base_ref)
        change_magnitude = git_summary.change_magnitude
        for gf in git_summary.changed_files:
            if gf not in changed_files:
                changed_files.append(gf)

    root_cause_keywords = [
        report.root_cause.summary,
        *(h.statement for h in report.root_cause.hypotheses[:3]),
        *(f.statement for f in report.root_cause.observed_facts[:4]),
    ]
    prev_failures = (
        [
            r.test_id
            for r in report.validation_report.test_results
            if r.status in ("failed", "error", "timeout")
        ]
        if report.validation_report
        else []
    )
    sel_req = build_selection_request_from_report(
        affected_services=affected,
        changed_files=changed_files,
        dependent_services=dependent_services,
        root_cause_keywords=root_cause_keywords,
        incident_severity=report.incident.severity,
        incident_report_id=report.id,
        linked_evidence_refs=list(report.root_cause.evidence_refs),
        previous_failures=prev_failures,
        code_change_metadata={
            "action_type": proposed_fix.action_type.value,
            "change_magnitude": change_magnitude,
        },
        budget_ms=cfg.budget_ms,
    )
    sel_req.max_tests = cfg.max_tests
    sel_req.include_playwright = cfg.include_playwright

    active_settings = settings or get_settings()
    if selection_service is None:
        persisted = load_persisted_test_history(
            history_path=active_settings.test_history_path,
            junit_dir=active_settings.junit_reports_dir,
        )
        synthetic = build_synthetic_training_history() if cfg.use_benchmark_history else []
        history = [*persisted, *synthetic]
        selection_service = TestSelectionService(
            historical_records=history,
            model_path=active_settings.test_model_path,
        )

    selection = selection_service.select_tests(sel_req)
    test_runner = runner or IsolatedTestRunner(timeout_seconds=cfg.timeout_seconds)
    results, env_meta = test_runner.execute_selected(selection.selected_tests)

    baseline_res = list(cfg.baseline_results)
    if not baseline_res and report.validation_report and report.validation_report.test_results:
        baseline_res = list(report.validation_report.test_results)
    before_after = (
        compute_before_after_comparison(baseline_res, results)
        if baseline_res
        else None
    )

    passed = sum(1 for r in results if r.status == "passed")
    failed = sum(1 for r in results if r.status in ("failed", "error", "timeout", "rejected"))
    skipped = sum(1 for r in results if r.status == "skipped")
    incomplete = sum(1 for r in results if r.status == "incomplete")
    total_dur = round(sum(r.duration_ms for r in results), 2)

    if failed > 0:
        overall: str = "fail"
    elif incomplete > 0 or (passed == 0 and len(results) == 0) or (passed == 0 and skipped > 0):
        overall = "incomplete"
    else:
        overall = "pass"

    summary = (
        f"Validation {overall.upper()}: {passed} passed, {failed} failed, "
        f"{skipped} skipped, {incomplete} incomplete across {len(selection.selected_tests)} "
        f"selected target(s) ({total_dur} ms)."
    )

    validation = ValidationReport(
        report_id=report.id,
        proposed_fix=proposed_fix,
        affected_services=affected,
        linked_evidence_refs=list(report.root_cause.evidence_refs),
        linked_change_id=linked_change_id,
        linked_hypothesis=report.root_cause.summary,
        git_change_summary=git_summary,
        selection=selection,
        test_results=results,
        before_after_comparison=before_after,
        status=overall,  # type: ignore[arg-type]
        passed_count=passed,
        failed_count=failed,
        skipped_count=skipped,
        incomplete_count=incomplete,
        total_duration_ms=total_dur,
        summary=summary,
        isolated_environment=env_meta,
    )
    if active_settings.test_history_path:
        append_validation_history(active_settings.test_history_path, report, validation)
        if active_settings.test_model_path:
            retrain_selection_model(
                history_path=active_settings.test_history_path,
                junit_dir=active_settings.junit_reports_dir,
                model_path=active_settings.test_model_path,
                use_benchmark_history=cfg.use_benchmark_history,
            )
    return validation


def summarize_test_results(results: list[TestCaseResult]) -> dict[str, Optional[float | int]]:
    return {
        "total": len(results),
        "passed": sum(1 for r in results if r.status == "passed"),
        "failed": sum(1 for r in results if r.status in ("failed", "error", "timeout", "rejected")),
        "duration_ms": round(sum(r.duration_ms for r in results), 2),
    }
