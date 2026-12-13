"""OpenTelemetry / Jaeger distributed trace collector."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

from ..models import (
    CollectorOutcome,
    CollectorStatus,
    Evidence,
    EvidenceKind,
    Incident,
    Severity,
    TraceSpanRecord,
    TraceSummary,
)
from .base import Collector


def _infer_db_latency_ms(span: dict[str, Any], tags: dict[str, Any]) -> tuple[float | None, str | None]:
    db_system = tags.get("db.system.name") or tags.get("db.system") or tags.get("db.type")
    op = str(span.get("operationName") or "").lower()
    if db_system or "sql" in op or "db" in op or "postgres" in op or "query" in op:
        dur_ms = round(float(span.get("duration", 0) or 0) / 1000.0, 2)
        return dur_ms, str(db_system or "sql")
    return None, None


def _v3_traces(response_text: str) -> list[dict[str, Any]]:
    """Normalize Jaeger's streamed OTLP JSON for the existing trace parser."""
    traces: dict[str, dict[str, Any]] = {}
    for line in response_text.splitlines():
        if not line.strip():
            continue
        message = json.loads(line)
        if "error" in message:
            raise ValueError("Jaeger v3 returned a query error.")
        for resource in message["result"].get("resourceSpans", []):
            service = next(
                (attr["value"]["stringValue"] for attr in resource.get("resource", {}).get("attributes", [])
                 if attr["key"] == "service.name"),
                None,
            )
            for scope in resource.get("scopeSpans", []):
                for span in scope.get("spans", []):
                    trace_id = span["traceId"]
                    trace = traces.setdefault(trace_id, {"traceID": trace_id, "spans": []})
                    start_ns = int(span["startTimeUnixNano"])
                    duration_ns = int(span["endTimeUnixNano"]) - start_ns
                    tags = [
                        {"key": attr["key"], "value": next(iter(attr["value"].values()), None)}
                        for attr in span.get("attributes", [])
                    ]
                    status = span.get("status", {})
                    if status.get("code") in (2, "STATUS_CODE_ERROR"):
                        tags.extend([
                            {"key": "error", "value": True},
                            {"key": "error.message", "value": status.get("message")},
                        ])
                    trace["spans"].append({
                        "spanID": span["spanId"],
                        "parentSpanID": span.get("parentSpanId"),
                        "serviceName": service,
                        "operationName": span["name"],
                        "startTime": start_ns // 1000,
                        "duration": duration_ns / 1000,
                        "tags": tags,
                    })
    return list(traces.values())


class JaegerTraceCollector(Collector):
    name = "jaeger"

    def available(self) -> bool:
        return bool(self.settings.jaeger_url)

    def _mock(self, incident: Incident) -> list[Evidence]:
        svc = incident.service or "api"
        now = incident.reference_time
        trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"
        spans = [
            {
                "trace_id": trace_id,
                "span_id": "00f067aa0ba902b7",
                "parent_span_id": None,
                "service_name": "edge-gateway",
                "operation_name": "POST /api/v1/checkout",
                "duration_ms": 8120.4,
                "error": True,
                "error_message": "HTTP 503 upstream timeout",
                "db_latency_ms": None,
                "db_system": None,
                "start_time": (now - timedelta(minutes=2)).isoformat(),
            },
            {
                "trace_id": trace_id,
                "span_id": "b7ad6b7169203331",
                "parent_span_id": "00f067aa0ba902b7",
                "service_name": svc,
                "operation_name": "checkout.process_order",
                "duration_ms": 8095.2,
                "error": True,
                "error_message": "Timeout waiting for DB connection pool",
                "db_latency_ms": None,
                "db_system": None,
                "start_time": (now - timedelta(minutes=2)).isoformat(),
            },
            {
                "trace_id": trace_id,
                "span_id": "9a1c3f4e88b01122",
                "parent_span_id": "b7ad6b7169203331",
                "service_name": "postgres",
                "operation_name": "SELECT orders FOR UPDATE",
                "duration_ms": 7980.0,
                "error": True,
                "error_message": "QueuePool acquire timeout",
                "db_latency_ms": 7980.0,
                "db_system": "postgresql",
                "start_time": (now - timedelta(minutes=2)).isoformat(),
            },
        ]
        return [
            Evidence(
                source=self.name,
                kind=EvidenceKind.TRACE,
                service=svc,
                summary=(
                    f"Trace {trace_id[:12]} edge-gateway -> {svc} -> postgres errored "
                    "(span=8120ms, db_latency=7980ms)."
                ),
                detail=(
                    "Parent-child spans show 98% of request latency in postgres "
                    "connection acquisition (QueuePool acquire timeout)."
                ),
                severity=Severity.CRITICAL,
                anomalous=True,
                raw={
                    "trace_id": trace_id,
                    "service": svc,
                    "error_traces": 1,
                    "slowest_span_ms": 8120.4,
                    "max_db_latency_ms": 7980.0,
                    "spans": spans,
                },
                **self._source_time(now - timedelta(minutes=2)),
            )
        ]

    def _collect_live(self, incident: Incident) -> list[Evidence]:
        import httpx  # lazy

        base = self.settings.jaeger_url.rstrip("/")
        service = incident.service or "api"
        lookback = f"{max(15, int(getattr(self, '_lookback_minutes', 15)))}m"
        timeout = float(getattr(self.settings, "collector_timeout_seconds", 10.0))
        params = {"service": service, "limit": 20, "lookback": lookback}
        if incident.incident_timestamp is not None:
            start, end = self._incident_window(incident)
            params = {
                "service": service, "limit": 20,
                "start": round(start.timestamp() * 1_000_000),
                "end": round(end.timestamp() * 1_000_000),
            }

        from .base import local_fixture_options

        with httpx.Client(**local_fixture_options(base), timeout=timeout) as client:
            try:
                resp = self._http_get(client, f"{base}/api/traces", params=params)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 404:
                    raise
                start, end = self._incident_window(incident)
                try:
                    resp = self._http_get(
                        client, f"{base}/api/v3/traces",
                        params={
                            "query.serviceName": service,
                            "query.numTraces": 20,
                            "query.startTimeMin": start.isoformat(),
                            "query.startTimeMax": end.isoformat(),
                        },
                    )
                except httpx.HTTPStatusError as v3_error:
                    response = v3_error.response
                    if (
                        response.status_code != 404
                        or "No traces found" not in response.text
                    ):
                        raise
                    traces = []
                else:
                    traces = _v3_traces(resp.text)
            else:
                traces = resp.json()["data"]
        if not traces:
            return [
                Evidence(
                    source=self.name,
                    kind=EvidenceKind.TRACE,
                    service=service,
                    summary=f"0 traces returned by Jaeger for service '{service}'.",
                    detail=f"query lookback={lookback}",
                    severity=Severity.INFO,
                    anomalous=False,
                    raw={"trace_count": 0, "service": service, "spans": []},
                )
            ]

        evidence: list[Evidence] = []
        for trace in traces[:10]:
            trace_id = str(trace.get("traceID") or trace.get("trace_id") or "unknown")
            processes = trace.get("processes", {}) or {}
            raw_spans = trace.get("spans", []) or []

            parsed_spans: list[dict[str, Any]] = []
            max_dur_ms = 0.0
            max_db_ms = 0.0
            has_error = False
            error_msgs: list[str] = []

            for sp in raw_spans:
                span_id = str(sp.get("spanID") or sp.get("span_id") or "")
                proc = processes.get(sp.get("processID"), {}) or {}
                svc_name = str(
                    proc.get("serviceName") or sp.get("serviceName") or service
                )
                op_name = str(sp.get("operationName") or "operation")
                dur_ms = round(float(sp.get("duration", 0) or 0) / 1000.0, 2)
                max_dur_ms = max(max_dur_ms, dur_ms)

                parent_span_id = sp.get("parentSpanID")
                if not parent_span_id:
                    for ref in sp.get("references", []) or []:
                        if ref.get("refType") == "CHILD_OF":
                            parent_span_id = ref.get("spanID")
                            break

                tags = {
                    t.get("key"): t.get("value")
                    for t in (sp.get("tags") or [])
                    if isinstance(t, dict) and t.get("key") is not None
                }
                span_err = bool(
                    tags.get("error") is True
                    or str(tags.get("otel.status_code", "")).upper() == "ERROR"
                    or (isinstance(tags.get("http.status_code"), (int, float)) and tags["http.status_code"] >= 500)
                )
                err_msg = None
                if span_err:
                    has_error = True
                    err_msg = str(
                        tags.get("error.message")
                        or tags.get("otel.status_description")
                        or f"status={tags.get('http.status_code', 'error')}"
                    )
                    if err_msg not in error_msgs:
                        error_msgs.append(err_msg)

                db_latency_ms, db_system = _infer_db_latency_ms(sp, tags)
                if db_latency_ms is not None:
                    max_db_ms = max(max_db_ms, db_latency_ms)

                start_us = sp.get("startTime")
                start_iso = None
                if isinstance(start_us, (int, float)) and start_us > 0:
                    start_iso = datetime.fromtimestamp(
                        start_us / 1_000_000.0, tz=timezone.utc
                    ).isoformat()

                parsed_spans.append(
                    {
                        "trace_id": trace_id,
                        "span_id": span_id,
                        "parent_span_id": parent_span_id,
                        "service_name": svc_name,
                        "operation_name": op_name,
                        "duration_ms": dur_ms,
                        "error": span_err,
                        "error_message": err_msg,
                        "db_latency_ms": db_latency_ms,
                        "db_system": db_system,
                        "start_time": start_iso,
                    }
                )

            anomalous = has_error or max_dur_ms > 1000.0 or max_db_ms > 500.0
            span_chain = " -> ".join(
                dict.fromkeys(s["service_name"] for s in parsed_spans)
            )
            summary = (
                f"Trace {trace_id[:12]} ({span_chain or service}): "
                f"max_span={max_dur_ms}ms, db_latency={max_db_ms}ms, error={has_error}"
            )
            detail_parts = [f"spans={len(parsed_spans)}"]
            if error_msgs:
                detail_parts.append("errors: " + "; ".join(error_msgs[:3]))

            evidence.append(
                Evidence(
                    source=self.name,
                    kind=EvidenceKind.TRACE,
                    service=service,
                    summary=summary,
                    detail=" | ".join(detail_parts),
                    severity=(
                        Severity.CRITICAL
                        if has_error
                        else (Severity.HIGH if anomalous else Severity.INFO)
                    ),
                    anomalous=anomalous,
                    raw={
                        "trace_id": trace_id,
                        "service": service,
                        "max_span_ms": max_dur_ms,
                        "max_db_latency_ms": max_db_ms,
                        "error": has_error,
                        "spans": parsed_spans,
                    },
                    **self._source_time(min((span["start_time"] for span in parsed_spans if span["start_time"]), default=None)),
                )
            )
        return evidence


def extract_trace_summary(
    evidence: list[Evidence],
    collector_statuses: list[CollectorOutcome],
) -> TraceSummary:
    """Build a structured TraceSummary and cross-service call edges from TRACE evidence."""
    jaeger_outcome = next((c for c in collector_statuses if c.source == "jaeger"), None)
    backend_available = bool(
        jaeger_outcome and jaeger_outcome.status in (CollectorStatus.LIVE, CollectorStatus.MOCK)
    )

    spans: list[TraceSpanRecord] = []
    seen_traces: set[str] = set()
    error_trace_ids: set[str] = set()
    edges: list[tuple[str, str]] = []
    seen_edges: set[tuple[str, str]] = set()

    for ev in evidence:
        if ev.kind != EvidenceKind.TRACE:
            continue
        raw_spans = (ev.raw or {}).get("spans") or []
        if not isinstance(raw_spans, list):
            continue
        span_by_id: dict[str, TraceSpanRecord] = {}
        for item in raw_spans:
            if not isinstance(item, dict) or not item.get("span_id"):
                continue
            rec = TraceSpanRecord(
                trace_id=str(item.get("trace_id") or "unknown"),
                span_id=str(item.get("span_id")),
                parent_span_id=item.get("parent_span_id"),
                service_name=str(item.get("service_name") or ev.service or "unknown"),
                operation_name=str(item.get("operation_name") or "operation"),
                duration_ms=float(item.get("duration_ms") or 0.0),
                error=bool(item.get("error")),
                error_message=item.get("error_message"),
                db_latency_ms=item.get("db_latency_ms"),
                db_system=item.get("db_system"),
                start_time=item.get("start_time"),
            )
            spans.append(rec)
            span_by_id[rec.span_id] = rec
            seen_traces.add(rec.trace_id)
            if rec.error:
                error_trace_ids.add(rec.trace_id)

        for rec in span_by_id.values():
            if rec.parent_span_id and rec.parent_span_id in span_by_id:
                parent = span_by_id[rec.parent_span_id]
                if parent.service_name != rec.service_name:
                    edge = (parent.service_name, rec.service_name)
                    if edge not in seen_edges:
                        seen_edges.add(edge)
                        edges.append(edge)

    slowest = max((s.duration_ms for s in spans), default=0.0)
    max_db = max((s.db_latency_ms for s in spans if s.db_latency_ms is not None), default=0.0)
    return TraceSummary(
        backend_available=backend_available,
        total_traces=len(seen_traces),
        total_spans=len(spans),
        error_traces=len(error_trace_ids),
        slowest_span_ms=round(slowest, 2),
        max_db_latency_ms=round(max_db, 2),
        observed_service_edges=edges,
        spans=spans,
    )
