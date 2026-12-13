"""LLM provider abstraction.

Every provider implements :meth:`complete`. The shared :meth:`analyze_with_status`
turns an incident + evidence into a :class:`RootCause` using the common
prompt/parse contract and strict backend citation validation, surfacing
explicit errors rather than silently substituting heuristics.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Optional

from ..models import (
    ChangeAttributionReport,
    CitationAudit,
    CollectorOutcome,
    Evidence,
    Incident,
    LLMUsage,
    RemediationType,
    RootCause,
    SimilarIncident,
    TraceSummary,
)
from ..security import redact_secrets
from .heuristics import heuristic_root_cause
from .prompts import SYSTEM_PROMPT, build_user_prompt, parse_root_cause


class LLMProviderError(RuntimeError):
    """Typed provider failure carrying an error category for explicit reporting."""

    def __init__(self, message: str, error_kind: str = "unknown") -> None:
        super().__init__(message)
        self.error_kind = error_kind


class LLMProvider(ABC):
    """Common interface for all LLM backends."""

    #: short provider identifier, e.g. "gemini"
    name: str = "base"

    def __init__(self, model: str) -> None:
        self.model = model
        self.last_usage: Optional[LLMUsage] = None

    @abstractmethod
    def complete(self, system: str, user: str) -> str:
        """Return the model's raw text completion for the given prompts."""
        raise NotImplementedError

    def analyze_with_status(
        self,
        incident: Incident,
        evidence: list[Evidence],
        similar_incidents: list[SimilarIncident] | None = None,
        collector_statuses: list[CollectorOutcome] | None = None,
        trace_summary: TraceSummary | None = None,
        change_attribution: ChangeAttributionReport | None = None,
    ) -> tuple[RootCause, str, str, Optional[str]]:
        """Run reasoning and surface explicit provider status/errors."""
        if type(self).analyze is not LLMProvider.analyze:
            root = self.analyze(incident, evidence)
            return root, self.name, "ok", None

        user = build_user_prompt(
            incident,
            evidence,
            similar_incidents=similar_incidents,
            collector_statuses=collector_statuses,
            trace_summary=trace_summary,
            change_attribution=change_attribution,
        )
        valid_ids = {e.id for e in evidence}
        error_kind = "unknown"
        try:
            raw = self.complete(SYSTEM_PROMPT, user)
            root = parse_root_cause(
                raw,
                valid_evidence_ids=valid_ids,
                evidence=evidence,
                collector_statuses=collector_statuses,
                incident_id=incident.id,
            )
            if root.summary and root.summary != "Undetermined root cause":
                if evidence and not root.evidence_refs:
                    error_kind = "citation"
                    err = (
                        f"{self.name} conclusion lacked valid telemetry "
                        "evidence citations."
                    )
                    if root.unverified_refs:
                        err += f" Rejected hallucinated refs: {', '.join(root.unverified_refs)}"
                else:
                    return root, self.name, "ok", None
            else:
                error_kind = "schema"
                err = f"{self.name} returned an undetermined or unparseable response."
        except LLMProviderError as exc:
            error_kind = exc.error_kind
            err = f"{self.name} reasoning failed ({error_kind}): {redact_secrets(str(exc))}"
        except Exception as exc:  # noqa: BLE001
            err_msg = redact_secrets(str(exc))
            low = err_msg.lower()
            if "429" in low or "rate limit" in low or "resource_exhausted" in low:
                error_kind = "rate_limit"
            elif "timeout" in low or "timed out" in low:
                error_kind = "timeout"
            err = f"{self.name} reasoning failed: {err_msg}"

        self.last_error_kind = error_kind
        anomalous_factors = [e.summary for e in evidence if e.anomalous]
        rejected = root.unverified_refs if "root" in locals() else []
        return (
            RootCause(
                summary=err,
                confidence=0.0,
                contributing_factors=anomalous_factors,
                evidence_refs=[],
                unverified_refs=rejected,
                insufficient_evidence=True,
                uncertainty_notes=[err],
                citation_audit=CitationAudit(
                    total_cited=len(rejected),
                    valid_count=0,
                    rejected_count=len(rejected),
                    rejected_refs=rejected,
                    validity_rate=0.0 if rejected else 1.0,
                    has_hallucinations=bool(rejected),
                ),
                recommended_action=RemediationType.INVESTIGATE,
                recommendation_detail=(
                    "Resolve the LLM provider error and re-run investigation, "
                    "or inspect the collected evidence manually."
                ),
                risk="N/A — automated reasoning failed.",
            ),
            self.name,
            "error",
            err,
        )

    def analyze(self, incident: Incident, evidence: list[Evidence]) -> RootCause:
        """Produce a root-cause analysis for an incident (legacy helper)."""
        user = build_user_prompt(incident, evidence)
        valid_ids = {e.id for e in evidence}
        try:
            raw = self.complete(SYSTEM_PROMPT, user)
            root = parse_root_cause(
                raw, valid_evidence_ids=valid_ids, evidence=evidence or None
            )
            if root.summary and root.summary != "Undetermined root cause":
                return root
        except Exception:  # noqa: BLE001 - never let the LLM break the flow
            pass
        # Explicit offline fallback for legacy callers of analyze() only.
        return heuristic_root_cause(incident, evidence)


class MockProvider(LLMProvider):
    """Offline, deterministic provider backed by the rule-based engine.

    Requires no API key or network access — used for demos, CI and as the
    explicit offline mock provider when ``MOCK_MODE`` is enabled.
    """

    name = "mock"

    def __init__(self, model: str = "rule-based-v1") -> None:
        super().__init__(model)

    def complete(self, system: str, user: str) -> str:  # pragma: no cover
        # Not used directly; analyze() is overridden below.
        return "{}"

    def analyze_with_status(
        self,
        incident: Incident,
        evidence: list[Evidence],
        similar_incidents: list[SimilarIncident] | None = None,
        collector_statuses: list[CollectorOutcome] | None = None,
        trace_summary: TraceSummary | None = None,
        change_attribution: ChangeAttributionReport | None = None,
    ) -> tuple[RootCause, str, str, Optional[str]]:
        self.last_usage = LLMUsage(
            provider=self.name,
            model=self.model,
            prompt_tokens=0,
            completion_tokens=0,
            total_tokens=0,
            estimated_cost_usd=0.0,
            latency_ms=0,
            attempts=1,
        )
        return (
            heuristic_root_cause(
                incident,
                evidence,
                collector_statuses=collector_statuses,
                change_attribution=change_attribution,
            ),
            self.name,
            "mock",
            None,
        )

    def analyze(self, incident: Incident, evidence: list[Evidence]) -> RootCause:
        return heuristic_root_cause(incident, evidence)
