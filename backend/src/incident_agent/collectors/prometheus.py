"""Prometheus metrics collector."""

from __future__ import annotations

import json

from ..models import Evidence, EvidenceKind, Incident, Severity
from .base import Collector


class PrometheusCollector(Collector):
    name = "prometheus"

    def available(self) -> bool:
        return bool(self.settings.prometheus_url)

    def _mock(self, incident: Incident) -> list[Evidence]:
        return [
            Evidence(
                source=self.name,
                kind=EvidenceKind.METRIC,
                summary="CPU utilization nominal (~35%), within normal range.",
                severity=Severity.INFO,
                anomalous=False,
                raw={"metric": "cpu_usage", "value": 0.35},
            ),
            Evidence(
                source=self.name,
                kind=EvidenceKind.METRIC,
                summary="Memory utilization nominal (~48%).",
                severity=Severity.INFO,
                anomalous=False,
                raw={"metric": "memory_usage", "value": 0.48},
            ),
            Evidence(
                source=self.name,
                kind=EvidenceKind.METRIC,
                summary="p99 request latency spiked to 8.1s (baseline ~180ms).",
                detail="http_request_duration_seconds p99 rose 45x over baseline.",
                severity=Severity.CRITICAL,
                anomalous=True,
                raw={"metric": "latency_p99_seconds", "value": 8.1, "baseline": 0.18},
            ),
        ]

    def _collect_live(self, incident: Incident) -> list[Evidence]:
        import math

        import httpx  # lazy

        base = self.settings.prometheus_url.rstrip("/")
        labels: list[str] = []
        if incident.service:
            labels.append(f"service={json.dumps(incident.service, ensure_ascii=False)}")
        if incident.namespace:
            labels.append(f"namespace={json.dumps(incident.namespace, ensure_ascii=False)}")
        label_str = ",".join(labels)
        selector = f"{{{label_str}}}" if label_str else ""
        err_labels = ['status=~"5.."', *labels]
        err_selector = "{" + ",".join(err_labels) + "}"

        window = max(5, int(getattr(self, "_lookback_minutes", 15) // 3 or 5))
        if getattr(self, "_lookback_minutes", 15) > 15:
            window = min(60, int(self._lookback_minutes))

        queries = {
            "latency_p99_seconds": (
                f"histogram_quantile(0.99, sum(rate("
                f"http_request_duration_seconds_bucket{selector}[{window}m])) by (le))"
            ),
            "error_rate_5xx": f"sum(rate(http_requests_total{err_selector}[{window}m]))",
            "cpu_usage": f"avg(rate(process_cpu_seconds_total{selector}[{window}m]))",
            "memory_working_set_mb": (
                f"avg(container_memory_working_set_bytes{selector}) / 1048576"
            ),
        }
        evidence: list[Evidence] = []
        timeout = float(getattr(self.settings, "collector_timeout_seconds", 10.0))
        from .base import local_fixture_options

        with httpx.Client(**local_fixture_options(base), timeout=timeout) as client:
            for metric, promql in queries.items():
                params = {"query": promql}
                if incident.incident_timestamp is not None:
                    params["time"] = self._incident_window(incident)[1].isoformat()
                resp = self._http_get(client, f"{base}/api/v1/query", params=params)
                result = resp.json().get("data", {}).get("result", [])
                if not result:
                    evidence.append(
                        Evidence(
                            source=self.name,
                            kind=EvidenceKind.METRIC,
                            summary=f"{metric}: no Prometheus series matched.",
                            detail=f"query={promql}",
                            severity=Severity.INFO,
                            anomalous=False,
                            raw={"metric": metric, "query": promql, "series_count": 0},
                        )
                    )
                    continue

                sample_time, raw_val = result[0].get("value", [None, "nan"])
                value = float(raw_val)
                if math.isnan(value) or math.isinf(value):
                    evidence.append(
                        Evidence(
                            source=self.name,
                            kind=EvidenceKind.METRIC,
                            summary=f"{metric}: NaN/unavailable.",
                            detail=f"query={promql}",
                            severity=Severity.INFO,
                            anomalous=False,
                            raw={"metric": metric, "query": promql, "value": str(raw_val)},
                        )
                    )
                    continue

                anomalous = (
                    (metric == "latency_p99_seconds" and value > 1.0)
                    or (metric == "error_rate_5xx" and value > 0.05)
                )
                evidence.append(
                    Evidence(
                        source=self.name,
                        kind=EvidenceKind.METRIC,
                        summary=f"{metric} = {value:.4g}",
                        detail=f"query={promql}",
                        severity=Severity.CRITICAL if anomalous else Severity.INFO,
                        anomalous=anomalous,
                        raw={"metric": metric, "value": value, "query": promql},
                        **self._source_time(sample_time, 1),
                    )
                )
        return evidence
