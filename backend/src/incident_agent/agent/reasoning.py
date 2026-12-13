"""Reason over an incident with explicit handling of provider failures."""

from __future__ import annotations

from ..config import Settings, get_settings
from ..llm import LLMProvider, build_llm_with_status
from ..models import Evidence, Incident, RootCause


def reason_root_cause(
    incident: Incident,
    evidence: list[Evidence],
    llm: LLMProvider | None = None,
    settings: Settings | None = None,
) -> RootCause:
    settings = settings or get_settings()
    if llm is None:
        llm, _, _, issue = build_llm_with_status(settings)
        if llm is None:
            return RootCause(
                summary="Investigation reasoning unavailable.",
                insufficient_evidence=True,
                uncertainty_notes=[issue or "Reasoning provider is unconfigured."],
            )
    root, _, _, _ = llm.analyze_with_status(incident, evidence)
    return root
