"""Prompt construction, Pydantic structured output schema, and citation-verified parsing.

Kept separate from providers so every backend (Gemini/OpenAI/Anthropic)
shares the exact same prompt and Pydantic JSON contract.
"""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from ..models import (
    ChangeAttributionReport,
    CitationAudit,
    CollectorOutcome,
    CollectorStatus,
    Evidence,
    Hypothesis,
    Incident,
    ObservedFact,
    RemediationType,
    RootCause,
    SimilarIncident,
    TraceSummary,
)


class GeminiAlternativeHypothesisSchema(BaseModel):
    """Strict structured schema for an alternative root-cause hypothesis."""

    statement: str
    confidence: float
    evidence_refs: list[str]
    rationale: str


class GeminiRCASchema(BaseModel):
    """Strict structured schema passed to Gemini ``response_schema``."""

    summary: str
    confidence: float
    contributing_factors: list[str]
    evidence_refs: list[str]
    alternative_hypotheses: list[GeminiAlternativeHypothesisSchema]
    uncertainty_notes: list[str]
    insufficient_evidence: bool
    recommended_action: Literal[
        "rollback", "scale", "restart", "config_change", "investigate", "none"
    ]
    recommendation_detail: str
    risk: str


class _ParsedAlternativeHypothesis(BaseModel):
    statement: str = ""
    confidence: float = 0.0
    evidence_refs: list[str] = Field(default_factory=list)
    rationale: str = ""


class _ParsedRCAPayload(BaseModel):
    summary: str = "Undetermined root cause"
    confidence: Any = 0.0
    contributing_factors: list[str] | str = Field(default_factory=list)
    evidence_refs: list[str] | str = Field(default_factory=list)
    alternative_hypotheses: list[_ParsedAlternativeHypothesis] = Field(default_factory=list)
    uncertainty_notes: list[str] | str = Field(default_factory=list)
    insufficient_evidence: bool = False
    recommended_action: str = "investigate"
    recommendation_detail: str = ""
    risk: str = ""


SYSTEM_PROMPT = (
    "You are a senior Site Reliability Engineer acting as an incident "
    "investigator for AEGIS. You are given an incident, collector coverage status, "
    "and telemetry evidence items, each prefixed with an ID like [ev_1] along with "
    "its source, kind, service, and timestamp. "
    "Analyze ONLY the supplied evidence. Separate observed facts from hypotheses. "
    "Never invent metrics, log lines, timestamps, services, or evidence IDs. "
    "Support every hypothesis and conclusion by citing exact evidence IDs in `evidence_refs`. "
    "If evidence is missing, contradictory, or collectors errored/were unconfigured, "
    "report `insufficient_evidence: true` and explain the gaps in `uncertainty_notes`. "
    "Provide plausible `alternative_hypotheses` with their own supporting `evidence_refs` "
    "when multiple explanations could fit. "
    "Choose `rollback` when a recent deployment or commit introduced the fault, "
    "`scale` when pods/resources hit capacity or OOM limits, `restart` for stuck "
    "CrashLooping workloads without a recent code change, `config_change` for standalone "
    "tuning, and `investigate` when evidence is insufficient.\n\n"
    "Respond with ONLY a JSON object (no markdown fences) matching this schema:\n"
    "{\n"
    '  "summary": "one-sentence probable root cause",\n'
    '  "confidence": 0.0-1.0,\n'
    '  "contributing_factors": ["[ev_1] factor backed by evidence"],\n'
    '  "evidence_refs": ["ev_1", "ev_2"],\n'
    '  "alternative_hypotheses": [\n'
    '    {"statement": "...", "confidence": 0.25, "evidence_refs": ["ev_2"], "rationale": "..."}\n'
    "  ],\n"
    '  "uncertainty_notes": ["missing trace or log window if applicable"],\n'
    '  "insufficient_evidence": false,\n'
    '  "recommended_action": '
    '"rollback|scale|restart|config_change|investigate|none",\n'
    '  "recommendation_detail": "what the human should do",\n'
    '  "risk": "risk of the recommended action"\n'
    "}"
)

_INLINE_EV_RE = re.compile(r"\b(ev_[A-Za-z0-9_]+)\b")


def build_user_prompt(
    incident: Incident,
    evidence: list[Evidence],
    similar_incidents: list[SimilarIncident] | None = None,
    collector_statuses: list[CollectorOutcome] | None = None,
    trace_summary: TraceSummary | None = None,
    change_attribution: ChangeAttributionReport | None = None,
) -> str:
    lines: list[str] = []
    lines.append("## INCIDENT")
    lines.append(f"Title: {incident.title}")
    lines.append(f"Severity: {incident.severity.value}")
    if incident.service:
        lines.append(f"Service: {incident.service}")
    if incident.namespace:
        lines.append(f"Namespace: {incident.namespace}")
    lines.append(f"Onset/Reported At: {incident.created_at.isoformat()}")
    if incident.description:
        lines.append(f"Description: {incident.description}")

    if collector_statuses:
        lines.append("\n## COLLECTOR COVERAGE")
        for cs in collector_statuses:
            status_str = cs.status.value.upper()
            extra = f" ({cs.error})" if cs.error else ""
            lines.append(
                f"- {cs.source}: {status_str} "
                f"[findings={cs.findings_count}, anomalous={cs.anomalous_count}]{extra}"
            )

    if trace_summary is not None:
        lines.append("\n## DISTRIBUTED TRACE SUMMARY")
        if not trace_summary.backend_available:
            lines.append("- Tracing backend unavailable (do NOT fabricate trace details).")
        else:
            lines.append(
                f"- traces={trace_summary.total_traces}, spans={trace_summary.total_spans}, "
                f"error_traces={trace_summary.error_traces}, "
                f"slowest_span_ms={trace_summary.slowest_span_ms}, "
                f"max_db_latency_ms={trace_summary.max_db_latency_ms}"
            )
            if trace_summary.observed_service_edges:
                edges_str = ", ".join(
                    f"{a}->{b}" for a, b in trace_summary.observed_service_edges[:8]
                )
                lines.append(f"- observed_service_edges: {edges_str}")

    if change_attribution is not None and change_attribution.changes:
        lines.append("\n## CHANGE-AWARE TEMPORAL CORRELATION")
        lines.append(f"- Incident onset: {change_attribution.incident_onset_at.isoformat()}")
        lines.append(f"- Correlation summary: {change_attribution.summary}")
        for chg in change_attribution.changes[:8]:
            lines.append(
                f"- change={chg.change_id} ({chg.source}) | classification={chg.classification} | "
                f"temporal={chg.temporal_relation} | service_relation={chg.service_relation} | "
                f"commit_created={chg.commit_created_at.isoformat() if chg.commit_created_at else 'n/a'} | "
                f"commit_merged={chg.commit_merged_at.isoformat() if chg.commit_merged_at else 'n/a'} | "
                f"deployed_at={chg.deployed_at.isoformat() if chg.deployed_at else 'NOT_DEPLOYED'} | "
                f"services={chg.affected_services} | {chg.explanation}"
            )

    lines.append("\n## EVIDENCE")
    if not evidence:
        lines.append("(no evidence collected)")
    for ev in evidence:
        flag = " [ANOMALY]" if ev.anomalous else ""
        svc = ev.service or incident.service or "unspecified"
        ts = ev.timestamp.isoformat()
        lines.append(
            f"[{ev.id}] ({ev.source}/{ev.kind.value} | service={svc} | ts={ts}){flag} {ev.summary}"
        )
        if ev.detail:
            lines.append(f"   detail: {ev.detail}")
        if ev.raw:
            lines.append(f"   raw: {json.dumps(ev.raw, sort_keys=True)}")

    if similar_incidents:
        lines.append("\n## SIMILAR PAST INCIDENTS")
        for sim in similar_incidents:
            lines.append(
                f"- {sim.report_id} ({round(sim.similarity * 100)}% match): "
                f"{sim.incident_title} -> {sim.root_cause_summary} "
                f"[action: {sim.recommended_action.value}]"
            )

    lines.append("\nReturn the JSON object described in the system prompt.")
    return "\n".join(lines)


def _dedup_clean_refs(raw_refs: list[str] | str) -> list[str]:
    if isinstance(raw_refs, str):
        raw_refs = [raw_refs]
    dedup: list[str] = []
    seen: set[str] = set()
    for ref in raw_refs:
        cleaned = str(ref).strip().strip("[]")
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            dedup.append(cleaned)
    return dedup


def _partition_refs(
    refs: list[str], valid_evidence_ids: set[str] | None
) -> tuple[list[str], list[str]]:
    if valid_evidence_ids is None:
        return refs, []
    verified = [r for r in refs if r in valid_evidence_ids]
    unverified = [r for r in refs if r not in valid_evidence_ids]
    return verified, unverified


def parse_root_cause(
    text: str,
    valid_evidence_ids: set[str] | None = None,
    evidence: list[Evidence] | None = None,
    collector_statuses: list[CollectorOutcome] | None = None,
) -> RootCause:
    """Parse an LLM response into a Pydantic-validated, citation-audited RootCause."""
    data = _extract_json(text)
    if not data:
        return RootCause(
            summary="Undetermined root cause",
            confidence=0.0,
            insufficient_evidence=True,
            uncertainty_notes=["Model response could not be parsed as valid JSON."],
        )

    try:
        parsed = _ParsedRCAPayload.model_validate(data)
    except ValidationError:
        return RootCause(
            summary="Undetermined root cause",
            confidence=0.0,
            insufficient_evidence=True,
            uncertainty_notes=["Model JSON failed Pydantic schema validation."],
        )

    action_raw = str(parsed.recommended_action or "investigate").lower().strip()
    try:
        action = RemediationType(action_raw)
    except ValueError:
        action = RemediationType.INVESTIGATE

    try:
        confidence = float(parsed.confidence)
    except (TypeError, ValueError):
        confidence = 0.0
    confidence = max(0.0, min(1.0, confidence))

    factors = (
        [parsed.contributing_factors]
        if isinstance(parsed.contributing_factors, str)
        else [str(f) for f in parsed.contributing_factors]
    )
    uncertainty_notes = (
        [parsed.uncertainty_notes]
        if isinstance(parsed.uncertainty_notes, str)
        else [str(u).strip() for u in parsed.uncertainty_notes if str(u).strip()]
    )

    if valid_evidence_ids is None and evidence is not None:
        valid_evidence_ids = {e.id for e in evidence}

    dedup_refs = _dedup_clean_refs(parsed.evidence_refs)
    verified_refs, unverified_refs = _partition_refs(dedup_refs, valid_evidence_ids)

    # Also audit any inline [ev_*] references in contributing_factors.
    if valid_evidence_ids is not None:
        for factor in factors:
            for match in _INLINE_EV_RE.findall(factor):
                if match not in valid_evidence_ids and match not in unverified_refs:
                    unverified_refs.append(match)

    # Audit alternative hypotheses citations separately and aggregate unverified refs.
    alt_hypotheses: list[Hypothesis] = []
    for idx, alt in enumerate(parsed.alternative_hypotheses, start=2):
        stmt = alt.statement.strip()
        if not stmt:
            continue
        try:
            alt_conf = max(0.0, min(1.0, float(alt.confidence)))
        except (TypeError, ValueError):
            alt_conf = 0.0
        alt_clean = _dedup_clean_refs(alt.evidence_refs)
        alt_verified, alt_unverified = _partition_refs(alt_clean, valid_evidence_ids)
        for bad in alt_unverified:
            if bad not in unverified_refs:
                unverified_refs.append(bad)
        alt_hypotheses.append(
            Hypothesis(
                id=f"hyp_{idx}",
                statement=stmt,
                confidence=alt_conf,
                evidence_refs=alt_verified,
                unverified_refs=alt_unverified,
                status="alternative",
                rationale=alt.rationale.strip(),
            )
        )

    summary = str(parsed.summary or "Undetermined root cause").strip() or "Undetermined root cause"
    primary_hypothesis = Hypothesis(
        id="hyp_1",
        statement=summary,
        confidence=confidence,
        evidence_refs=verified_refs,
        unverified_refs=unverified_refs,
        status="primary",
        rationale=parsed.recommendation_detail.strip(),
    )
    hypotheses = [primary_hypothesis, *alt_hypotheses]

    # Build backend-verified ObservedFact objects directly from collected Evidence.
    evidence_by_id = {e.id: e for e in (evidence or [])}
    observed_facts: list[ObservedFact] = []
    for ref in verified_refs:
        ev = evidence_by_id.get(ref)
        if ev is not None:
            observed_facts.append(
                ObservedFact(
                    evidence_id=ev.id,
                    source=ev.source,
                    kind=ev.kind,
                    service=ev.service,
                    timestamp=ev.timestamp,
                    statement=ev.summary,
                    anomalous=ev.anomalous,
                )
            )

    total_cited = len(verified_refs) + len(unverified_refs)
    validity_rate = round(len(verified_refs) / total_cited, 4) if total_cited else 1.0
    citation_audit = CitationAudit(
        total_cited=total_cited,
        valid_count=len(verified_refs),
        rejected_count=len(unverified_refs),
        rejected_refs=list(unverified_refs),
        validity_rate=validity_rate,
        has_hallucinations=bool(unverified_refs),
    )

    insufficient = bool(parsed.insufficient_evidence)
    if unverified_refs:
        uncertainty_notes.append(
            "Backend citation verifier flagged and stripped unverified evidence refs: "
            + ", ".join(unverified_refs)
        )
    if collector_statuses:
        missing = [
            f"{c.source} ({c.status.value})"
            for c in collector_statuses
            if c.status in (CollectorStatus.UNCONFIGURED, CollectorStatus.ERROR)
        ]
        if missing:
            uncertainty_notes.append(
                "Partial telemetry coverage — unavailable collectors: " + ", ".join(missing)
            )
    if evidence is not None and len(evidence) == 0:
        insufficient = True
        uncertainty_notes.append("No telemetry evidence was collected.")
    elif confidence < 0.5:
        insufficient = True
        if not uncertainty_notes:
            uncertainty_notes.append("Diagnosis confidence is below 50% threshold.")

    # Deduplicate uncertainty notes preserving order.
    dedup_notes: list[str] = []
    for note in uncertainty_notes:
        if note and note not in dedup_notes:
            dedup_notes.append(note)

    return RootCause(
        summary=summary,
        confidence=confidence,
        contributing_factors=factors,
        evidence_refs=verified_refs,
        unverified_refs=unverified_refs,
        observed_facts=observed_facts,
        hypotheses=hypotheses,
        alternative_hypotheses=alt_hypotheses,
        uncertainty_notes=dedup_notes,
        insufficient_evidence=insufficient,
        citation_audit=citation_audit,
        recommended_action=action,
        recommendation_detail=str(parsed.recommendation_detail or "").strip(),
        risk=str(parsed.risk or "").strip(),
    )


def _extract_json(text: str) -> dict[str, Any]:
    text = text.strip()

    obj = _try_load(text)
    if obj is not None:
        return obj

    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fence:
        obj = _try_load(fence.group(1))
        if obj is not None:
            return obj

    for candidate in _iter_balanced_braces(text):
        obj = _try_load(candidate)
        if obj is not None:
            return obj

    return {}


def _try_load(candidate: str) -> dict[str, Any] | None:
    try:
        obj = json.loads(candidate)
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


def _iter_balanced_braces(text: str):
    """Yield each top-level ``{...}`` substring found in ``text``, in order."""
    depth = 0
    start = -1
    for i, ch in enumerate(text):
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            if depth > 0:
                depth -= 1
                if depth == 0 and start != -1:
                    yield text[start : i + 1]
                    start = -1
