"""LLM provider abstraction.

Every provider implements :meth:`complete`. The shared :meth:`analyze`
turns an incident + evidence into a :class:`RootCause` using the common
prompt/parse contract, with a rule-based fallback so a malformed model
response never crashes an investigation.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Optional

from ..models import Evidence, Incident, RemediationType, RootCause, SimilarIncident
from .heuristics import heuristic_root_cause
from .prompts import SYSTEM_PROMPT, build_user_prompt, parse_root_cause


class LLMProvider(ABC):
    """Common interface for all LLM backends."""

    #: short provider identifier, e.g. "gemini"
    name: str = "base"

    def __init__(self, model: str) -> None:
        self.model = model

    @abstractmethod
    def complete(self, system: str, user: str) -> str:
        """Return the model's raw text completion for the given prompts."""
        raise NotImplementedError

    def analyze_with_status(
        self,
        incident: Incident,
        evidence: list[Evidence],
        similar_incidents: list[SimilarIncident] | None = None,
    ) -> tuple[RootCause, str, str, Optional[str]]:
        """Run reasoning and surface explicit provider status/errors."""
        if type(self).analyze is not LLMProvider.analyze:
            root = self.analyze(incident, evidence)
            return root, self.name, "ok", None

        user = build_user_prompt(
            incident, evidence, similar_incidents=similar_incidents
        )
        valid_ids = {e.id for e in evidence}
        try:
            raw = self.complete(SYSTEM_PROMPT, user)
            root = parse_root_cause(raw, valid_evidence_ids=valid_ids)
            if root.summary and root.summary != "Undetermined root cause":
                if evidence and not root.evidence_refs:
                    err = (
                        f"{self.name} conclusion lacked valid telemetry "
                        "evidence citations."
                    )
                else:
                    return root, self.name, "ok", None
            else:
                err = f"{self.name} returned an undetermined or unparseable response."
        except Exception as exc:  # noqa: BLE001
            err = f"{self.name} reasoning failed: {exc}"

        anomalous_factors = [e.summary for e in evidence if e.anomalous]
        return (
            RootCause(
                summary=err,
                confidence=0.0,
                contributing_factors=anomalous_factors,
                evidence_refs=[],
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
        """Produce a root-cause analysis for an incident."""
        user = build_user_prompt(incident, evidence)
        valid_ids = {e.id for e in evidence}
        try:
            raw = self.complete(SYSTEM_PROMPT, user)
            root = parse_root_cause(raw, valid_evidence_ids=valid_ids)
            if root.summary and root.summary != "Undetermined root cause":
                return root
        except Exception:  # noqa: BLE001 - never let the LLM break the flow
            pass
        # Fallback: explainable rule-based reasoning.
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
    ) -> tuple[RootCause, str, str, Optional[str]]:
        return heuristic_root_cause(incident, evidence), self.name, "mock", None

    def analyze(self, incident: Incident, evidence: list[Evidence]) -> RootCause:
        return heuristic_root_cause(incident, evidence)
