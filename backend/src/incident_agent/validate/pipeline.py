"""Fix validation pipeline connecting Aegis Investigate and Aegis Validate."""

from __future__ import annotations

from typing import Literal, Optional

from ..config import Settings, get_settings
from ..eval.payment_demo import validate_payment_checkout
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
    if action in (RemediationType.ROLLBACK, RemediationType.CONFIG_CHANGE) and suspected is not None:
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
        for key in ("SQLALCHEMY_POOL_SIZE", "DB_POOL_SIZE"):
            if pool_change := suspected.pool_size_change(key):
                previous, deployed = pool_change
                before_cfg[key] = deployed
                after_cfg[key] = previous
                diff_lines.extend([f"-{key} = {deployed}", f"+{key} = {previous}"])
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
    *,
    baseline_source: Literal["supplied", "previous_run"] | None = None,
) -> BeforeAfterFixComparison:
    """Compare only matching cases with an assertion outcome in both runs."""
    before_map = {(r.runner, r.test_id): r for r in before_results}
    after_map = {(r.runner, r.test_id): r for r in after_results}
    before_passed = sum(1 for r in before_results if r.status == "passed")
    before_failed = sum(1 for r in before_results if r.status == "failed")
    after_passed = sum(1 for r in after_results if r.status == "passed")
    after_failed = sum(1 for r in after_results if r.status == "failed")

    newly_passing: list[str] = []
    newly_failing: list[str] = []
    unchanged: list[str] = []
    matched = 0
    duration_delta = 0.0
    for key in sorted(before_map.keys() & after_map.keys()):
        before, after = before_map[key], after_map[key]
        if before.status not in ("passed", "failed") or after.status not in ("passed", "failed"):
            continue
        matched += 1
        duration_delta += after.duration_ms - before.duration_ms
        if before.status == after.status:
            unchanged.append(after.test_id)
        elif after.status == "passed":
            newly_passing.append(after.test_id)
        else:
            newly_failing.append(after.test_id)

    uncompared = len(before_map.keys() | after_map.keys()) - matched
    delta_ms = round(duration_delta, 2)
    summary = (
        f"{matched} comparable test cases, {uncompared} without comparable outcomes. "
        f"{len(newly_passing)} now passing, {len(newly_failing)} now failing."
    )
    return BeforeAfterFixComparison(
        before_passed=before_passed,
        before_failed=before_failed,
        after_passed=after_passed,
        after_failed=after_failed,
        newly_passing=newly_passing,
        newly_failing=newly_failing,
        unchanged=unchanged,
        matched_test_count=matched,
        uncompared_count=uncompared,
        baseline_source=baseline_source,
        duration_delta_ms=delta_ms,
        summary=summary,
    )


class StalePlan(ValueError):
    """The user must preview the changed selection before executing."""


def prepare_validation(report, req=None, *, selection_service=None, settings=None, preview=False):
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
            r.selected_test_id or r.test_id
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
    if selection_service is None and (preview or active_settings.aegis_ml_enabled or cfg.selection_strategy):
        from .integrated import select

        sel_req.selection_strategy = cfg.selection_strategy
        if "max_tests" not in cfg.model_fields_set:
            sel_req.max_tests = None
        # A generated proposal path is not evidence that a file changed.
        confirmed = [f for change in (report.change_attribution.changes if report.change_attribution else [])
                     if change.change_id == linked_change_id for f in change.changed_files]
        sel_req.changed_files = list(dict.fromkeys(confirmed + (git_summary.changed_files if git_summary else [])))
        sel_req.changed_components = sorted({f.replace(chr(92), "/").split("/")[-2]
                                             for f in sel_req.changed_files if "/" in f.replace(chr(92), "/")})
        sel_req.root_cause_keywords.append(report.incident.description or "")
        selection = select(sel_req, active_settings, demo=report.payment_demo_recovery is not None)
        import hashlib
        import json
        identity = json.dumps([selection.plan_id, proposed_fix.before_config, proposed_fix.after_config,
                               linked_change_id, report.id], sort_keys=True)
        selection.plan_id = hashlib.sha256(identity.encode()).hexdigest()
    else:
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
    return selection, proposed_fix, affected, linked_change_id, git_summary


def run_fix_validation(
    report: Report,
    req: ValidateReportRequest | None = None,
    *,
    runner: IsolatedTestRunner | None = None,
    selection_service: TestSelectionService | None = None,
    settings: Settings | None = None,
) -> ValidationReport:
    """Connect Aegis Investigate -> Fix proposal -> ML test selection -> Isolated execution."""
    import time

    cfg = req or ValidateReportRequest()
    active_settings = settings or get_settings()
    selection, proposed_fix, affected, linked_change_id, git_summary = prepare_validation(
        report, cfg, selection_service=selection_service, settings=active_settings)
    if cfg.plan_id and cfg.plan_id != selection.plan_id:
        raise StalePlan("Plan changed. Generate a new preview.")
    started = time.perf_counter()
    test_runner = runner or IsolatedTestRunner(timeout_seconds=cfg.timeout_seconds)
    try:
        results, env_meta = test_runner.execute_selected(selection.selected_tests)
    except (OSError, TimeoutError):
        results, env_meta = [], {"execution": "unavailable"}

    baseline_res = list(cfg.baseline_results)
    baseline_source: Literal["supplied", "previous_run"] = "supplied"
    if not baseline_res and report.validation_report and report.validation_report.test_results:
        baseline_res = list(report.validation_report.test_results)
        baseline_source = "previous_run"
    before_after = (
        compute_before_after_comparison(baseline_res, results, baseline_source=baseline_source)
        if baseline_res
        else None
    )

    passed = sum(1 for r in results if r.status == "passed")
    failed = sum(1 for r in results if r.status == "failed")
    skipped = sum(1 for r in results if r.status == "skipped")
    incomplete = sum(1 for r in results if r.status in ("incomplete", "error", "timeout", "rejected"))
    total_dur = round(sum(r.duration_ms for r in results), 2)
    checkout = None
    if report.payment_demo_recovery is not None:
        frontend_evidence = next(
            (change.evidence_id for change in report.change_attribution.changes
             if change.classification == "innocent_unrelated_service" and "frontend" in change.affected_services),
            None,
        ) if report.change_attribution else None
        checkout = validate_payment_checkout(
            proposed_fix.before_config.get("SQLALCHEMY_POOL_SIZE"),
            proposed_fix.after_config.get("SQLALCHEMY_POOL_SIZE"),
            frontend_evidence_id=frontend_evidence,
        )

    integrated = bool(selection.plan_id)
    scope = "legacy"
    warnings = []
    if integrated:
        scope = "isolated_payment_fixture" if checkout else "baseline"
        executed = {r.selected_test_id or r.test_id for r in results}
        missing = {t.test_id for t in selection.selected_tests} - executed
        if missing:
            warnings.append("No result for " + ", ".join(sorted(missing)))
        if selection.review_required:
            warnings.append("Review required. Check protected deferrals, metadata and budget.")
        if not checkout:
            warnings.append("Baseline only. No candidate correction was applied.")
        else:
            warnings.append("Synthetic checkout fixture verifies the candidate pool only. Project tests run against the checkout.")
        if skipped or missing or not checkout or selection.review_required:
            incomplete += len(missing) + skipped
            selection.review_required = True
    if failed > 0 or (checkout and checkout.status == "fail"):
        overall: str = "fail"
    elif selection.review_required or incomplete > 0 or passed == 0 or (
        checkout and checkout.status == "incomplete"
    ):
        overall = "incomplete"
    else:
        overall = "pass"

    summary = (
        f"Validation {overall.upper()}: {passed} passed, {failed} failed, "
        f"{skipped} skipped, {incomplete} incomplete across {len(selection.selected_tests)} "
        f"selected target(s) ({total_dur} ms)."
    )
    if selection.deferred_protected_tests:
        summary += f" {len(selection.deferred_protected_tests)} protected targets deferred. Review the budget."
    if checkout is not None:
        summary += f" Checkout regression: {checkout.status}."

    validation = ValidationReport(
        validation_scope=scope,
        candidate_id=proposed_fix.fix_id if checkout else None,
        warnings=warnings,
        wall_time_ms=round((time.perf_counter()-started)*1000, 2),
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
        payment_checkout=checkout,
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
        try:
            append_validation_history(active_settings.test_history_path, report, validation)
            if active_settings.test_model_path and not integrated:
                retrain_selection_model(
                    history_path=active_settings.test_history_path,
                    junit_dir=active_settings.junit_reports_dir,
                    model_path=active_settings.test_model_path,
                    use_benchmark_history=cfg.use_benchmark_history,
                )
        except OSError:
            validation.warnings.append("Could not update test-selection feedback on disk. Validation results were retained.")
    return validation


def summarize_test_results(results: list[TestCaseResult]) -> dict[str, Optional[float | int]]:
    return {
        "total": len(results),
        "passed": sum(1 for r in results if r.status == "passed"),
        "failed": sum(1 for r in results if r.status in ("failed", "error", "timeout", "rejected")),
        "duration_ms": round(sum(r.duration_ms for r in results), 2),
    }
