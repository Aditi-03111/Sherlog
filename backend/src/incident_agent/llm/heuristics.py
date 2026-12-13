"""Rule-based (offline) root-cause reasoning.

Used by the ``mock`` LLM provider when ``MOCK_MODE=true`` or when running the
explicit deterministic baseline. Produces observed facts, evidence-linked
hypotheses, alternative hypotheses, and uncertainty notes.
"""

from __future__ import annotations

from ..models import (
    ChangeAttributionReport,
    CitationAudit,
    CollectorOutcome,
    CollectorStatus,
    ContradictoryEvidence,
    Evidence,
    EvidenceKind,
    Hypothesis,
    Incident,
    ObservedFact,
    RemediationType,
    RootCause,
)
from .prompts import verify_claim_evidence_mappings


def heuristic_root_cause(
    incident: Incident,
    evidence: list[Evidence],
    collector_statuses: list[CollectorOutcome] | None = None,
    change_attribution: ChangeAttributionReport | None = None,
) -> RootCause:
    anomalies = [e for e in evidence if e.anomalous]
    text_blob = " ".join(
        f"{e.summary} {e.detail or ''}" for e in anomalies
    ).lower()

    if change_attribution is not None:
        has_recent_deploy = change_attribution.suspected_change_id is not None
    else:
        has_recent_deploy = any(
            e.kind == EvidenceKind.DEPLOYMENT and e.anomalous for e in evidence
        )
    has_ci_failure = any(
        e.kind == EvidenceKind.CI_CD and e.anomalous for e in evidence
    )
    db_signal = any(
        kw in text_blob for kw in ("database", "db timeout", "connection pool", "sql")
    )
    oom_signal = any(
        kw in text_blob
        for kw in (
            "oomkill",
            "oom-kill",
            "oom killer",
            "out of memory",
            "memoryerror",
            "exit code 137",
            "exit_code=137",
        )
    )
    crashloop_signal = "crashloop" in text_blob or "crash loop" in text_blob
    latency_signal = "latency" in text_blob or "slow" in text_blob or "timeout" in text_blob

    factors = [f"[{e.id}] {e.summary}" for e in anomalies] or [
        "No clear anomaly detected in the collected evidence"
    ]
    refs = [e.id for e in anomalies]

    observed_facts = [
        ObservedFact(
            evidence_id=e.id,
            source=e.source,
            kind=e.kind,
            service=e.service or incident.service,
            timestamp=e.timestamp,
            statement=e.summary,
            anomalous=e.anomalous,
        )
        for e in anomalies
    ]

    affected_services: list[str] = []
    if incident.service:
        affected_services.append(incident.service)
    if change_attribution and change_attribution.downstream_services:
        for svc in change_attribution.downstream_services:
            if svc and svc not in affected_services:
                affected_services.append(svc)
    for e in anomalies:
        if e.service and e.service not in affected_services:
            affected_services.append(e.service)

    contradictory_evidence: list[ContradictoryEvidence] = []
    contradictory_refs: list[str] = []
    for e in evidence:
        if not e.anomalous:
            contradictory_evidence.append(ContradictoryEvidence(
                evidence_id=e.id, explanation=e.summary[:1200],
            ))
            contradictory_refs.append(e.id)

    uncertainty_notes: list[str] = []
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

    def _build(
        summary: str,
        confidence: float,
        action: RemediationType,
        detail: str,
        risk: str,
        alts: list[Hypothesis] | None = None,
        insufficient: bool = False,
    ) -> RootCause:
        primary = Hypothesis(
            id="hyp_1",
            statement=summary,
            confidence=confidence,
            evidence_refs=refs,
            status="primary",
            rationale=detail,
        )
        alt_list = alts or []
        rc = RootCause(
            summary=summary,
            confidence=confidence,
            affected_services=affected_services,
            contributing_factors=factors,
            evidence_refs=refs,
            unverified_refs=[],
            contradictory_evidence=contradictory_evidence,
            contradictory_evidence_refs=contradictory_refs,
            observed_facts=observed_facts,
            hypotheses=[primary, *alt_list],
            alternative_hypotheses=alt_list,
            uncertainty_notes=list(uncertainty_notes),
            insufficient_evidence=insufficient,
            citation_audit=CitationAudit(
                total_cited=len(refs),
                valid_count=len(refs),
                rejected_count=0,
                rejected_refs=[],
                validity_rate=1.0,
                has_hallucinations=False,
            ),
            recommended_action=action,
            recommendation_detail=detail,
            risk=risk,
        )
        mappings, enriched_audit, claim_warnings = verify_claim_evidence_mappings(
            rc, evidence, incident_id=incident.id
        )
        rc.claim_mappings = mappings
        rc.citation_audit = enriched_audit
        for w in claim_warnings:
            if w not in rc.uncertainty_notes:
                rc.uncertainty_notes.append(w)
        return rc

    # ---- Decision tree (ordered by specificity) ----
    if has_recent_deploy and (db_signal or latency_signal):
        suspect = next(
            (change for change in change_attribution.changes
             if change.change_id == change_attribution.suspected_change_id),
            None,
        ) if change_attribution else None
        pool_change = (suspect.pool_size_change() or suspect.pool_size_change("DB_POOL_SIZE")) if suspect and db_signal else None
        deploy_refs = [
            e.id for e in anomalies if e.kind == EvidenceKind.DEPLOYMENT
        ]
        other_refs = [e.id for e in anomalies if e.kind != EvidenceKind.DEPLOYMENT]
        alts = []
        if other_refs:
            alts.append(
                Hypothesis(
                    id="hyp_2",
                    statement=(
                        "Upstream traffic surge or downstream database saturation "
                        "coinciding with the rollout window."
                    ),
                    confidence=0.35,
                    evidence_refs=other_refs,
                    status="alternative",
                    rationale="Latency/timeout signals exist independently of commit diff.",
                )
            )
        if not deploy_refs:
            deploy_refs = refs
        return _build(
            summary=(
                f"The deployment likely exhausted database connections by reducing the pool "
                f"from {pool_change[0]} to {pool_change[1]}, consistent with checkout timeouts."
                if pool_change and pool_change[1] < pool_change[0] else
                "A recent deployment likely introduced a regression "
                "(configuration or code change) that degraded the service."
            ),
            confidence=0.9,
            action=RemediationType.ROLLBACK,
            detail=(
                "Roll back to the previous known-good release and confirm "
                "the symptom clears, then investigate the diff."
            ),
            risk="Low — rolling back to a previously validated version.",
            alts=alts,
        )

    if oom_signal:
        alts = [
            Hypothesis(
                id="hyp_2",
                statement="Unbounded memory leak or payload growth triggered by a recent release.",
                confidence=0.42,
                evidence_refs=refs,
                status="alternative",
                rationale="OOMKilled (exit 137) can stem from either tight limits or a code leak.",
            )
        ]
        return _build(
            summary="Pods are being OOM-killed due to insufficient memory limits.",
            confidence=0.82,
            action=RemediationType.SCALE,
            detail=(
                "Increase the memory limit/request for the affected workload "
                "or scale out replicas, then profile memory usage."
            ),
            risk="Low-medium — raises resource consumption on the cluster.",
            alts=alts,
        )

    if crashloop_signal:
        return _build(
            summary="One or more pods are in CrashLoopBackOff and failing to start.",
            confidence=0.78,
            action=RemediationType.RESTART,
            detail=(
                "Inspect the crashing container's logs and readiness probe, "
                "fix the startup error, then restart the deployment."
            ),
            risk="Low — restart affects only the already-failing workload.",
        )

    if has_ci_failure:
        return _build(
            summary="A CI/CD build failed. Its deployment and impact still need verification.",
            confidence=0.4,
            action=RemediationType.INVESTIGATE,
            detail=(
                "Check the build record against deployment metadata and incident telemetry."
            ),
            risk="Investigation only.",
            insufficient=True,
        )

    if db_signal:
        return _build(
            summary="A database dependency appears degraded (timeouts/pool exhaustion).",
            confidence=0.65,
            action=RemediationType.INVESTIGATE,
            detail=(
                "Check database connection pool sizing, slow queries and "
                "DB-side resource saturation."
            ),
            risk="N/A — investigation only.",
        )

    if anomalies:
        uncertainty_notes.append(
            "Multiple anomalies observed without a single conclusive deployment or fault signature."
        )
        return _build(
            summary=(
                "Multiple anomalies detected but no single dominant cause; "
                "manual correlation needed."
            ),
            confidence=0.45,
            action=RemediationType.INVESTIGATE,
            detail=(
                "Correlate the flagged anomalies on a shared timeline to "
                "isolate the trigger."
            ),
            risk="N/A — investigation only.",
            insufficient=True,
        )

    uncertainty_notes.append("No anomalous telemetry signals were detected across active collectors.")
    return _build(
        summary="No anomalies detected in the collected evidence.",
        confidence=0.2,
        action=RemediationType.INVESTIGATE,
        detail=(
            "Broaden the evidence window or add more data sources; the "
            "current signals look nominal."
        ),
        risk="N/A — investigation only.",
        insufficient=True,
    )
