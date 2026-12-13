"""Change-aware temporal correlation, service dependency mapping, and trace synthesis."""

from __future__ import annotations

import json
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Literal, Optional

from ..collectors.jaeger import extract_trace_summary
from ..models import (
    ChangeAttributionReport,
    ChangeRecord,
    CollectorOutcome,
    Evidence,
    EvidenceKind,
    Incident,
    Severity,
    TraceSummary,
)

# Default directed cloud-native service dependencies: (caller, callee).
DEFAULT_SERVICE_DEPENDENCIES: list[tuple[str, str]] = [
    ("frontend", "edge-gateway"),
    ("edge-gateway", "api"),
    ("api", "checkout"),
    ("api", "payment-service"),
    ("api", "payments"),
    ("api", "orders"),
    ("api", "auth"),
    ("checkout", "payment-service"),
    ("checkout", "payments"),
    ("checkout", "checkout-worker"),
    ("checkout", "postgres"),
    ("checkout", "redis"),
    ("checkout-worker", "postgres"),
    ("checkout-worker", "redis"),
    ("payment-service", "payments"),
    ("payment-service", "postgres"),
    ("payments", "postgres"),
    ("orders", "postgres"),
]


def _parse_dt(value: object) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


class ServiceDependencyGraph:
    """Directed dependency graph (caller -> downstream dependency)."""

    def __init__(self, edges: Iterable[tuple[str, str]] = ()) -> None:
        self._adj: dict[str, set[str]] = {}
        self._rev_adj: dict[str, set[str]] = {}
        self.edges: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for src, dst in [*DEFAULT_SERVICE_DEPENDENCIES, *edges]:
            s = src.strip().lower()
            d = dst.strip().lower()
            if not s or not d or s == d:
                continue
            if (s, d) not in seen:
                seen.add((s, d))
                self.edges.append((s, d))
                self._adj.setdefault(s, set()).add(d)
                self._rev_adj.setdefault(d, set()).add(s)

    def downstream_services(self, service: str) -> set[str]:
        """Return all transitive downstream dependencies of ``service``."""
        start = service.strip().lower()
        visited: set[str] = set()
        queue = deque(self._adj.get(start, ()))
        while queue:
            cur = queue.popleft()
            if cur in visited:
                continue
            visited.add(cur)
            queue.extend(self._adj.get(cur, ()))
        return visited

    def upstream_services(self, service: str) -> set[str]:
        """Return all transitive upstream callers depending on ``service``."""
        start = service.strip().lower()
        visited: set[str] = set()
        queue = deque(self._rev_adj.get(start, ()))
        while queue:
            cur = queue.popleft()
            if cur in visited:
                continue
            visited.add(cur)
            queue.extend(self._rev_adj.get(cur, ()))
        return visited

    def dependency_distance(self, source: str, target: str) -> Optional[int]:
        """Return shortest directed hop distance from ``source`` to ``target``."""
        src = source.strip().lower()
        dst = target.strip().lower()
        if not src or not dst:
            return None
        if src == dst:
            return 0
        visited: set[str] = {src}
        queue: deque[tuple[str, int]] = deque((nxt, 1) for nxt in self._adj.get(src, ()))
        while queue:
            cur, dist = queue.popleft()
            if cur == dst:
                return dist
            if cur in visited:
                continue
            visited.add(cur)
            for nxt in self._adj.get(cur, ()):
                if nxt not in visited:
                    queue.append((nxt, dist + 1))
        return None

    def classify_relation(
        self, suspected_service: Optional[str], affected_services: list[str]
    ) -> str:
        """Classify whether ``affected_services`` impact ``suspected_service``."""
        relation, _, _ = self.classify_relation_with_direction(
            suspected_service, affected_services
        )
        return relation

    def classify_relation_with_direction(
        self, suspected_service: Optional[str], affected_services: list[str]
    ) -> tuple[str, Literal["direct", "downstream", "upstream", "unrelated"], Optional[int]]:
        """Classify relation, causal direction, and hop distance."""
        if not suspected_service or not affected_services:
            return "unrelated", "unrelated", None
        target = suspected_service.strip().lower()
        normalized = [s.strip().lower() for s in affected_services if s and s.strip()]
        if target in normalized:
            return "direct", "direct", 0
        downstream = self.downstream_services(target)
        down_hops = [
            d for svc in normalized if svc in downstream and (d := self.dependency_distance(target, svc)) is not None
        ]
        if down_hops:
            return "dependency", "downstream", min(down_hops)
        upstream = self.upstream_services(target)
        up_hops = [
            d for svc in normalized if svc in upstream and (d := self.dependency_distance(svc, target)) is not None
        ]
        if up_hops:
            return "unrelated", "upstream", min(up_hops)
        return "unrelated", "unrelated", None


def _resolve_incident_onset(incident: Incident, evidence: list[Evidence]) -> datetime:
    if incident.incident_timestamp is not None:
        return incident.reference_time
    explicit = _parse_dt((incident.labels or {}).get("incident_onset_at"))
    if explicit is not None:
        return explicit

    onset = incident.reference_time

    for ev in evidence:
        if ev.source == "alertmanager" and ev.anomalous and (
            not incident.service or ev.service == incident.service
        ):
            starts_at = _parse_dt((ev.raw or {}).get("startsAt"))
            if starts_at is not None and (onset - starts_at).total_seconds() > 5.0:
                onset = starts_at
    return onset


def _collect_telemetry_support(
    change_raw: dict,
    affected_services: list[str],
    evidence: list[Evidence],
    trace_summary: Optional[TraceSummary],
) -> list[str]:
    support: list[str] = []
    affected_low = {s.lower() for s in affected_services}

    # Check matching anomalous metrics, logs, k8s events, and CI builds
    for ev in evidence:
        if ev.kind == EvidenceKind.DEPLOYMENT or not ev.anomalous:
            continue
        ev_svc = (ev.service or "").lower()
        if ev_svc and ev_svc in affected_low:
            support.append(f"[{ev.id}] anomalous {ev.source} signal on {ev.service}")
        elif ev.kind == EvidenceKind.TRACE:
            raw_spans = (ev.raw or {}).get("spans") or []
            if any(
                str(sp.get("service_name", "")).lower() in affected_low and sp.get("error")
                for sp in raw_spans
                if isinstance(sp, dict)
            ):
                support.append(f"[{ev.id}] error trace span traverses {', '.join(affected_services)}")

    # Check config/diff keyword correlation against log/metric text
    config_text = " ".join(
        [
            " ".join(str(x) for x in (change_raw.get("config_changes") or [])),
            str(change_raw.get("code_diff") or ""),
            str(change_raw.get("message") or change_raw.get("title") or ""),
        ]
    ).lower()
    telemetry_text = " ".join(
        f"{e.summary} {e.detail or ''}"
        for e in evidence
        if e.kind != EvidenceKind.DEPLOYMENT and e.anomalous
    ).lower()
    for kw in ("pool", "sqlalchemy", "memory", "limit", "timeout", "oom", "cache", "db"):
        if kw in config_text and kw in telemetry_text:
            support.append(f"diff/config matches anomalous telemetry keyword '{kw}'")

    if trace_summary and trace_summary.max_db_latency_ms > 500 and "pool" in config_text:
        support.append(
            f"trace DB latency ({trace_summary.max_db_latency_ms}ms) aligns with pool config change"
        )

    return list(dict.fromkeys(support))


def _parse_edges_payload(raw: object) -> list[tuple[str, str]]:
    edges: list[tuple[str, str]] = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, (list, tuple)) and len(item) == 2:
                edges.append((str(item[0]), str(item[1])))
            elif isinstance(item, str) and "->" in item:
                a, b = item.split("->", 1)
                edges.append((a, b))
    elif isinstance(raw, dict):
        # Accept {"dependencies": ...} wrapper or adjacency {"caller": ["callee", ...]}
        if "dependencies" in raw and isinstance(raw["dependencies"], (list, dict)):
            return _parse_edges_payload(raw["dependencies"])
        for caller, callees in raw.items():
            if isinstance(callees, list):
                for callee in callees:
                    edges.append((str(caller), str(callee)))
            elif isinstance(callees, str):
                edges.append((str(caller), callees))
    return edges


def load_configured_service_dependencies(
    service_dependencies_json: Optional[str] = None,
    topology_file: Optional[str] = None,
) -> list[tuple[str, str]]:
    """Load extra service dependency edges from config JSON or a topology file."""
    edges: list[tuple[str, str]] = []
    if topology_file:
        path = Path(topology_file)
        if path.is_file():
            try:
                edges.extend(_parse_edges_payload(json.loads(path.read_text(encoding="utf-8"))))
            except (OSError, ValueError):
                pass
    if service_dependencies_json:
        try:
            edges.extend(_parse_edges_payload(json.loads(service_dependencies_json)))
        except ValueError:
            # Also allow comma-separated "a->b,b->c" shorthand.
            edges.extend(_parse_edges_payload([p.strip() for p in service_dependencies_json.split(",")]))
    return edges


def _extract_k8s_dependency_edges(evidence: list[Evidence]) -> list[tuple[str, str]]:
    edges: list[tuple[str, str]] = []
    for ev in evidence:
        if ev.source != "kubernetes" or not ev.raw:
            continue
        raw_edges = ev.raw.get("dependency_edges")
        if isinstance(raw_edges, list):
            for pair in raw_edges:
                if isinstance(pair, (list, tuple)) and len(pair) == 2:
                    edges.append((str(pair[0]), str(pair[1])))
    return edges


def correlate_changes(
    incident: Incident,
    evidence: list[Evidence],
    collector_statuses: list[CollectorOutcome] | None = None,
    trace_summary: Optional[TraceSummary] = None,
    extra_edges: Iterable[tuple[str, str]] = (),
) -> ChangeAttributionReport:
    """Evaluate commits, deployments, and K8s rollouts against onset time and dependencies."""
    collector_statuses = collector_statuses or []
    if trace_summary is None:
        trace_summary = extract_trace_summary(evidence, collector_statuses)

    k8s_edges = _extract_k8s_dependency_edges(evidence)
    custom_edges: list[tuple[str, str]] = list(extra_edges)
    raw_deps = (incident.labels or {}).get("dependencies", "")
    if raw_deps:
        for pair in raw_deps.split(","):
            if "->" in pair:
                a, b = pair.split("->", 1)
                custom_edges.append((a, b))

    graph = ServiceDependencyGraph(
        edges=[*trace_summary.observed_service_edges, *k8s_edges, *custom_edges]
    )
    onset = _resolve_incident_onset(incident, evidence)
    suspected_service = incident.service

    changes: list[ChangeRecord] = []
    innocent_deployments: list[str] = []
    post_onset_deployments: list[str] = []
    unconfirmed_commits: list[str] = []

    for idx, ev in enumerate(evidence, start=1):
        if ev.kind != EvidenceKind.DEPLOYMENT:
            continue
        raw = dict(ev.raw or {})
        commit_sha = raw.get("commit_sha") or raw.get("sha")
        deployment_id = raw.get("deployment_id")
        rollout_rev = raw.get("rollout_revision")
        change_id = str(
            deployment_id
            or (f"rev_{rollout_rev}" if rollout_rev else None)
            or commit_sha
            or f"chg_{idx}"
        )

        affected_services = [
            str(s) for s in (raw.get("affected_services") or []) if str(s).strip()
        ]
        if not affected_services and ev.service:
            affected_services = [ev.service]

        commit_created_at = _parse_dt(raw.get("commit_created_at") or raw.get("date"))
        commit_merged_at = _parse_dt(raw.get("commit_merged_at"))
        deployed_at = _parse_dt(raw.get("deployed_at"))

        service_relation, dep_direction, dep_hops = graph.classify_relation_with_direction(
            suspected_service, affected_services
        )
        if not suspected_service and affected_services:
            service_relation, dep_direction, dep_hops = "direct", "direct", 0

        support = _collect_telemetry_support(
            raw, affected_services, evidence, trace_summary
        )

        # Temporal correlation (explicitly NEVER treat commit_created_at as deployed_at)
        if deployed_at is None:
            temporal_relation = "commit_not_deployed"
            classification = "commit_not_deployed"
            score = 0.15
            explanation = (
                "Git commit exists without a confirmed deployment or Kubernetes rollout "
                "timestamp; commit creation time is not treated as proof of deployment."
            )
            unconfirmed_commits.append(change_id)
        else:
            delta_min = (onset - deployed_at).total_seconds() / 60.0
            if delta_min < 0:
                temporal_relation = "post_onset"
                classification = "post_onset_unrelated"
                score = 0.05
                explanation = (
                    f"Deployed {abs(round(delta_min, 1))}m AFTER incident onset "
                    f"({deployed_at.isoformat()} > {onset.isoformat()}); excluded as trigger."
                )
                post_onset_deployments.append(change_id)
            elif delta_min > 120.0:
                temporal_relation = "stale_pre_onset"
                classification = "stale_deployment"
                score = 0.1
                explanation = (
                    f"Deployed {round(delta_min, 1)}m before onset (>120m window); "
                    "unlikely immediate trigger."
                )
            else:
                temporal_relation = "pre_onset_window"
                if service_relation == "unrelated":
                    classification = "innocent_unrelated_service"
                    score = 0.1
                    dir_note = (
                        f"an upstream caller ({dep_hops}-hop upstream, not a downstream dependency)"
                        if dep_direction == "upstream"
                        else "not in the dependency path"
                    )
                    explanation = (
                        f"Deployed {round(max(0.0, delta_min), 1)}m before onset to "
                        f"{', '.join(affected_services) or 'unrelated service'}, which is "
                        f"{dir_note} of '{suspected_service}'."
                    )
                    innocent_deployments.append(change_id)
                elif service_relation == "direct":
                    classification = "likely_culprit" if support else "pre_onset_no_telemetry"
                    score = round(min(0.98, 0.78 + 0.07 * len(support)), 2) if support else 0.3
                    explanation = (
                        f"Deployed {round(max(0.0, delta_min), 1)}m before onset directly to "
                        f"suspected service '{suspected_service}'"
                        + (f" with telemetry match ({'; '.join(support[:2])})." if support else ", with no corroborating fault telemetry.")
                    )
                else:
                    classification = (
                        "likely_culprit"
                        if support
                        else "possible_dependency_contributor"
                    )
                    score = round(min(0.92, 0.62 + 0.08 * len(support)), 2)
                    hop_desc = (
                        f"{dep_hops}-hop indirect downstream dependency"
                        if dep_hops and dep_hops > 1
                        else "downstream dependency"
                    )
                    explanation = (
                        f"Deployed {round(max(0.0, delta_min), 1)}m before onset to {hop_desc} "
                        f"{', '.join(affected_services)} of '{suspected_service}'."
                    )

        # Synchronize the Evidence item's anomaly flag with correlation truth.
        is_suspect = classification in (
            "likely_culprit",
            "possible_dependency_contributor",
        )
        ev.anomalous = is_suspect
        ev.severity = Severity.HIGH if is_suspect else Severity.INFO
        if ev.detail:
            if f"[{classification}]" not in ev.detail:
                ev.detail = f"{ev.detail} | [{classification}] {explanation}"
        else:
            ev.detail = f"[{classification}] {explanation}"

        changes.append(
            ChangeRecord(
                change_id=change_id,
                source=ev.source,
                evidence_id=ev.id,
                commit_sha=str(commit_sha) if commit_sha else None,
                deployment_id=str(deployment_id) if deployment_id else None,
                rollout_revision=str(rollout_rev) if rollout_rev else None,
                pr_number=raw.get("pr"),
                message=str(raw.get("message") or raw.get("title") or ev.summary),
                changed_files=[str(f) for f in (raw.get("changed_files") or [])],
                code_diff=raw.get("code_diff"),
                config_changes=[str(c) for c in (raw.get("config_changes") or [])],
                affected_services=affected_services,
                commit_created_at=commit_created_at,
                commit_merged_at=commit_merged_at,
                deployed_at=deployed_at,
                incident_onset_at=onset,
                temporal_relation=temporal_relation,
                service_relation=service_relation,
                dependency_direction=dep_direction,
                telemetry_support=support,
                classification=classification,
                correlation_score=score,
                explanation=explanation,
            )
        )

    changes.sort(key=lambda c: c.correlation_score, reverse=True)
    top_suspect = next(
        (
            c.change_id
            for c in changes
            if c.classification in ("likely_culprit", "possible_dependency_contributor")
        ),
        None,
    )

    if top_suspect:
        top = next(c for c in changes if c.change_id == top_suspect)
        summary = (
            f"Change '{top_suspect}' classified as {top.classification} "
            f"(score={top.correlation_score}): {top.explanation}"
        )
    elif changes:
        summary = (
            f"Evaluated {len(changes)} change(s); none matched pre-onset dependency "
            f"criteria (innocent={len(innocent_deployments)}, "
            f"post_onset={len(post_onset_deployments)}, "
            f"unconfirmed={len(unconfirmed_commits)})."
        )
    else:
        summary = "No commit or deployment records collected for temporal correlation."

    upstream_svcs = sorted(graph.upstream_services(suspected_service)) if suspected_service else []
    downstream_svcs = sorted(graph.downstream_services(suspected_service)) if suspected_service else []

    return ChangeAttributionReport(
        incident_onset_at=onset,
        suspected_service=suspected_service,
        suspected_change_id=top_suspect,
        changes=changes,
        innocent_deployments=innocent_deployments,
        post_onset_deployments=post_onset_deployments,
        unconfirmed_commits=unconfirmed_commits,
        dependency_edges=graph.edges,
        upstream_services=upstream_svcs,
        downstream_services=downstream_svcs,
        summary=summary,
    )
