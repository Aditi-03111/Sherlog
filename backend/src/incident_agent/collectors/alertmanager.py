"""Alertmanager active-alerts collector."""

from __future__ import annotations

from ..models import Evidence, EvidenceKind, Incident, Severity
from .base import Collector

#: Alertmanager severities that should be treated as anomalous findings.
_ANOMALOUS_SEVERITIES = {"critical", "warning", "page"}


class AlertmanagerCollector(Collector):
    name = "alertmanager"

    def available(self) -> bool:
        return bool(self.settings.alertmanager_url)

    def _mock(self, incident: Incident) -> list[Evidence]:
        service = incident.service or "api"
        return [
            Evidence(
                source=self.name,
                kind=EvidenceKind.OTHER,
                summary=f"Firing alert 'HighLatency' for service '{service}'.",
                detail=(
                    "labels: severity=critical, service="
                    f"{service} | annotations: p99 latency above SLO for 5m"
                ),
                severity=Severity.CRITICAL,
                anomalous=True,
                raw={"alertname": "HighLatency", "status": "firing", "severity": "critical"},
            ),
            Evidence(
                source=self.name,
                kind=EvidenceKind.OTHER,
                summary="Alert 'DeploymentRolloutStuck' resolved 3 minutes ago.",
                severity=Severity.INFO,
                anomalous=False,
                raw={"alertname": "DeploymentRolloutStuck", "status": "resolved"},
            ),
        ]

    def _collect_live(self, incident: Incident) -> list[Evidence]:
        import httpx  # lazy

        base = self.settings.alertmanager_url.rstrip("/")
        timeout = float(getattr(self.settings, "collector_timeout_seconds", 10.0))
        from .base import local_fixture_options

        with httpx.Client(**local_fixture_options(base), timeout=timeout) as client:
            resp = self._http_get(
                client, f"{base}/api/v2/alerts", params={"active": "true"}
            )
            alerts = resp.json()

        if not alerts:
            return [
                Evidence(
                    source=self.name,
                    kind=EvidenceKind.OTHER,
                    summary="No active Alertmanager alerts firing.",
                    severity=Severity.INFO,
                    anomalous=False,
                    raw={"active_alerts": 0},
                )
            ]

        evidence: list[Evidence] = []
        for alert in alerts:
            labels = alert.get("labels", {}) or {}
            annotations = alert.get("annotations", {}) or {}
            status = (alert.get("status", {}) or {}).get("state", "unknown")
            alertname = labels.get("alertname", "unknown")
            severity_label = labels.get("severity", "info").lower()
            target_svc = labels.get("service") or labels.get("app")
            namespace = labels.get("namespace")
            if incident.service and target_svc and target_svc != incident.service:
                continue
            if incident.namespace and namespace and namespace != incident.namespace:
                continue
            service_match = bool(incident.service and target_svc == incident.service)
            firing = status == "active"
            anomalous = firing and severity_label in _ANOMALOUS_SEVERITIES

            summary = f"Alert '{alertname}' is {status}"
            if target_svc:
                summary += f" (service: {target_svc})"
            detail = annotations.get("description") or annotations.get("summary")

            evidence.append(
                Evidence(
                    source=self.name,
                    kind=EvidenceKind.OTHER,
                    service=target_svc or incident.service,
                    summary=summary,
                    detail=detail,
                    severity=Severity.CRITICAL if anomalous else Severity.INFO,
                    anomalous=anomalous,
                    raw={
                        "alertname": alertname,
                        "status": status,
                        "labels": labels,
                        "service_match": service_match,
                        "startsAt": alert.get("startsAt"),
                    },
                    **self._source_time(alert.get("startsAt")),
                )
            )
        evidence.sort(key=lambda e: (not e.raw.get("service_match"), not e.anomalous))
        return evidence
