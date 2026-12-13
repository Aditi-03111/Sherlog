"""Loki log collector."""

from __future__ import annotations

import json

from ..models import Evidence, EvidenceKind, Incident, Severity
from .base import Collector


class LokiCollector(Collector):
    name = "loki"

    def available(self) -> bool:
        return bool(self.settings.loki_url)

    def _mock(self, incident: Incident) -> list[Evidence]:
        return [
            Evidence(
                source=self.name,
                kind=EvidenceKind.LOG,
                summary="High volume of 'database connection timeout' errors.",
                detail=(
                    "142 occurrences in 5m of "
                    "'psycopg2.OperationalError: connection timed out' "
                    "from the api service."
                ),
                severity=Severity.HIGH,
                anomalous=True,
                raw={"error": "database connection timeout", "count": 142},
            ),
            Evidence(
                source=self.name,
                kind=EvidenceKind.LOG,
                summary="Connection pool exhausted warnings observed.",
                detail="'QueuePool limit of size 5 overflow 10 reached'",
                severity=Severity.HIGH,
                anomalous=True,
                raw={"warning": "connection pool exhausted", "count": 37},
            ),
        ]

    def _collect_live(self, incident: Incident) -> list[Evidence]:
        import httpx  # lazy

        base = self.settings.loki_url.rstrip("/")
        service = incident.service or "api"
        stream_labels = [f"app={json.dumps(service, ensure_ascii=False)}"]
        if incident.namespace:
            stream_labels.append(f"namespace={json.dumps(incident.namespace, ensure_ascii=False)}")
        query = (
            "{" + ", ".join(stream_labels) + '} |~ "(?i)error|timeout|exception|oom|killed|panic"'
        )
        lookback = max(15, int(getattr(self, "_lookback_minutes", 15)))
        limit = 250 if lookback > 15 else 100
        timeout = float(getattr(self.settings, "collector_timeout_seconds", 10.0))
        start, end = self._incident_window(incident)
        from .base import local_fixture_options

        with httpx.Client(**local_fixture_options(base), timeout=timeout) as client:
            resp = self._http_get(
                client,
                f"{base}/loki/api/v1/query_range",
                params={
                    "query": query, "limit": limit,
                    "start": str(round(start.timestamp() * 1_000_000_000)),
                    "end": str(round(end.timestamp() * 1_000_000_000)),
                },
            )
            streams = resp.json().get("data", {}).get("result", [])

        sample_lines: list[str] = []
        latest = {}
        total = 0
        for stream in streams:
            values = stream.get("values", []) or []
            total += len(values)
            for entry in values:
                if len(entry) >= 2:
                    if len(sample_lines) < 5:
                        sample_lines.append(str(entry[1])[:300])
                    stamp = self._source_time(entry[0], 1_000_000_000)
                    if stamp and (not latest or stamp["timestamp"] > latest["timestamp"]):
                        latest = stamp

        detail = " | ".join(sample_lines) if sample_lines else None
        return [
            Evidence(
                source=self.name,
                kind=EvidenceKind.LOG,
                service=service,
                summary=f"{total} anomalous log lines matched for '{service}'.",
                detail=detail,
                severity=Severity.HIGH if total else Severity.INFO,
                anomalous=total > 0,
                raw={
                    "matched_lines": total,
                    "query": query,
                    "sample_lines": sample_lines,
                },
                **latest,
            )
        ]
