"""Pydantic data models shared across the agent.

These schemas define the contract between collectors, the reasoning engine,
and the API layer:

    Incident  -> the thing we are investigating (input)
    Evidence  -> a single finding from one collector
    RootCause -> the reasoning engine's conclusion
    Report    -> the final human-facing artifact (output)
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal, Optional
from uuid import uuid4

from pydantic import AliasChoices, AwareDatetime, BaseModel, ConfigDict, Field, field_validator


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:12]}"


def compute_evidence_fingerprint(
    source: str,
    kind: str,
    service: Optional[str],
    summary: str,
    detail: Optional[str] = None,
) -> str:
    """Compute a deterministic content fingerprint for an evidence item."""
    raw = "|".join([source, kind, service or "", summary, detail or ""])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


class Severity(str, Enum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    INFO = "info"


class EvidenceKind(str, Enum):
    METRIC = "metric"
    LOG = "log"
    TRACE = "trace"
    K8S_EVENT = "k8s_event"
    DEPLOYMENT = "deployment"
    CI_CD = "ci_cd"
    OTHER = "other"


class RemediationType(str, Enum):
    ROLLBACK = "rollback"
    SCALE = "scale"
    RESTART = "restart"
    CONFIG_CHANGE = "config_change"
    INVESTIGATE = "investigate"
    NONE = "none"


class CollectorStatus(str, Enum):
    LIVE = "live"
    MOCK = "mock"
    UNCONFIGURED = "unconfigured"
    ERROR = "error"


class CollectorOutcome(BaseModel):
    """Explicit outcome of running one collector."""

    source: str
    status: CollectorStatus
    findings_count: int = 0
    anomalous_count: int = 0
    error: Optional[str] = None


class Incident(BaseModel):
    """The incident under investigation (agent input)."""

    id: str = Field(default_factory=lambda: _new_id("inc"))
    title: str
    description: str = ""
    severity: Severity = Severity.HIGH
    service: Optional[str] = None
    namespace: Optional[str] = None
    created_at: datetime = Field(default_factory=_utcnow)
    incident_timestamp: Optional[AwareDatetime] = None
    labels: dict[str, str] = Field(default_factory=dict)
    idempotency_key: Optional[str] = Field(None, max_length=128)

    @property
    def reference_time(self) -> datetime:
        value = self.incident_timestamp or self.created_at
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


class Evidence(BaseModel):
    """A single finding produced by a collector."""

    id: str = Field(default_factory=lambda: _new_id("ev"))
    incident_id: Optional[str] = None  # investigation ID this evidence belongs to
    fingerprint: Optional[str] = None  # stable deterministic hash of finding content
    source: str                       # collector name, e.g. "prometheus"
    kind: EvidenceKind = EvidenceKind.OTHER
    service: Optional[str] = None     # service associated with this evidence item
    summary: str                      # short human-readable statement
    detail: Optional[str] = None      # optional longer text
    severity: Severity = Severity.INFO
    anomalous: bool = False           # did the collector flag this as abnormal?
    timestamp: datetime = Field(default_factory=_utcnow)
    timestamp_origin: Literal["source", "collected"] = "collected"
    raw: dict[str, Any] = Field(default_factory=dict)


class ObservedFact(BaseModel):
    """A verified fact directly backed by a collected Evidence item."""

    evidence_id: str
    source: str
    kind: EvidenceKind = EvidenceKind.OTHER
    service: Optional[str] = None
    timestamp: datetime = Field(default_factory=_utcnow)
    statement: str
    anomalous: bool = False


class Hypothesis(BaseModel):
    """An AI-generated or rule-based root-cause hypothesis linked to evidence IDs."""

    id: str = "hyp_1"
    statement: str
    confidence: float = Field(ge=0.0, le=1.0, default=0.0)
    evidence_refs: list[str] = Field(default_factory=list)
    unverified_refs: list[str] = Field(default_factory=list)
    status: Literal["primary", "alternative"] = "primary"
    rationale: str = ""


class ClaimEvidenceMapping(BaseModel):
    """Claim-level verification checking both ID existence and content alignment."""

    claim_id: str
    claim_type: Literal[
        "summary", "hypothesis", "alternative_hypothesis", "contributing_factor"
    ]
    claim_text: str
    cited_evidence_ids: list[str] = Field(default_factory=list)
    verified_support_ids: list[str] = Field(default_factory=list)
    weak_or_mismatch_ids: list[str] = Field(default_factory=list)
    unverified_ids: list[str] = Field(default_factory=list)
    supported: bool = False
    support_score: float = Field(ge=0.0, le=1.0, default=0.0)
    verification_reason: str = ""


class CitationAudit(BaseModel):
    """Backend verification summary for evidence citations."""

    total_cited: int = 0
    valid_count: int = 0
    rejected_count: int = 0
    rejected_refs: list[str] = Field(default_factory=list)
    validity_rate: float = 1.0
    has_hallucinations: bool = False
    unsupported_claims_count: int = 0
    weak_citations_count: int = 0
    claim_support_rate: float = 1.0


class LLMUsage(BaseModel):
    """Token, attempt, and estimated cost telemetry for an LLM call."""

    provider: str = "mock"
    model: str = "rule-based-v1"
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    estimated_cost_usd: float = 0.0
    latency_ms: int = 0
    attempts: int = 1


class TraceSpanRecord(BaseModel):
    """Single OpenTelemetry / Jaeger span extracted during investigation."""

    trace_id: str
    span_id: str
    parent_span_id: Optional[str] = None
    service_name: str
    operation_name: str
    duration_ms: float = 0.0
    error: bool = False
    error_message: Optional[str] = None
    db_latency_ms: Optional[float] = None
    db_system: Optional[str] = None
    start_time: Optional[datetime] = None


class TraceSummary(BaseModel):
    """Aggregated trace findings and service call edges from Jaeger/OTel."""

    backend_available: bool = False
    total_traces: int = 0
    total_spans: int = 0
    error_traces: int = 0
    slowest_span_ms: float = 0.0
    max_db_latency_ms: float = 0.0
    observed_service_edges: list[tuple[str, str]] = Field(default_factory=list)
    spans: list[TraceSpanRecord] = Field(default_factory=list)


class ChangeRecord(BaseModel):
    """A commit, deployment, or Kubernetes rollout evaluated for incident attribution."""

    change_id: str
    source: str
    evidence_id: Optional[str] = None
    commit_sha: Optional[str] = None
    deployment_id: Optional[str] = None
    rollout_revision: Optional[str] = None
    pr_number: Optional[int] = None
    message: str = ""
    changed_files: list[str] = Field(default_factory=list)
    code_diff: Optional[str] = None
    config_changes: list[str] = Field(default_factory=list)
    affected_services: list[str] = Field(default_factory=list)
    commit_created_at: Optional[datetime] = None
    commit_merged_at: Optional[datetime] = None
    deployed_at: Optional[datetime] = None
    incident_onset_at: Optional[datetime] = None
    temporal_relation: str = "unknown"
    service_relation: str = "unrelated"
    dependency_direction: Literal["direct", "downstream", "upstream", "unrelated"] = (
        "unrelated"
    )
    telemetry_support: list[str] = Field(default_factory=list)
    classification: str = "unrelated"
    correlation_score: float = 0.0
    explanation: str = ""

    def pool_size_change(self, key: str = "SQLALCHEMY_POOL_SIZE") -> tuple[int, int] | None:
        """Extract the old and new pool size from a complete config diff."""
        changes = {}
        for line in self.config_changes:
            match = re.search(rf"(?:^|:\s*)([+-])\s*{re.escape(key)}\s*=\s*([1-9][0-9]*)\s*$", line)
            if match:
                changes[match[1]] = int(match[2])
        if changes.keys() == {"-", "+"}:
            return changes["-"], changes["+"]
        return None


class ChangeAttributionReport(BaseModel):
    """Result of temporal correlation and dependency-aware change attribution."""

    incident_onset_at: datetime
    suspected_service: Optional[str] = None
    suspected_change_id: Optional[str] = None
    changes: list[ChangeRecord] = Field(default_factory=list)
    innocent_deployments: list[str] = Field(default_factory=list)
    post_onset_deployments: list[str] = Field(default_factory=list)
    unconfirmed_commits: list[str] = Field(default_factory=list)
    dependency_edges: list[tuple[str, str]] = Field(default_factory=list)
    upstream_services: list[str] = Field(default_factory=list)
    downstream_services: list[str] = Field(default_factory=list)
    summary: str = ""


# ---- Aegis Validate (ML Test Selection & Regression Validation) ----

class CandidateTest(BaseModel):
    """A test target eligible for regression selection."""

    test_id: str
    runner: Literal["pytest", "playwright"] = "pytest"
    target: str                       # pytest nodeid / file path or playwright spec/tag
    services: list[str] = Field(default_factory=list)
    source_files: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    estimated_duration_ms: float = 150.0


class TestHistoryRecord(BaseModel):
    """Historical test execution outcome used for ML feature extraction and training."""

    __test__ = False

    test_id: str
    commit_sha: Optional[str] = None
    changed_files: list[str] = Field(default_factory=list)
    affected_services: list[str] = Field(default_factory=list)
    outcome: Literal["passed", "failed", "error", "skipped"] = "passed"
    duration_ms: Optional[float] = None
    timestamp: datetime = Field(default_factory=_utcnow)


class TestSelectionRequest(BaseModel):
    """Inputs to the Aegis Validate ML test selection service."""

    __test__ = False

    changed_files: list[str] = Field(default_factory=list)
    changed_components: list[str] = Field(default_factory=list)
    affected_services: list[str] = Field(default_factory=list)
    dependent_services: list[str] = Field(default_factory=list)
    root_cause_keywords: list[str] = Field(default_factory=list)
    incident_severity: Optional[Severity] = None
    incident_report_id: Optional[str] = None
    linked_evidence_refs: list[str] = Field(default_factory=list)
    code_change_metadata: dict[str, Any] = Field(default_factory=dict)
    previous_failures: list[str] = Field(default_factory=list)
    selection_strategy: Optional[Literal["auto", "deterministic"]] = None
    budget_ms: Optional[float] = Field(None, ge=0, le=3600000, allow_inf_nan=False)
    max_tests: Optional[int] = Field(None, ge=0, le=1000000)
    include_playwright: bool = True


    @field_validator("code_change_metadata")
    @classmethod
    def valid_magnitude(cls, value):
        if "change_magnitude" in value:
            n = value["change_magnitude"]
            if type(n) not in (float, int) or not 0 <= n < float("inf"):
                raise ValueError("Invalid change magnitude")
        return value


class SelectedTest(BaseModel):
    """A prioritized test target with explicit selection explanation."""

    test_id: str
    runner: Literal["pytest", "playwright"] = "pytest"
    target: str
    services: list[str] = Field(default_factory=list)
    relevance_score: float = Field(ge=0.0, le=1.0)
    protected: bool = False
    risk_score: float = 0.
    dependency_impact: bool = False
    historical_defect_rate: Optional[float] = None
    priority_rank: int = 1
    estimated_duration_ms: float = 150.0
    reasons: list[str] = Field(default_factory=list)
    feature_contributions: dict[str, float] = Field(default_factory=dict)


class SelectionBaselineComparison(BaseModel):
    """Chronological evaluation comparing ML selection against a deterministic baseline."""

    sample_count: int = 0
    train_count: int = 0
    eval_count: int = 0
    ml_active: bool = False
    ml_precision: float = 0.0
    ml_recall: float = 0.0
    ml_f1: float = 0.0
    ml_avg_selected_duration_ms: float = 0.0
    baseline_precision: float = 0.0
    baseline_recall: float = 0.0
    baseline_f1: float = 0.0
    baseline_avg_selected_duration_ms: float = 0.0
    notes: str = ""


class TestSelectionResult(BaseModel):
    """Output of the ML-based test selection service."""

    __test__ = False
    model_config = ConfigDict(protected_namespaces=())

    model_version: Optional[str] = None
    plan_id: Optional[str] = None
    calibrated: bool = False
    history_source: Optional[str] = None
    selection_strategy: str = "legacy"
    budget_ms: Optional[int] = None
    estimated_full_duration_ms: Optional[float] = None
    protected_tests: list[str] = Field(default_factory=list)
    deferred_tests: list[str] = Field(default_factory=list)
    deferred_details: list[SelectedTest] = Field(default_factory=list)
    deferred_protected_tests: list[str] = Field(default_factory=list)
    excluded_tests: list[str] = Field(default_factory=list)
    unknown_duration: list[str] = Field(default_factory=list)
    missing_metadata: list[str] = Field(default_factory=list)
    review_required: bool = False
    selection_mode: Literal["v2_relevance", "sklearn_logistic", "deterministic_fallback"] = "deterministic_fallback"
    model_name: str = "deterministic-heuristic-v1"
    fallback_reason: Optional[str] = None
    high_risk_change: bool = False
    affected_services: list[str] = Field(default_factory=list)
    selected_tests: list[SelectedTest] = Field(default_factory=list)
    total_candidates: int = 0
    estimated_total_duration_ms: float = 0.0
    baseline_comparison: Optional[SelectionBaselineComparison] = None


class ProposedFix(BaseModel):
    """Structured proposed fix derived from root-cause diagnosis & change attribution."""

    fix_id: str = Field(default_factory=lambda: _new_id("fix"))
    action_type: RemediationType = RemediationType.INVESTIGATE
    target_service: Optional[str] = None
    namespace: Optional[str] = None
    title: str
    summary: str
    changed_files: list[str] = Field(default_factory=list)
    before_config: dict[str, Any] = Field(default_factory=dict)
    after_config: dict[str, Any] = Field(default_factory=dict)
    config_diff: str = ""
    impact_assessment: str = ""
    rollback_plan: str = ""
    risk_level: Literal["low", "medium", "high"] = "medium"


class TestCaseResult(BaseModel):
    """Execution result for a single test target or test case."""

    __test__ = False

    test_id: str
    selected_test_id: Optional[str] = None
    runner: Literal["pytest", "playwright"] = "pytest"
    status: Literal["passed", "failed", "error", "skipped", "timeout", "incomplete", "rejected"]
    duration_ms: float = 0.0
    failure_detail: Optional[str] = None


class GitChangeSummary(BaseModel):
    """Local Git diff / commit inspection summary used to feed Aegis Validate."""

    repo_root: str = ""
    base_ref: Optional[str] = None
    head_sha: Optional[str] = None
    changed_files: list[str] = Field(default_factory=list)
    changed_components: list[str] = Field(default_factory=list)
    insertions: int = 0
    deletions: int = 0
    change_magnitude: int = 0
    recent_commits: list[str] = Field(default_factory=list)


class BeforeAfterFixComparison(BaseModel):
    """Comparison between pre-fix baseline validation results and post-fix execution."""

    before_passed: int = 0
    before_failed: int = 0
    after_passed: int = 0
    after_failed: int = 0
    newly_passing: list[str] = Field(default_factory=list)
    newly_failing: list[str] = Field(default_factory=list)
    unchanged: list[str] = Field(default_factory=list)
    matched_test_count: int = 0
    uncompared_count: int = 0
    baseline_source: Optional[Literal["supplied", "previous_run"]] = None
    duration_delta_ms: float = 0.0
    summary: str = ""


class ValidationRetrainResponse(BaseModel):
    """Response returned when retraining the ML test selection model from feedback logs."""

    model_config = ConfigDict(protected_namespaces=())

    model_path: Optional[str] = None
    sample_count: int = 0
    ml_active: bool = False
    model_name: str = "deterministic-heuristic-v1"
    training_error: Optional[str] = None
    baseline_comparison: Optional[SelectionBaselineComparison] = None
    retrained_at: datetime = Field(default_factory=_utcnow)


class PaymentLoadWindow(BaseModel):
    attempted: int
    completed: int
    peak_connections: int


class PaymentLoadCheck(BaseModel):
    pool_size: int
    windows: list[PaymentLoadWindow]


class PaymentCheckoutValidation(BaseModel):
    before: Optional[PaymentLoadCheck] = None
    after: Optional[PaymentLoadCheck] = None
    frontend_rollback: Optional[PaymentLoadCheck] = None
    frontend_evidence_id: Optional[str] = None
    status: Literal["pass", "fail", "incomplete"]


class ValidationReport(BaseModel):
    """End-to-end Aegis Validate result linking diagnosis, test selection, and isolated runs."""

    validation_scope: Literal["legacy", "baseline", "isolated_payment_fixture"] = "legacy"
    candidate_id: Optional[str] = None
    wall_time_ms: Optional[float] = None
    validation_id: str = Field(default_factory=lambda: _new_id("val"))
    report_id: str
    proposed_fix: ProposedFix
    affected_services: list[str] = Field(default_factory=list)
    linked_evidence_refs: list[str] = Field(default_factory=list)
    linked_change_id: Optional[str] = None
    linked_hypothesis: Optional[str] = None
    git_change_summary: Optional[GitChangeSummary] = None
    selection: TestSelectionResult
    test_results: list[TestCaseResult] = Field(default_factory=list)
    before_after_comparison: Optional[BeforeAfterFixComparison] = None
    payment_checkout: Optional[PaymentCheckoutValidation] = None
    warnings: list[str] = Field(default_factory=list)
    status: Literal["pass", "fail", "incomplete"] = "incomplete"
    passed_count: int = 0
    failed_count: int = 0
    skipped_count: int = 0
    incomplete_count: int = 0
    total_duration_ms: float = 0.0
    summary: str = ""
    disclaimer: str = (
        "Passing regression tests validate selected code/config checks in an isolated "
        "sandbox; they do NOT automatically prove the live production incident is resolved."
    )
    isolated_environment: dict[str, Any] = Field(default_factory=dict)
    executed_at: datetime = Field(default_factory=_utcnow)


class ValidateReportRequest(BaseModel):
    """Optional overrides when running fix validation for a stored Report."""

    selection_strategy: Optional[Literal["auto", "deterministic"]] = None
    plan_id: Optional[str] = Field(None, pattern="^[0-9a-f]{64}$")
    budget_ms: Optional[float] = Field(None, ge=0, le=3600000, allow_inf_nan=False)
    max_tests: Optional[int] = Field(4, ge=0, le=1000000)
    timeout_seconds: float = Field(55.0, ge=2.0, le=120.0)
    use_benchmark_history: bool = True
    include_playwright: bool = True
    git_base_ref: Optional[str] = None
    baseline_results: list[TestCaseResult] = Field(default_factory=list)


# ---- Aegis Remediate (Human-Controlled Recovery) ----

class RemediationAuditRecord(BaseModel):
    """Immutable audit log entry for remediation planning, approval, and execution."""

    audit_id: str = Field(default_factory=lambda: _new_id("aud"))
    timestamp: datetime = Field(default_factory=_utcnow)
    actor: str = "system"
    event: Literal[
        "plan_generated",
        "dry_run_previewed",
        "approved",
        "approval_invalidated",
        "rejected",
        "executed",
        "execution_blocked",
    ]
    status: str = "ok"
    details: str = ""


class ValidationHandoff(BaseModel):
    validation_id: str
    candidate_id: Optional[str]
    scope: str
    strategy: str
    selected: list[str]
    deferred_protected: list[str]
    review_required: bool
    results: list[TestCaseResult]


class RemediationPlan(BaseModel):
    """Structured human-gated remediation plan, preview, validation state, and audit trail."""

    plan_id: str = Field(default_factory=lambda: _new_id("rem"))
    report_id: str
    action_type: RemediationType = RemediationType.INVESTIGATE
    allowlisted_action: Optional[str] = None
    target_service: str = "api"
    namespace: str = "default"
    title: str
    summary: str
    before_config: dict[str, Any] = Field(default_factory=dict)
    after_config: dict[str, Any] = Field(default_factory=dict)
    config_diff: str = ""
    dry_run_preview: list[str] = Field(default_factory=list)
    impact_assessment: str = ""
    rollback_plan: str = ""
    validation_status: Literal["not_run", "pass", "fail", "incomplete"] = "not_run"
    validation_warning: Optional[str] = None
    validation_summary: Optional[ValidationHandoff] = None
    approval_status: Literal["pending", "approved", "rejected"] = "pending"
    approved_by: Optional[str] = None
    approved_at: Optional[datetime] = None
    approved_validation_id: Optional[str] = None
    approval_note: str = ""
    execution_status: Literal[
        "not_executed",
        "dry_run_only",
        "executed",
        "blocked_rejected",
        "blocked_not_approved",
        "blocked_not_allowlisted",
        "failed",
    ] = "not_executed"
    execution_outcome: Optional[str] = None
    executed_at: Optional[datetime] = None
    audit_records: list[RemediationAuditRecord] = Field(default_factory=list)


class RemediationDecisionRequest(BaseModel):
    """Explicit human approve/reject decision with operator identity."""

    approved: bool
    approver: str = Field("sre-operator", min_length=1, max_length=120)
    note: str = ""
    acknowledge_validation_failure: bool = False


class RemediationExecuteRequest(BaseModel):
    """Explicit request to execute an approved allowlisted remediation in the isolated demo env."""

    actor: str = Field("sre-operator", min_length=1, max_length=120)
    dry_run: bool = False


class ContradictoryEvidence(BaseModel):
    evidence_id: str
    explanation: str = Field(min_length=1, max_length=1200)


class RootCause(BaseModel):
    """The reasoning engine's conclusion."""

    summary: str
    incident_summary: str = ""
    affected_services: list[str] = Field(default_factory=list)
    confidence: float = Field(ge=0.0, le=1.0, default=0.0)
    contributing_factors: list[str] = Field(default_factory=list)
    evidence_refs: list[str] = Field(default_factory=list)
    unverified_refs: list[str] = Field(default_factory=list)
    contradictory_evidence_refs: list[str] = Field(default_factory=list)
    observed_facts: list[ObservedFact] = Field(default_factory=list)
    hypotheses: list[Hypothesis] = Field(default_factory=list)
    alternative_hypotheses: list[Hypothesis] = Field(default_factory=list)
    contradictory_evidence: list[ContradictoryEvidence] = Field(default_factory=list)
    uncertainty_notes: list[str] = Field(default_factory=list)
    insufficient_evidence: bool = False
    citation_audit: Optional[CitationAudit] = None
    claim_mappings: list[ClaimEvidenceMapping] = Field(default_factory=list)
    recommended_action: RemediationType = RemediationType.INVESTIGATE
    recommendation_detail: str = ""
    risk: str = ""

    @field_validator("contradictory_evidence", mode="before")
    @classmethod
    def load_legacy_counterevidence(cls, value: Any) -> Any:
        if not isinstance(value, list):
            return value
        entries = []
        for item in value:
            if not isinstance(item, str):
                entries.append(item)
                continue
            match = re.match(r"^\[(ev_[^\]]+)\]\s*(.+)$", item.strip())
            if match:
                entries.append({"evidence_id": match[1], "explanation": match[2][:1200]})
        return entries


class SimilarIncident(BaseModel):
    """A past report surfaced as potentially related to the current incident."""

    report_id: str
    incident_title: str
    generated_at: datetime
    similarity: float = Field(ge=0.0, le=1.0)
    root_cause_summary: str
    recommended_action: RemediationType


class PaymentDemoRecovery(BaseModel):
    status: Literal["degraded", "recovered", "still_degraded", "inconclusive"]
    before: PaymentLoadCheck
    after: Optional[PaymentLoadCheck] = None
    healthy_baseline: Optional[PaymentLoadCheck] = None


class IncidentTimelineEntry(BaseModel):
    timestamp: datetime
    label: str
    evidence_id: Optional[str] = None


class Report(BaseModel):
    """The final incident report (agent output)."""

    id: str = Field(default_factory=lambda: _new_id("rpt"))
    incident: Incident
    generated_at: datetime = Field(default_factory=_utcnow)
    mode: Literal["mock", "live"] = "mock"
    data_origin: Optional[Literal["mock", "live", "demo"]] = None
    incident_summary: str = ""
    affected_services: list[str] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)
    collector_statuses: list[CollectorOutcome] = Field(default_factory=list)
    root_cause: RootCause
    similar_incidents: list[SimilarIncident] = Field(default_factory=list)
    timeline: list[str] = Field(default_factory=list)
    signal_timeline: list[IncidentTimelineEntry] = Field(default_factory=list)
    provider: str = "mock"           # which LLM produced the reasoning
    provider_status: Literal["ok", "mock", "error", "unconfigured"] = "mock"
    provider_error: Optional[str] = None
    provider_error_kind: Optional[str] = None
    llm_usage: Optional[LLMUsage] = None
    lookback_minutes: int = 15
    recollection_triggered: bool = False
    is_demo: bool = False
    trace_summary: Optional[TraceSummary] = None
    change_attribution: Optional[ChangeAttributionReport] = None
    validation_report: Optional[ValidationReport] = None
    validation_history: list[ValidationReport] = Field(default_factory=list)
    remediation_plan: Optional[RemediationPlan] = None
    payment_demo_recovery: Optional[PaymentDemoRecovery] = None
    duration_ms: Optional[int] = None
    approved: bool = False           # human-in-the-loop gate
    version: int = 1
    idempotency_key: Optional[str] = None

    def confidence_pct(self) -> int:
        return round(self.root_cause.confidence * 100)


# ---- API request / response envelopes ----

class InvestigateRequest(BaseModel):
    title: str = Field(..., min_length=3, max_length=240, description="Short alert/incident title")
    description: str = Field("", max_length=8000, description="Free-text details of the incident")
    severity: Severity = Severity.HIGH
    service: Optional[str] = Field(None, max_length=253)
    namespace: Optional[str] = Field(None, max_length=253)
    incident_timestamp: Optional[AwareDatetime] = Field(
        None, validation_alias=AliasChoices("incident_timestamp", "timestamp"),
        description="Incident onset with a timezone",
    )
    labels: dict[str, str] = Field(default_factory=dict)
    idempotency_key: Optional[str] = Field(None, max_length=128)

    @field_validator("title", "description", "service", "namespace", "idempotency_key", mode="before")
    @classmethod
    def strip_input(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value

    @field_validator("service", "namespace", "idempotency_key", mode="after")
    @classmethod
    def _empty_to_none(cls, value: Optional[str]) -> Optional[str]:
        return value or None


class ApprovalRequest(BaseModel):
    approved: bool
    note: str = ""
    approver: str = "sre-operator"
    acknowledge_validation_failure: bool = False


class ReportSummary(BaseModel):
    """Lightweight projection of a Report, used by the listing endpoint."""

    id: str
    incident_title: str
    service: Optional[str] = None
    severity: Severity
    generated_at: datetime
    confidence: float
    recommended_action: RemediationType
    approved: bool

    @classmethod
    def from_report(cls, report: "Report") -> "ReportSummary":
        return cls(
            id=report.id,
            incident_title=report.incident.title,
            service=report.incident.service,
            severity=report.incident.severity,
            generated_at=report.generated_at,
            confidence=report.root_cause.confidence,
            recommended_action=report.root_cause.recommended_action,
            approved=report.approved,
        )


class ReportListResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[ReportSummary] = Field(default_factory=list)


class EvalScenarioInfo(BaseModel):
    name: str
    title: str
    service: str
    namespace: str
    severity: Severity
    expected_actions: list[str] = Field(default_factory=list)


class EvalRunRequest(BaseModel):
    scenario: str = Field("oomkill-checkout", description="Fault-injection scenario name")
    allow_heuristic_baseline: bool = Field(
        True,
        description="Use offline MockProvider when no LLM API key is configured; keep live collectors active.",
    )


class EvalRunResponse(BaseModel):
    scenario: str
    mode: str
    provider: str
    provider_status: str
    provider_error: Optional[str] = None
    duration_ms: int
    live_collectors: int
    total_collectors: int
    evidence_count: int
    anomalous_count: int
    valid_citations: int
    unverified_citations: int
    citation_precision: float
    recommended_action: str
    expected_actions: list[str] = Field(default_factory=list)
    action_matched: bool
    human_gate_preserved: bool
    report: Report


# ---- Background Job Processing ----

class JobStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class JobType(str, Enum):
    INVESTIGATION = "investigation"
    VALIDATION = "validation"


class InvestigationJob(BaseModel):
    """Persistent state of an asynchronous investigation or validation job."""

    job_id: str = Field(default_factory=lambda: _new_id("job"))
    job_type: JobType = JobType.INVESTIGATION
    status: JobStatus = JobStatus.QUEUED
    idempotency_key: Optional[str] = None
    request_payload: Optional[dict[str, Any]] = None
    target_report_id: Optional[str] = None
    report_id: Optional[str] = None
    worker_id: Optional[str] = None
    attempt: int = 0
    error: Optional[str] = None
    created_at: datetime = Field(default_factory=_utcnow)
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    updated_at: datetime = Field(default_factory=_utcnow)


class JobAcceptedResponse(BaseModel):
    """Quick acknowledgment returned when queuing an asynchronous job."""

    job_id: str
    job_type: JobType
    status: JobStatus
    report_id: Optional[str] = None
    idempotency_key: Optional[str] = None
    deduplicated: bool = False
    status_url: str


class JobListResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[InvestigationJob] = Field(default_factory=list)
