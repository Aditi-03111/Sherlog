"""Agent orchestration graph.

Wires the investigation steps together:

    plan -> memory -> collect -> reason -> [low confidence? -> recollect -> collect -> reason] -> report

Uses **LangGraph** when it is installed, and transparently falls back to a
dependency-free sequential runner otherwise. Both paths execute the exact
same node functions and produce an identical :class:`Report`.
"""

from __future__ import annotations

import inspect
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timezone

from ..collectors import build_collectors
from ..collectors.jaeger import extract_trace_summary
from ..config import Settings, get_settings
from ..llm import build_llm
from ..models import (
    CollectorOutcome,
    CollectorStatus,
    ContradictoryEvidence,
    Evidence,
    Incident,
    IncidentTimelineEntry,
    RemediationType,
    Report,
    RootCause,
)
from ..security import collect_runtime_secrets, redact_secrets, redact_value
from ..store import get_store
from .correlation import correlate_changes, load_configured_service_dependencies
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
    timeline = list(state.get("timeline", []))
    timeline.append(f"{_fmt_ts(incident.reference_time)} [ALERT] {incident.title}")
    return {
        **state,
        "plan": plan,
        "timeline": timeline,
        "lookback_minutes": state.get("lookback_minutes", 15),
        "recollection_triggered": state.get("recollection_triggered", False),
    }


def memory_node(state: AgentState, settings: Settings) -> AgentState:
    incident: Incident = state["incident"]
    timeline = list(state.get("timeline", []))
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
    existing_evidence: list[Evidence] = list(state.get("evidence", []))
    existing_fingerprints = {
        ev.fingerprint for ev in existing_evidence if ev.fingerprint
    }
    statuses: list[CollectorOutcome] = []
    timeline = list(state.get("timeline", []))
    recollecting = bool(state.get("recollection_triggered", False) or existing_evidence)
    lookback_minutes = int(state.get("lookback_minutes", 15))

    newly_added: list[Evidence] = []
    collectors = build_collectors(settings)
    if not settings.mock_mode and getattr(settings, "enable_parallel_collectors", True) and len(collectors) > 1:
        max_workers = max(1, min(len(collectors), int(getattr(settings, "collector_max_workers", 7))))
        with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="aegis-col") as executor:
            futures = [
                (collector, executor.submit(collector.collect_with_status, incident, lookback_minutes=lookback_minutes))
                for collector in collectors
            ]
            collected = [(collector, future.result()) for collector, future in futures]
    else:
        collected = [
            (collector, collector.collect_with_status(incident, lookback_minutes=lookback_minutes))
            for collector in collectors
        ]

    for collector, (items, outcome) in collected:
        if recollecting and not settings.mock_mode:
            # Avoid duplicating identical live findings across widened passes.
            deduped = [
                ev
                for ev in items
                if not ev.fingerprint or ev.fingerprint not in existing_fingerprints
            ]
            for ev in deduped:
                if ev.fingerprint:
                    existing_fingerprints.add(ev.fingerprint)
            newly_added.extend(deduped)
        else:
            newly_added.extend(items)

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

    # Preserve existing IDs on earlier evidence items; assign sequential IDs to new items.
    next_idx = len(existing_evidence) + 1
    for ev in newly_added:
        ev.id = f"ev_{next_idx}"
        next_idx += 1

    evidence = existing_evidence + newly_added

    return {
        **state,
        "evidence": evidence,
        "collector_statuses": statuses,
        "timeline": timeline,
    }


def correlate_node(state: AgentState, settings: Settings) -> AgentState:
    """Synthesize trace topology and change-aware temporal correlation."""
    incident: Incident = state["incident"]
    evidence = list(state.get("evidence", []))
    statuses = list(state.get("collector_statuses", []))
    timeline = list(state.get("timeline", []))

    trace_summary = extract_trace_summary(evidence, statuses)
    configured_edges = load_configured_service_dependencies(
        settings.service_dependencies_json,
        settings.topology_file,
    )
    attribution = correlate_changes(
        incident,
        evidence,
        collector_statuses=statuses,
        trace_summary=trace_summary,
        extra_edges=configured_edges,
    )
    timeline.append(f"→ correlation: {attribution.summary}")
    if trace_summary.total_traces:
        timeline.append(
            f"→ traces: {trace_summary.total_traces} trace(s), "
            f"{trace_summary.error_traces} errored, "
            f"max_span={trace_summary.slowest_span_ms}ms, "
            f"max_db={trace_summary.max_db_latency_ms}ms"
        )
    return {
        **state,
        "evidence": evidence,
        "trace_summary": trace_summary,
        "change_attribution": attribution,
        "timeline": timeline,
    }


def reason_node(state: AgentState, settings: Settings) -> AgentState:
    incident: Incident = state["incident"]
    evidence = state.get("evidence", [])
    collector_statuses = state.get("collector_statuses", [])
    similar_incidents = state.get("similar_incidents", [])
    trace_summary = state.get("trace_summary")
    change_attribution = state.get("change_attribution")
    timeline = list(state.get("timeline", []))
    secrets = collect_runtime_secrets(settings)

    # Keep build_llm monkeypatching working cleanly in tests.
    issue = None if build_llm is not _DEFAULT_BUILD_LLM else settings.provider_issue()
    if issue is not None:
        provider_name = settings.llm_provider
        provider_status = "unconfigured"
        provider_error = redact_secrets(issue, secrets)
        anomalous_factors = [f"[{e.id}] {e.summary}" for e in evidence if e.anomalous]
        root_cause = RootCause(
            summary=provider_error,
            confidence=0.0,
            contributing_factors=anomalous_factors,
            insufficient_evidence=True,
            uncertainty_notes=[provider_error],
            recommended_action=RemediationType.INVESTIGATE,
            recommendation_detail=(
                f"Set an API key for '{provider_name}' in .env or switch to MOCK_MODE=true."
            ),
            risk="N/A — automated reasoning did not run.",
        )
        timeline.append(f"→ reasoning UNCONFIGURED ({provider_name}): {provider_error}")
        return {
            **state,
            "root_cause": root_cause,
            "provider": provider_name,
            "provider_status": provider_status,
            "provider_error": provider_error,
            "provider_error_kind": "unconfigured",
            "llm_usage": None,
            "timeline": timeline,
        }

    llm = build_llm(settings)
    analyze_kwargs = {
        "similar_incidents": similar_incidents,
        "collector_statuses": collector_statuses,
        "trace_summary": trace_summary,
        "change_attribution": change_attribution,
    }
    try:
        sig = inspect.signature(llm.analyze_with_status)
        has_var_kw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
        if not has_var_kw:
            analyze_kwargs = {
                k: v for k, v in analyze_kwargs.items() if k in sig.parameters
            }
    except (TypeError, ValueError):
        pass

    root_cause, provider_name, provider_status, provider_error = llm.analyze_with_status(
        incident,
        evidence,
        **analyze_kwargs,
    )
    root_cause = RootCause.model_validate(redact_value(root_cause.model_dump(), secrets))
    if provider_error:
        provider_error = redact_secrets(provider_error, secrets)
    error_kind = getattr(llm, "last_error_kind", None) if provider_status == "error" else None
    llm_usage = getattr(llm, "last_usage", None)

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
        "provider_error_kind": error_kind,
        "llm_usage": llm_usage,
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
    """Widen lookback window, bump retry counter, and note why we re-collect."""
    timeline = list(state.get("timeline", []))
    root_cause = state["root_cause"]
    widened_lookback = max(60, int(state.get("lookback_minutes", 15)) * 4)
    timeline.append(
        f"→ confidence {round(root_cause.confidence * 100)}% below "
        f"{round(LOW_CONFIDENCE_THRESHOLD * 100)}% threshold — re-collecting evidence "
        f"(lookback={widened_lookback}m)"
    )
    return {
        **state,
        "recollect_count": state.get("recollect_count", 0) + 1,
        "lookback_minutes": widened_lookback,
        "recollection_triggered": True,
        "timeline": timeline,
    }


# --------------------------------------------------------------------- #
# Runners
# --------------------------------------------------------------------- #
def _run_with_langgraph(initial: AgentState, settings: Settings) -> AgentState:
    from langgraph.graph import END, START, StateGraph

    graph = StateGraph(AgentState)
    graph.add_node("plan", lambda s: plan_node(s, settings))
    graph.add_node("memory", lambda s: memory_node(s, settings))
    graph.add_node("collect", lambda s: collect_node(s, settings))
    graph.add_node("correlate", lambda s: correlate_node(s, settings))
    graph.add_node("reason", lambda s: reason_node(s, settings))
    graph.add_node("recollect", lambda s: recollect_node(s, settings))

    graph.add_edge(START, "plan")
    graph.add_edge("plan", "memory")
    graph.add_edge("memory", "collect")
    graph.add_edge("collect", "correlate")
    graph.add_edge("correlate", "reason")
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
    state = correlate_node(state, settings)
    state = reason_node(state, settings)
    if _needs_recollection(state):
        state = recollect_node(state, settings)
        state = collect_node(state, settings)
        state = correlate_node(state, settings)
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
    timeline = list(state.get("timeline", []))
    timeline.append(f"(orchestrator: {ran_with})")
    evidence = state.get("evidence", [])
    attribution = state.get("change_attribution")
    trace = state.get("trace_summary")
    root = state["root_cause"]
    counterevidence = {entry.evidence_id: entry for entry in root.contradictory_evidence}
    if attribution is not None:
        for change in attribution.changes:
            if change.evidence_id and change.classification in (
                "innocent_unrelated_service", "post_onset_unrelated", "commit_not_deployed",
            ):
                counterevidence[change.evidence_id] = ContradictoryEvidence(
                    evidence_id=change.evidence_id, explanation=change.explanation
                )
    root.contradictory_evidence = list(counterevidence.values())
    root.contradictory_evidence_refs = list(counterevidence)
    services = dict.fromkeys(
        svc for svc in (
            incident.service,
            *root.affected_services,
            *(item.service for item in evidence if item.anomalous),
            *(span.service_name for span in (trace.spans if trace else []) if span.error),
        ) if svc
    )
    root.affected_services = list(services)
    chronology = [IncidentTimelineEntry(
        timestamp=attribution.incident_onset_at if attribution else incident.reference_time,
        label="Incident onset",
    )]
    changes_by_evidence = {
        chg.evidence_id: chg for chg in attribution.changes if chg.evidence_id
    } if attribution else {}
    for item in evidence:
        if item.id in changes_by_evidence:
            change = changes_by_evidence[item.id]
            for label, stamp in (
                ("Commit created", change.commit_created_at),
                ("PR merged", change.commit_merged_at),
                ("Deployment recorded", change.deployed_at),
            ):
                if stamp:
                    chronology.append(IncidentTimelineEntry(
                        timestamp=stamp, label=f"{label} · {change.message}", evidence_id=item.id,
                    ))
        elif item.timestamp_origin == "source":
            chronology.append(IncidentTimelineEntry(
                timestamp=item.timestamp, label=f"{item.source} · {item.summary}", evidence_id=item.id,
            ))

    return Report(
        incident=incident,
        mode="mock" if settings.mock_mode else "live",
        data_origin="mock" if settings.mock_mode else "live",
        incident_summary=incident.description or incident.title,
        affected_services=list(services),
        evidence=evidence,
        is_demo=settings.mock_mode or (incident.labels or {}).get("demo") == "true",
        collector_statuses=state.get("collector_statuses", []),
        root_cause=root,
        similar_incidents=state.get("similar_incidents", []),
        timeline=timeline,
        signal_timeline=sorted(chronology, key=lambda event: event.timestamp),
        provider=state.get("provider", "mock"),
        provider_status=state.get("provider_status", "mock"),
        provider_error=state.get("provider_error"),
        provider_error_kind=state.get("provider_error_kind"),
        llm_usage=state.get("llm_usage"),
        lookback_minutes=int(state.get("lookback_minutes", 15)),
        recollection_triggered=bool(state.get("recollection_triggered", False)),
        trace_summary=state.get("trace_summary"),
        change_attribution=state.get("change_attribution"),
        duration_ms=duration_ms,
    )
