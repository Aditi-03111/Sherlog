"""Aegis Remediate package: human-controlled recovery and audit trails."""

from __future__ import annotations

from .service import (
    ALLOWLISTED_ACTIONS_BY_TYPE,
    ALLOWLISTED_DEMO_ACTIONS,
    IsolatedDemoTarget,
    RemediationGateError,
    build_or_refresh_remediation_plan,
    execute_remediation,
    get_demo_target,
    preview_dry_run,
    record_remediation_decision,
)

__all__ = [
    "ALLOWLISTED_ACTIONS_BY_TYPE",
    "ALLOWLISTED_DEMO_ACTIONS",
    "IsolatedDemoTarget",
    "RemediationGateError",
    "build_or_refresh_remediation_plan",
    "execute_remediation",
    "get_demo_target",
    "preview_dry_run",
    "record_remediation_decision",
]
