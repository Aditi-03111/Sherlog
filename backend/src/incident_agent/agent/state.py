"""Shared state passed between agent steps.

Modeled as a plain ``TypedDict`` so it works both with LangGraph (when
installed) and the built-in pure-Python orchestrator.
"""

from __future__ import annotations

from typing import Optional, TypedDict

from ..models import (
    ChangeAttributionReport,
    CollectorOutcome,
    Evidence,
    Incident,
    LLMUsage,
    RootCause,
    SimilarIncident,
    TraceSummary,
)


class AgentState(TypedDict, total=False):
    incident: Incident
    plan: list[str]
    evidence: list[Evidence]
    collector_statuses: list[CollectorOutcome]
    trace_summary: Optional[TraceSummary]
    change_attribution: Optional[ChangeAttributionReport]
    root_cause: RootCause
    similar_incidents: list[SimilarIncident]
    timeline: list[str]
    provider: str
    provider_status: str
    provider_error: Optional[str]
    provider_error_kind: Optional[str]
    llm_usage: Optional[LLMUsage]
    lookback_minutes: int
    recollection_triggered: bool
    recollect_count: int
