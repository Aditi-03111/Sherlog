"""Human-controlled safe remediation planning, dry-run previews, and allowlisted demo execution."""

from __future__ import annotations

import json
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Any, Callable, Optional

from ..config import get_settings
from ..eval.payment_demo import verify_payment_recovery
from ..models import (
    RemediationAuditRecord,
    RemediationDecisionRequest,
    RemediationExecuteRequest,
    RemediationPlan,
    RemediationType,
    Report,
)
from ..security import collect_runtime_secrets, emit_audit_event, redact_secrets
from ..validate.pipeline import generate_proposed_fix

ALLOWLISTED_ACTIONS_BY_TYPE: dict[RemediationType, Optional[str]] = {
    RemediationType.ROLLBACK: "rollback_demo_config",
    RemediationType.SCALE: "scale_demo_memory",
    RemediationType.RESTART: "restart_demo_service",
    RemediationType.CONFIG_CHANGE: "adjust_demo_db_pool",
    RemediationType.INVESTIGATE: None,
    RemediationType.NONE: None,
}

ALLOWLISTED_DEMO_ACTIONS: frozenset[str] = frozenset(
    a for a in ALLOWLISTED_ACTIONS_BY_TYPE.values() if a is not None
)


class RemediationGateError(RuntimeError):
    """Raised when human-in-the-loop safety gates block approval or execution."""

    def __init__(self, message: str, status_code: int = 409) -> None:
        super().__init__(message)
        self.status_code = status_code


class IsolatedDemoTarget:
    """Thread-safe isolated demo-environment state target (zero production mutation)."""

    _REDIS_STATE_KEY = "aegis:demo_target:services"

    def __init__(
        self,
        state_path: Optional[str | Path] = None,
        *,
        initial_pool_size: int = 5,
        redis_client: Any = None,
        lock_provider: Optional[Callable[[str], Any]] = None,
    ) -> None:
        self._lock = Lock()
        self._state_path = Path(state_path) if state_path else None
        self._services: dict[str, dict[str, Any]] = {}
        self._initial_pool_size = initial_pool_size
        self._redis = redis_client
        self._lock_provider = lock_provider
        self._load_state()

    def _load_state(self) -> None:
        if self._redis is not None:
            try:
                raw_redis = self._redis.get(self._REDIS_STATE_KEY)
                if raw_redis:
                    parsed = json.loads(raw_redis)
                    if isinstance(parsed, dict):
                        self._services = {
                            str(k): dict(v) for k, v in parsed.items() if isinstance(v, dict)
                        }
                        return
            except Exception:  # noqa: BLE001 - fall back to disk/memory
                pass
        if self._state_path is None or not self._state_path.is_file():
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._services = {
                    str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)
                }
        except (OSError, ValueError):
            pass

    def _save_state_locked(self) -> None:
        serialized = json.dumps(self._services, indent=2)
        if self._redis is not None:
            try:
                self._redis.set(self._REDIS_STATE_KEY, serialized)
            except Exception:  # noqa: BLE001
                pass
        if self._state_path is None:
            return
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        self._state_path.write_text(serialized, encoding="utf-8")

    def _distributed_guard(self):
        if self._lock_provider is not None:
            return self._lock_provider("demo_target:services")
        return nullcontext()

    def get_service_state(self, service: str) -> dict[str, Any]:
        with self._distributed_guard():
            with self._lock:
                self._load_state()
                if service not in self._services:
                    self._services[service] = {
                        "service": service,
                        "active_change": "current_faulty_release",
                        "SQLALCHEMY_POOL_SIZE": self._initial_pool_size,
                        "memory_limit": "256Mi",
                        "replicas": 2,
                        "restart_count": 0,
                        "healthy": False,
                    }
                return deepcopy(self._services[service])

    def apply_allowlisted_action(
        self, action: str, service: str, after_config: dict[str, Any]
    ) -> dict[str, Any]:
        if action not in ALLOWLISTED_DEMO_ACTIONS:
            raise RemediationGateError(
                f"Action '{action}' is not in the allowlisted demo remediation set."
            )
        with self._distributed_guard():
            with self._lock:
                self._load_state()
                state = self._services.setdefault(
                    service,
                    {
                        "service": service,
                        "active_change": "current_faulty_release",
                        "SQLALCHEMY_POOL_SIZE": self._initial_pool_size,
                        "memory_limit": "256Mi",
                        "replicas": 2,
                        "restart_count": 0,
                        "healthy": False,
                    },
                )
                before = deepcopy(state)
                if action == "rollback_demo_config":
                    state["active_change"] = after_config.get(
                        "commit_sha", "previous_known_good"
                    )
                    if "SQLALCHEMY_POOL_SIZE" in after_config:
                        state["SQLALCHEMY_POOL_SIZE"] = after_config["SQLALCHEMY_POOL_SIZE"]
                    else:
                        state["SQLALCHEMY_POOL_SIZE"] = 20
                    state["healthy"] = True
                elif action == "scale_demo_memory":
                    state["memory_limit"] = after_config.get(
                        "resources.limits.memory", "512Mi"
                    )
                    state["replicas"] = after_config.get("replicas", 3)
                    state["healthy"] = True
                elif action == "restart_demo_service":
                    state["restart_count"] = int(state.get("restart_count", 0)) + 1
                    state["healthy"] = True
                elif action == "adjust_demo_db_pool":
                    state["SQLALCHEMY_POOL_SIZE"] = after_config.get(
                        "SQLALCHEMY_POOL_SIZE", 20
                    )
                    state["healthy"] = True
                self._save_state_locked()
                return {"before": before, "after": deepcopy(state)}


_demo_target = IsolatedDemoTarget()
_demo_targets_by_path: dict[str, IsolatedDemoTarget] = {}
_demo_registry_lock = Lock()


def get_demo_target(state_path: Optional[str | Path] = None) -> IsolatedDemoTarget:
    from ..store import get_store

    store = get_store()
    redis_client = store._redis if store.settings.redis_url else None
    lock_provider = store.acquire_lock if redis_client is not None else None
    if not state_path:
        if redis_client is not None:
            return IsolatedDemoTarget(redis_client=redis_client, lock_provider=lock_provider)
        return _demo_target
    key = str(Path(state_path).resolve())
    with _demo_registry_lock:
        target = _demo_targets_by_path.get(key)
        if target is None:
            target = IsolatedDemoTarget(
                state_path=key,
                redis_client=redis_client,
                lock_provider=lock_provider,
            )
            _demo_targets_by_path[key] = target
        return target


def _handoff(report: Report):
    from ..models import ValidationHandoff

    val = report.validation_report
    if not val or val.report_id != report.id:
        return None
    return ValidationHandoff(
        validation_id=val.validation_id, candidate_id=val.candidate_id,
        scope=val.validation_scope, strategy=val.selection.selection_strategy,
        selected=[t.test_id for t in val.selection.selected_tests],
        deferred_protected=val.selection.deferred_protected_tests,
        review_required=not _has_passing_validation(report),
        results=val.test_results,
    )


def _has_passing_validation(report: Report) -> bool:
    validation = report.validation_report
    if not validation or validation.report_id != report.id or validation.status != "pass":
        return False
    if validation.selection.plan_id:
        from ..validate.pipeline import generate_proposed_fix

        fix = generate_proposed_fix(report)
        return bool(
            report.payment_demo_recovery and validation.payment_checkout
            and validation.payment_checkout.status == "pass"
            and validation.validation_scope == "isolated_payment_fixture"
            and validation.candidate_id == validation.proposed_fix.fix_id
            and validation.proposed_fix.after_config == fix.after_config
            and validation.proposed_fix.before_config == fix.before_config
            and not validation.selection.review_required
            and not validation.selection.deferred_protected_tests
            and validation.test_results
            and all(r.status == "passed" for r in validation.test_results)
            and {t.test_id for t in validation.selection.selected_tests}
            == {r.selected_test_id or r.test_id for r in validation.test_results}
        )
    return True


def _validation_banner(report: Report) -> tuple[str, Optional[str]]:
    vr = report.validation_report
    if vr is None or vr.report_id != report.id:
        return (
            "not_run",
            "Validation has not been executed yet. Run Aegis Validate before approving remediation.",
        )
    if vr.status == "fail":
        checkout_note = " The isolated checkout check failed." if (
            vr.payment_checkout and vr.payment_checkout.status == "fail"
        ) else ""
        return (
            "fail",
            f"WARNING: Regression validation FAILED ({vr.failed_count} failed, "
            f"{vr.passed_count} passed).{checkout_note} Remediation requires passing validation.",
        )
    if vr.status == "incomplete":
        return (
            "incomplete",
            f"CAUTION: Regression validation is INCOMPLETE ({vr.incomplete_count} incomplete). "
            "Complete validation successfully before approving remediation.",
        )
    if not _has_passing_validation(report):
        return "incomplete", "Validation is stale or insufficient. Validate the current candidate."
    return ("pass", None)


def _dry_run_steps(
    allowlisted_action: Optional[str],
    service: str,
    namespace: str,
    after_config: dict[str, Any],
) -> list[str]:
    if allowlisted_action == "rollback_demo_config":
        return [
            f"[DRY-RUN] Verify isolated demo target '{service}' in namespace '{namespace}'",
            f"[DRY-RUN] Revert demo release config to {after_config}",
            f"[DRY-RUN] Verify demo service health probe recovers for '{service}'",
        ]
    if allowlisted_action == "scale_demo_memory":
        return [
            f"[DRY-RUN] Inspect demo deployment '{service}' ({namespace}) resource spec",
            f"[DRY-RUN] Patch isolated demo limits -> memory={after_config.get('resources.limits.memory', '512Mi')}, replicas={after_config.get('replicas', 3)}",
            f"[DRY-RUN] Wait for isolated demo rollout readiness for '{service}'",
        ]
    if allowlisted_action == "restart_demo_service":
        return [
            f"[DRY-RUN] Trigger controlled rolling restart on isolated demo '{service}' ({namespace})",
            "[DRY-RUN] Observe readiness probe recovery",
        ]
    if allowlisted_action == "adjust_demo_db_pool":
        return [
            f"[DRY-RUN] Update isolated demo DB pool config for '{service}' -> {after_config}",
            "[DRY-RUN] Reload demo service pool configuration",
        ]
    return [
        f"[DRY-RUN] Read-only diagnostic action for '{service}' ({namespace}) — no infrastructure mutation allowlisted."
    ]


def build_or_refresh_remediation_plan(report: Report) -> RemediationPlan:
    """Create or refresh a structured RemediationPlan from a Report and its ValidationReport."""
    val_status, val_warning = _validation_banner(report)
    if report.remediation_plan is not None:
        plan = report.remediation_plan
        if plan.execution_status == "executed":
            return plan
        plan.validation_status = val_status  # type: ignore[assignment]
        plan.validation_warning = val_warning
        plan.validation_summary = _handoff(report)
        validation = report.validation_report
        if plan.approval_status == "approved" and (
            validation is None or validation.validation_id != plan.approved_validation_id
            or not _has_passing_validation(report)
        ):
            report.approved = False
            plan.approval_status = "pending"
            plan.approved_by = None
            plan.approved_at = None
            plan.approval_note = ""
            plan.approved_validation_id = None
            plan.execution_status = "not_executed"
            plan.execution_outcome = None
            plan.audit_records.append(RemediationAuditRecord(
                event="approval_invalidated", status="pending",
                details="Remediation requires a fresh human decision for the current passing validation.",
            ))
        if validation is not None and validation.report_id == report.id:
            fix = validation.proposed_fix
            plan.before_config = fix.before_config
            plan.after_config = fix.after_config
            plan.config_diff = fix.config_diff
        return plan

    fix = (
        report.validation_report.proposed_fix
        if report.validation_report is not None
        else generate_proposed_fix(report)
    )
    svc = fix.target_service or report.incident.service or "api"
    ns = fix.namespace or report.incident.namespace or "default"
    allowlisted = ALLOWLISTED_ACTIONS_BY_TYPE.get(fix.action_type)
    # A legacy report-level approval lacks a binding to the current validation.
    report.approved = False

    plan = RemediationPlan(
        report_id=report.id,
        action_type=fix.action_type,
        allowlisted_action=allowlisted,
        target_service=svc,
        namespace=ns,
        title=fix.title,
        summary=fix.summary,
        before_config=fix.before_config,
        after_config=fix.after_config,
        config_diff=fix.config_diff,
        dry_run_preview=_dry_run_steps(allowlisted, svc, ns, fix.after_config),
        impact_assessment=fix.impact_assessment,
        rollback_plan=fix.rollback_plan,
        validation_status=val_status,  # type: ignore[arg-type]
        validation_warning=val_warning,
        validation_summary=_handoff(report),
        approval_status="pending",
        audit_records=[
            RemediationAuditRecord(
                actor="system",
                event="plan_generated",
                status=val_status,
                details=(
                    f"Generated remediation plan for action={fix.action_type.value} "
                    f"(allowlisted={allowlisted or 'none'}, validation={val_status})."
                ),
            )
        ],
    )
    report.remediation_plan = plan
    return plan


def preview_dry_run(report: Report, actor: str = "sre-operator") -> RemediationPlan:
    """Generate a dry-run preview without executing any infrastructure change."""
    plan = build_or_refresh_remediation_plan(report)
    clean_actor = redact_secrets(actor, collect_runtime_secrets(get_settings()))
    if plan.execution_status == "not_executed":
        plan.execution_status = "dry_run_only"
    plan.audit_records.append(
        RemediationAuditRecord(
            actor=clean_actor,
            event="dry_run_previewed",
            status="ok",
            details=f"Previewed {len(plan.dry_run_preview)} dry-run step(s); zero state mutated.",
        )
    )
    report.timeline.append(f"→ remediate dry-run previewed by {clean_actor}")
    emit_audit_event(
        "remediation.dry_run",
        actor=clean_actor,
        target=report.id,
        details={"plan_id": plan.plan_id, "allowlisted_action": plan.allowlisted_action},
    )
    return plan


def record_remediation_decision(
    report: Report,
    req: RemediationDecisionRequest,
) -> RemediationPlan:
    """Record explicit human approval or rejection with operator identity and timestamp."""
    plan = build_or_refresh_remediation_plan(report)
    if plan.execution_status == "executed":
        raise RemediationGateError("A decision has already been executed for this report.")
    secrets = collect_runtime_secrets(get_settings())
    clean_actor = redact_secrets(req.approver, secrets)
    clean_note = redact_secrets(req.note, secrets)

    if req.approved and not _has_passing_validation(report):
        message = f"Approval requires successful validation (current status: {plan.validation_status})."
        plan.audit_records.append(
            RemediationAuditRecord(
                actor=clean_actor,
                event="execution_blocked",
                status=f"validation_{plan.validation_status}",
                details=message,
            )
        )
        emit_audit_event(
            "remediation.approval_blocked", actor=clean_actor, target=report.id,
            details={"validation_status": plan.validation_status},
        )
        raise RemediationGateError(message)

    now = datetime.now(timezone.utc)
    report.approved = req.approved
    plan.approval_status = "approved" if req.approved else "rejected"
    plan.approved_by = clean_actor
    plan.approved_at = now
    plan.approved_validation_id = (
        report.validation_report.validation_id if req.approved and report.validation_report is not None else None
    )
    plan.approval_note = clean_note
    if not req.approved and plan.execution_status in ("not_executed", "dry_run_only"):
        plan.execution_status = "blocked_rejected"

    event_name = "approved" if req.approved else "rejected"
    detail = f"Decision={event_name} by {clean_actor}"
    if clean_note:
        detail += f" — {clean_note}"
    plan.audit_records.append(
        RemediationAuditRecord(
            actor=clean_actor,
            event=event_name,  # type: ignore[arg-type]
            status=plan.validation_status,
            details=detail,
        )
    )

    if clean_note:
        report.timeline.append(f"→ human {event_name} ({clean_actor}): {clean_note}")
    else:
        report.timeline.append(f"→ human {event_name} ({clean_actor}) the recommendation")

    emit_audit_event(
        f"remediation.{event_name}",
        actor=clean_actor,
        target=report.id,
        details={
            "plan_id": plan.plan_id,
            "validation_status": plan.validation_status,
            "note": clean_note,
        },
    )
    return plan


def execute_remediation(
    report: Report,
    req: RemediationExecuteRequest,
    *,
    demo_target: IsolatedDemoTarget | None = None,
) -> RemediationPlan:
    """Execute an approved, allowlisted remediation ONLY in the isolated demo environment."""
    plan = build_or_refresh_remediation_plan(report)
    if req.dry_run:
        return preview_dry_run(report, actor=req.actor)
    payment_demo = report.payment_demo_recovery
    if plan.execution_status == "executed":
        return plan

    clean_actor = redact_secrets(req.actor, collect_runtime_secrets(get_settings()))

    if plan.approval_status == "rejected":
        plan.execution_status = "blocked_rejected"
        msg = "Execution blocked: remediation was explicitly REJECTED by human decision."
        plan.execution_outcome = msg
        plan.audit_records.append(
            RemediationAuditRecord(
                actor=clean_actor,
                event="execution_blocked",
                status="blocked_rejected",
                details=msg,
            )
        )
        emit_audit_event("remediation.execution_blocked", actor=clean_actor, target=report.id, details={"reason": "rejected"})
        raise RemediationGateError(msg)

    validation = report.validation_report
    if (
        plan.approval_status != "approved" or not report.approved or validation is None
        or not _has_passing_validation(report) or plan.approved_validation_id != validation.validation_id
    ):
        plan.execution_status = "blocked_not_approved"
        msg = "Execution blocked: explicit human approval of the current passing validation is required."
        plan.execution_outcome = msg
        plan.audit_records.append(
            RemediationAuditRecord(
                actor=clean_actor,
                event="execution_blocked",
                status="blocked_not_approved",
                details=msg,
            )
        )
        emit_audit_event("remediation.execution_blocked", actor=clean_actor, target=report.id, details={"reason": "not_approved"})
        raise RemediationGateError(msg)

    if (
        not plan.allowlisted_action or plan.allowlisted_action not in ALLOWLISTED_DEMO_ACTIONS
        or plan.allowlisted_action != ALLOWLISTED_ACTIONS_BY_TYPE.get(validation.proposed_fix.action_type)
    ):
        plan.execution_status = "blocked_not_allowlisted"
        msg = (
            f"Execution blocked: action '{plan.action_type.value}' is read-only / "
            "not in the isolated demo execution allowlist."
        )
        plan.execution_outcome = msg
        plan.audit_records.append(
            RemediationAuditRecord(
                actor=clean_actor,
                event="execution_blocked",
                status="blocked_not_allowlisted",
                details=msg,
            )
        )
        emit_audit_event("remediation.execution_blocked", actor=clean_actor, target=report.id, details={"reason": "not_allowlisted"})
        raise RemediationGateError(msg)

    if payment_demo is not None:
        if "SQLALCHEMY_POOL_SIZE" not in plan.after_config:
            raise RemediationGateError("The payment demo fix must specify a DB pool size.")
        target = IsolatedDemoTarget(initial_pool_size=payment_demo.before.pool_size)
    else:
        target = demo_target or get_demo_target()
    transition = target.apply_allowlisted_action(
        plan.allowlisted_action,
        plan.target_service,
        plan.after_config,
    )
    if payment_demo is not None:
        verify_payment_recovery(payment_demo, transition["after"]["SQLALCHEMY_POOL_SIZE"])

    now = datetime.now(timezone.utc)
    plan.execution_status = "executed"
    plan.executed_at = now
    plan.execution_outcome = (
        f"Executed allowlisted '{plan.allowlisted_action}' on isolated demo target "
        f"'{plan.target_service}' ({plan.namespace}). "
        f"Before={transition['before']} -> After={transition['after']}"
    )
    plan.audit_records.append(
        RemediationAuditRecord(
            actor=clean_actor,
            event="executed",
            status="executed",
            details=plan.execution_outcome,
        )
    )
    report.timeline.append(
        f"→ remediation executed ({plan.allowlisted_action}) in isolated demo by {clean_actor}"
    )
    if payment_demo is not None:
        report.timeline.append(f"→ payment recovery check: {payment_demo.status}")
    emit_audit_event(
        "remediation.executed",
        actor=clean_actor,
        target=report.id,
        details={
            "plan_id": plan.plan_id,
            "allowlisted_action": plan.allowlisted_action,
            "service": plan.target_service,
        },
    )
    return plan
