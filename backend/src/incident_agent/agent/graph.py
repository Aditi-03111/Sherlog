"""Agent orchestration graph.

Wires the investigation steps together:

    plan -> memory -> collect -> reason -> [low confidence? -> collect -> reason] -> report

Uses **LangGraph** when it is installed, and transparently falls back to a
dependency-free sequential runner otherwise. Both paths execute the exact
same node functions and produce an identical :class:`Report`.
"""

from __future__ import annotations

import time
from datetime import timezone

from ..collectors import build_collectors
from ..config import Settings, get_settings
from ..llm import build_llm
from ..models import (
    CollectorOutcome,
    CollectorStatus,
    Evidence,
    Incident,
    RemediationType,
    Report,
    RootCause,
)
from ..store import get_store
from .memory import find_similar_incidents
from .planner import make_plan
from .state import AgentState

_DEFAULT_BUILD_LLM = build_llm

#: Below this confidence, the graph re-runs collection once before
#: finalizing, hoping additional evidence sharpens the conclusion.
LOW_CONFIDENCE_THRESHOLD = 0.5

#: Safety cap — never re-collect more than once per investigation.
MAX_RECOLLECTIONS = 1


def _fmt_ts(dt) -> str:
    return dt.astimezone(timezone.utc).strftime("%H:%M:%S")


# --------------------------------------------------------------------- #
# Node functions (shared by both runners)
# --------------------------------------------------------------------- #
def plan_node(state: AgentState, settings: Settings) -> AgentState:
    incident: Incident = state["incident"]
    plan = make_plan(incident, settings)
    timeline = state.get("timeline", [])
    timeline.append(f"{_fmt_ts(incident.created_at)} 🚨 Alert received: {incident.title}")
    return {**state, "plan": plan, "timeline": timeline}


def memory_node(state: AgentState, settings: Settings) -> AgentState:
    incident: Incident = state["incident"]
    timeline = state.get("timeline", [])
    try:
        similar = find_similar_incidents(incident, get_store())
    except Exception:  # noqa: BLE001 - memory lookup never blocks an investigation
        similar = []
    if similar:
        top = similar[0]
        timeline.append(
            f"→ memory: found {len(similar)} similar past incident(s); "
            f"closest match {round(top.similarity * 100)}% — \"{top.incident_title}\""
        )
    else:
        timeline.append("→ memory: no similar past incidents found")
    return {**state, "similar_incidents": similar, "timeline": timeline}


def collect_node(state: AgentState, settings: Settings) -> AgentState:
    incident: Incident = state["incident"]
    evidence: list[Evidence] = list(state.get("evidence", []))
    statuses: list[CollectorOutcome] = []
    timeline = state.get("timeline", [])
    recollecting = bool(evidence)
    for collector in build_collectors(settings):
        items, outcome = collector.collect_with_status(incident)
        evidence.extend(items)
        statuses.append(outcome)
        prefix = "→ (re-collect) " if recollecting else "→ "
        if outcome.status in (CollectorStatus.UNCONFIGURED, CollectorStatus.ERROR):
            timeline.append(
                f"{prefix}{collector.name}: {outcome.status.value.upper()} ({outcome.error})"
            )
        else:
            timeline.append(
                f"{prefix}{collector.name} ({outcome.status.value}): "
                f"{outcome.findings_count} findings, {outcome.anomalous_count} anomalous"
            )
    for idx, ev in enumerate(evidence, 1):
        ev.id = f"ev_{idx}"

    return {
        **state,
        "evidence": evidence,
        "collector_statuses": statuses,
        "timeline": timeline,
    }


def reason_node(state: AgentState, settings: Settings) -> AgentState:
    incident: Incident = state["incident"]
    evidence = state.get("evidence", [])
    similar_incidents = state.get("similar_incidents", [])
    timeline = state.get("timeline", [])

    # Keep reason_root_cause imported/used cleanly when mock_mode is enabled
    # or when build_llm has been monkeypatched in tests.
    issue = None if build_llm is not _DEFAULT_BUILD_LLM else settings.provider_issue()
    if issue is not None:
        provider_name = settings.llm_provider
        provider_status = "unconfigured"
        provider_error = issue
        anomalous_factors = [e.summary for e in evidence if e.anomalous]
        root_cause = RootCause(
            summary=issue,
            confidence=0.0,
            contributing_factors=anomalous_factors,
            recommended_action=RemediationType.INVESTIGATE,
            recommendation_detail=(
                f"Set an API key for '{provider_name}' in .env or switch to MOCK_MODE=true."
            ),
            risk="N/A — automated reasoning did not run.",
        )
        timeline.append(f"→ reasoning UNCONFIGURED ({provider_name}): {issue}")
        return {
            **state,
            "root_cause": root_cause,
            "provider": provider_name,
            "provider_status": provider_status,
            "provider_error": provider_error,
            "timeline": timeline,
        }

    llm = build_llm(settings)
    root_cause, provider_name, provider_status, provider_error = llm.analyze_with_status(
        incident, evidence, similar_incidents=similar_incidents
    )
    if provider_status == "error":
        timeline.append(f"→ reasoning ERROR ({provider_name}): {provider_error}")
    else:
        timeline.append(
            f"→ reasoning ({provider_name}): {root_cause.summary} "
            f"[{round(root_cause.confidence * 100)}% confidence]"
        )
        timeline.append(f"→ recommendation: {root_cause.recommended_action.value}")
    return {
        **state,
        "root_cause": root_cause,
        "provider": provider_name,
        "provider_status": provider_status,
        "provider_error": provider_error,
        "timeline": timeline,
    }


def _needs_recollection(state: AgentState) -> bool:
    if state.get("provider_status") in ("unconfigured", "error"):
        return False
    root_cause = state.get("root_cause")
    if root_cause is None:
        return False
    already_recollected = state.get("recollect_count", 0) >= MAX_RECOLLECTIONS
    return root_cause.confidence < LOW_CONFIDENCE_THRESHOLD and not already_recollected


def recollect_node(state: AgentState, settings: Settings) -> AgentState:
    """Bump the retry counter and note why we're gathering more evidence."""
    timeline = state.get("timeline", [])
    root_cause = state["root_cause"]
    timeline.append(
        f"→ confidence {round(root_cause.confidence * 100)}% below "
        f"{round(LOW_CONFIDENCE_THRESHOLD * 100)}% threshold — re-collecting evidence"
    )
    return {**state, "recollect_count": state.get("recollect_count", 0) + 1, "timeline": timeline}


# --------------------------------------------------------------------- #
# Runners
# --------------------------------------------------------------------- #
def _run_with_langgraph(initial: AgentState, settings: Settings) -> AgentState:
    from langgraph.graph import END, START, StateGraph

    graph = StateGraph(AgentState)
    graph.add_node("plan", lambda s: plan_node(s, settings))
    graph.add_node("memory", lambda s: memory_node(s, settings))
    graph.add_node("collect", lambda s: collect_node(s, settings))
    graph.add_node("reason", lambda s: reason_node(s, settings))
    graph.add_node("recollect", lambda s: recollect_node(s, settings))

    graph.add_edge(START, "plan")
    graph.add_edge("plan", "memory")
    graph.add_edge("memory", "collect")
    graph.add_edge("collect", "reason")
    graph.add_conditional_edges(
        "reason",
        lambda s: "recollect" if _needs_recollection(s) else "done",
        {"recollect": "recollect", "done": END},
    )
    graph.add_edge("recollect", "collect")

    compiled = graph.compile()
    return compiled.invoke(initial)


def _run_sequential(initial: AgentState, settings: Settings) -> AgentState:
    state = plan_node(initial, settings)
    state = memory_node(state, settings)
    state = collect_node(state, settings)
    state = reason_node(state, settings)
    if _needs_recollection(state):
        state = recollect_node(state, settings)
        state = collect_node(state, settings)
        state = reason_node(state, settings)
    return state


def run_investigation(
    incident: Incident,
    settings: Settings | None = None,
    use_langgraph: bool = True,
) -> Report:
    """Run the full investigation pipeline and return a :class:`Report`."""
    started = time.perf_counter()
    settings = settings or get_settings()
    initial: AgentState = {"incident": incident, "timeline": []}

    ran_with = "sequential"
    if use_langgraph:
        try:
            state = _run_with_langgraph(initial, settings)
            ran_with = "langgraph"
        except Exception:  # noqa: BLE001 - fall back if langgraph unavailable
            state = _run_sequential(initial, settings)
    else:
        state = _run_sequential(initial, settings)

    duration_ms = round((time.perf_counter() - started) * 1000)
    timeline = state.get("timeline", [])
    timeline.append(f"(orchestrator: {ran_with})")

    return Report(
        incident=incident,
        mode="mock" if settings.mock_mode else "live",
        evidence=state.get("evidence", []),
        collector_statuses=state.get("collector_statuses", []),
        root_cause=state["root_cause"],
        similar_incidents=state.get("similar_incidents", []),
        timeline=timeline,
        provider=state.get("provider", "mock"),
        provider_status=state.get("provider_status", "mock"),
        provider_error=state.get("provider_error"),
        duration_ms=duration_ms,
    )
