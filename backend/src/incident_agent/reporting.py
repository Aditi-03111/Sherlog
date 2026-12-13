"""Render a :class:`Report` as a Markdown document.

Kept separate from ``cli.py`` so any face (CLI, API, Slack bot, ...) can
reuse the exact same rendering — mirrors the "one pipeline, multiple faces"
principle used for ``run_investigation()`` itself.
"""

from __future__ import annotations

from .models import Report


def report_to_markdown(report: Report) -> str:
    rc = report.root_cause
    incident = report.incident
    lines: list[str] = []

    lines.append(f"# Incident Report — {incident.title}")
    lines.append("")
    lines.append(f"- **Report ID:** `{report.id}`")
    lines.append(f"- **Generated:** {report.generated_at.isoformat()}")
    lines.append(f"- **Data origin:** {report.data_origin or report.mode}")
    if report.incident.incident_timestamp:
        lines.append(f"- **Reported onset:** {incident.reference_time.isoformat()}")
    lines.append(f"- **Mode:** {report.mode}")
    if report.is_demo:
        lines.append("- **Data Provenance:** DEMO / SYNTHETIC TELEMETRY")
    if report.duration_ms is not None:
        lines.append(f"- **Duration:** {report.duration_ms} ms")
    lines.append(f"- **Severity:** {incident.severity.value}")
    if incident.service:
        lines.append(f"- **Service:** {incident.service}")
    if report.affected_services:
        lines.append(f"- **Affected services:** {', '.join(report.affected_services)}")
    if incident.namespace:
        lines.append(f"- **Namespace:** {incident.namespace}")
    lines.append(
        f"- **Reasoning provider:** {report.provider} ({report.provider_status})"
    )
    if report.provider_error:
        lines.append(f"- **Provider error:** {report.provider_error}")
    lines.append(f"- **Approved:** {'Yes' if report.approved else 'No'}")
    lines.append("")

    if incident.description:
        lines.append("## Description")
        lines.append("")
        lines.append(incident.description)
        lines.append("")

    lines.append("## Timeline")
    lines.append("")
    for event in report.signal_timeline:
        ref = f" [`{event.evidence_id}`]" if event.evidence_id else ""
        lines.append(f"- {event.timestamp.isoformat()} · {event.label}{ref}")
    if report.timeline:
        for entry in report.timeline:
            lines.append(f"- {entry}")
    else:
        lines.append("_No timeline recorded._")
    lines.append("")

    lines.append("## Root Cause Hypotheses")
    lines.append("")
    lines.append(f"**{rc.summary}**")
    lines.append("")
    lines.append(f"- **Confidence:** {report.confidence_pct()}%")
    if rc.affected_services:
        lines.append(
            f"- **Affected services:** {', '.join(f'`{s}`' for s in rc.affected_services)}"
        )
    if rc.evidence_refs:
        refs = ", ".join(f"`{ref}`" for ref in rc.evidence_refs)
        lines.append(f"- **Evidence cited:** {refs}")
    lines.append(f"- **Recommended action:** {rc.recommended_action.value.upper()}")
    if rc.recommendation_detail:
        lines.append(f"- **Detail:** {rc.recommendation_detail}")
    if rc.risk:
        lines.append(f"- **Risk:** {rc.risk}")
    lines.append("")

    if rc.contributing_factors:
        lines.append("### Contributing Factors")
        lines.append("")
        for factor in rc.contributing_factors:
            lines.append(f"- {factor}")
        lines.append("")

    if rc.claim_mappings:
        lines.append("### Claim-Level Evidence Verification")
        lines.append("")
        if rc.citation_audit is not None:
            lines.append(
                f"- **Claim support rate:** {round(rc.citation_audit.claim_support_rate * 100)}% "
                f"(unsupported claims: {rc.citation_audit.unsupported_claims_count}, "
                f"weak citations: {rc.citation_audit.weak_citations_count})"
            )
        for cm in rc.claim_mappings:
            badge = "SUPPORTED" if cm.supported else "UNSUPPORTED / WEAK"
            sup = ", ".join(f"`{i}`" for i in cm.verified_support_ids) or "none"
            weak = (
                f" | mismatched: {', '.join(f'`{i}`' for i in cm.weak_or_mismatch_ids)}"
                if cm.weak_or_mismatch_ids
                else ""
            )
            lines.append(
                f"- **[{badge}]** ({cm.claim_type}) {cm.claim_text} — support: {sup}{weak}"
            )
        lines.append("")

    if rc.observed_facts:
        lines.append("### Verified Observed Facts")
        lines.append("")
        for fact in rc.observed_facts:
            svc = f" ({fact.service})" if fact.service else ""
            lines.append(
                f"- `{fact.evidence_id}` [{fact.source}{svc} @ {fact.timestamp.isoformat()}]: {fact.statement}"
            )
        lines.append("")

    if rc.alternative_hypotheses:
        lines.append("### Alternative Hypotheses")
        lines.append("")
        for hyp in rc.alternative_hypotheses:
            refs = ", ".join(f"`{r}`" for r in hyp.evidence_refs) or "none"
            lines.append(
                f"- ({round(hyp.confidence * 100)}%) {hyp.statement} [evidence: {refs}]"
            )
        lines.append("")

    if rc.contradictory_evidence:
        lines.extend(["### Contradictory / Non-Supporting Evidence", ""])
        for entry in rc.contradictory_evidence:
            lines.append(f"- `{entry.evidence_id}` · {entry.explanation}")
        lines.append("")

    if rc.uncertainty_notes or rc.insufficient_evidence:
        lines.append("### Uncertainty & Evidence Gaps")
        lines.append("")
        lines.append(
            f"- **Insufficient evidence flagged:** {'Yes' if rc.insufficient_evidence else 'No'}"
        )
        for note in rc.uncertainty_notes:
            lines.append(f"- {note}")
        lines.append("")

    if report.similar_incidents:
        lines.append("## Similar Past Incidents")
        lines.append("")
        lines.append("| Report ID | Title | Similarity | Root Cause | Action |")
        lines.append("| --- | --- | --- | --- | --- |")
        for s in report.similar_incidents:
            lines.append(
                f"| `{s.report_id}` | {s.incident_title} | "
                f"{round(s.similarity * 100)}% | {s.root_cause_summary} | "
                f"{s.recommended_action.value} |"
            )
        lines.append("")

    if report.collector_statuses:
        lines.append("## Collector Status")
        lines.append("")
        lines.append("| Collector | Status | Findings | Anomalous | Error |")
        lines.append("| --- | --- | --- | --- | --- |")
        for cs in report.collector_statuses:
            err = cs.error or "—"
            lines.append(
                f"| {cs.source} | {cs.status.value} | {cs.findings_count} | "
                f"{cs.anomalous_count} | {err} |"
            )
        lines.append("")

    if report.change_attribution and report.change_attribution.changes:
        ca = report.change_attribution
        lines.append("## Change-Aware Attribution")
        lines.append("")
        lines.append(f"- **Incident onset:** {ca.incident_onset_at.isoformat()}")
        if ca.upstream_services or ca.downstream_services:
            lines.append(
                f"- **Topology:** upstream={', '.join(ca.upstream_services) or 'none'} | "
                f"downstream={', '.join(ca.downstream_services) or 'none'}"
            )
        lines.append(f"- **Summary:** {ca.summary}")
        lines.append("")
        lines.append("| Change | Source | Classification | Relation (Direction) | Deployed At | Services |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for chg in ca.changes:
            dep_str = chg.deployed_at.isoformat() if chg.deployed_at else "NOT DEPLOYED"
            svcs = ", ".join(chg.affected_services) or "—"
            lines.append(
                f"| `{chg.change_id}` | {chg.source} | {chg.classification} | "
                f"{chg.service_relation} ({chg.dependency_direction}) | {dep_str} | {svcs} |"
            )
        lines.append("")

    if report.trace_summary and report.trace_summary.backend_available:
        ts = report.trace_summary
        lines.append("## Distributed Trace Summary")
        lines.append("")
        lines.append(
            f"- **Traces:** {ts.total_traces} | **Spans:** {ts.total_spans} | "
            f"**Errors:** {ts.error_traces} | **Max Span:** {ts.slowest_span_ms} ms | "
            f"**Max DB Latency:** {ts.max_db_latency_ms} ms"
        )
        if ts.observed_service_edges:
            edges = ", ".join(f"`{a} -> {b}`" for a, b in ts.observed_service_edges)
            lines.append(f"- **Observed Call Edges:** {edges}")
        lines.append("")

    if report.validation_report:
        vr = report.validation_report
        lines.append("## Aegis Validate — Regression Verification")
        lines.append("")
        lines.append(f"- **Status:** {vr.status.upper()}")
        lines.append(f"- **Proposed Fix:** {vr.proposed_fix.title}")
        if vr.linked_evidence_refs or vr.linked_change_id:
            ev_links = ", ".join(f"`{r}`" for r in vr.linked_evidence_refs) or "none"
            lines.append(
                f"- **Linked Evidence / Change:** {ev_links}"
                + (f" (`{vr.linked_change_id}`)" if vr.linked_change_id else "")
            )
        lines.append(
            f"- **Workspace checks:** {vr.passed_count} passed, {vr.failed_count} failed, "
            f"{vr.skipped_count} skipped, {vr.incomplete_count} incomplete ({vr.total_duration_ms} ms)"
        )
        if vr.before_after_comparison:
            comparison = vr.before_after_comparison
            source = "Supplied baseline" if comparison.baseline_source == "supplied" else "Previous run"
            lines.append(f"- **{source}:** {comparison.summary}")
        if vr.payment_checkout:
            checkout = vr.payment_checkout
            lines.append(f"- **Isolated payment replay:** {checkout.status.upper()}")
            for label, check in (
                ("During incident", checkout.before),
                ("Frontend rollback control", checkout.frontend_rollback),
                ("Restore database pool", checkout.after),
            ):
                if check:
                    completed = sum(window.completed for window in check.windows)
                    attempted = sum(window.attempted for window in check.windows)
                    lines.append(f"  - {label} · {completed}/{attempted} successful checkouts")
        for warning in vr.warnings:
            lines.append(f"- {warning}")
        lines.append(f"- **Selection Mode:** {vr.selection.selection_mode}")
        lines.append(f"- **Caveat:** {vr.disclaimer}")
        lines.append("")

    if report.remediation_plan:
        rp = report.remediation_plan
        lines.append("## Aegis Remediate — Human-Controlled Recovery Plan")
        lines.append("")
        lines.append(f"- **Plan:** {rp.title} (`{rp.allowlisted_action or 'read-only'}`)")
        lines.append(
            f"- **Approval:** {rp.approval_status.upper()}"
            + (f" by `{rp.approved_by}` at {rp.approved_at.isoformat()}" if rp.approved_by and rp.approved_at else "")
        )
        lines.append(f"- **Validation Status:** {rp.validation_status.upper()}")
        if rp.validation_warning:
            lines.append(f"- **Validation Warning:** {rp.validation_warning}")
        lines.append(f"- **Execution Status:** {rp.execution_status}")
        if rp.execution_outcome:
            lines.append(f"- **Outcome:** {rp.execution_outcome}")
        lines.append("")

    if report.evidence:
        lines.append("## Evidence")
        lines.append("")
        lines.append("| ID | Source | Kind | Anomalous | Summary |")
        lines.append("| --- | --- | --- | --- | --- |")
        for e in report.evidence:
            flag = "[!] Yes" if e.anomalous else "No"
            lines.append(
                f"| `{e.id}` | {e.source} | {e.kind.value} | {flag} | {e.summary} |"
            )
        lines.append("")

    lines.append("---")
    lines.append("")
    lines.append("_Human approval required — nothing was executed automatically._")
    lines.append("")

    return "\n".join(lines)
