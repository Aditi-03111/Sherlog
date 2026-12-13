"""Fault-injectable checkout demo microservice emitting real Prometheus metrics and Loki logs.

Exposes:
- GET  /metrics        Prometheus exposition format matching PrometheusCollector queries
- GET  /health         Service health & active fault state
- POST /fault/enable   Enable fault injection (`mode=db_pool` or `mode=healthy`)
- POST /fault/disable  Restore healthy baseline behavior
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

SERVICE_NAME = os.environ.get("SERVICE_NAME", "checkout")
NAMESPACE = os.environ.get("SERVICE_NAMESPACE", "production")
LOKI_URL = os.environ.get("LOKI_PUSH_URL", "http://loki:3100/loki/api/v1/push")
OTLP_TRACES_URL = os.environ.get("OTLP_TRACES_URL", "")
PORT = int(os.environ.get("DEMO_SERVICE_PORT", "8080"))

BUCKETS = [0.1, 0.5, 1.0, 2.5, 5.0, 10.0]

_lock = threading.Lock()
_fault_mode: str = os.environ.get("INITIAL_FAULT_MODE", "healthy")

_bucket_counts = {b: 0 for b in BUCKETS}
_bucket_inf = 0
_duration_sum = 0.0
_duration_count = 0
_requests_200 = 0
_requests_500 = 0
_cpu_seconds = 0.0
_mem_bytes = 268_435_456  # 256 MiB baseline


def _record_sample(latency_s: float, status: int, cpu_delta: float, mem_bytes: int) -> None:
    global _bucket_inf, _duration_sum, _duration_count, _requests_200, _requests_500
    global _cpu_seconds, _mem_bytes
    with _lock:
        for b in BUCKETS:
            if latency_s <= b:
                _bucket_counts[b] += 1
        _bucket_inf += 1
        _duration_sum += latency_s
        _duration_count += 1
        if status >= 500:
            _requests_500 += 1
        else:
            _requests_200 += 1
        _cpu_seconds += cpu_delta
        _mem_bytes = mem_bytes


def _push_loki(line: str, level: str) -> None:
    ts_ns = str(time.time_ns())
    payload = {
        "streams": [
            {
                "stream": {
                    "app": SERVICE_NAME,
                    "service": SERVICE_NAME,
                    "namespace": NAMESPACE,
                    "level": level,
                },
                "values": [[ts_ns, line]],
            }
        ]
    }
    req = urllib.request.Request(
        LOKI_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=2):
            pass
    except Exception:
        # Loki may still be starting up; keep generating metrics and retry on next tick.
        pass


def _push_otlp_trace(*, error: bool, duration_ms: float) -> None:
    if not OTLP_TRACES_URL:
        return
    import secrets

    trace_id = secrets.token_hex(16)
    edge_span = secrets.token_hex(8)
    svc_span = secrets.token_hex(8)
    db_span = secrets.token_hex(8)
    now_ns = time.time_ns()
    dur_ns = int(duration_ms * 1_000_000)
    db_dur_ns = max(1_000_000, int(dur_ns * 0.92))
    status_obj = {"code": 2 if error else 1}
    db_attrs = [{"key": "db.system", "value": {"stringValue": "postgresql"}}]
    if error:
        db_attrs.append({"key": "error", "value": {"boolValue": True}})
        db_attrs.append(
            {
                "key": "error.message",
                "value": {"stringValue": "QueuePool limit of size 5 overflow 10 reached"},
            }
        )

    payload = {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [{"key": "service.name", "value": {"stringValue": "edge-gateway"}}]
                },
                "scopeSpans": [
                    {
                        "spans": [
                            {
                                "traceId": trace_id,
                                "spanId": edge_span,
                                "name": "POST /checkout",
                                "startTimeUnixNano": str(now_ns - dur_ns),
                                "endTimeUnixNano": str(now_ns),
                                "status": status_obj,
                            }
                        ]
                    }
                ],
            },
            {
                "resource": {
                    "attributes": [{"key": "service.name", "value": {"stringValue": SERVICE_NAME}}]
                },
                "scopeSpans": [
                    {
                        "spans": [
                            {
                                "traceId": trace_id,
                                "spanId": svc_span,
                                "parentSpanId": edge_span,
                                "name": f"{SERVICE_NAME}.handle",
                                "startTimeUnixNano": str(now_ns - dur_ns + 500_000),
                                "endTimeUnixNano": str(now_ns),
                                "status": status_obj,
                            }
                        ]
                    }
                ],
            },
            {
                "resource": {
                    "attributes": [{"key": "service.name", "value": {"stringValue": "postgres"}}]
                },
                "scopeSpans": [
                    {
                        "spans": [
                            {
                                "traceId": trace_id,
                                "spanId": db_span,
                                "parentSpanId": svc_span,
                                "name": "db.pool.acquire",
                                "startTimeUnixNano": str(now_ns - db_dur_ns),
                                "endTimeUnixNano": str(now_ns),
                                "attributes": db_attrs,
                                "status": status_obj,
                            }
                        ]
                    }
                ],
            },
        ]
    }
    req = urllib.request.Request(
        OTLP_TRACES_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=2):
            pass
    except Exception:
        pass


def _traffic_loop() -> None:
    tick = 0
    while True:
        with _lock:
            mode = _fault_mode
        tick += 1
        if mode == "db_pool":
            _record_sample(latency_s=6.4, status=503, cpu_delta=0.18, mem_bytes=482_344_960)
            _push_otlp_trace(error=True, duration_ms=6400.0)
            if tick % 2 == 0:
                _push_loki(
                    "ERROR checkout.db psycopg2.OperationalError: connection timed out — "
                    "QueuePool limit of size 5 overflow 10 reached",
                    level="error",
                )
            else:
                _push_loki(
                    "ERROR checkout.http POST /api/v1/checkout returned 503 after 6.4s timeout waiting on DB pool",
                    level="error",
                )
        else:
            _record_sample(latency_s=0.14, status=200, cpu_delta=0.03, mem_bytes=268_435_456)
            if tick % 5 == 0:
                _push_loki("INFO checkout.http GET /health 200 latency=140ms", level="info")
                _push_otlp_trace(error=False, duration_ms=140.0)
        time.sleep(1.0)


def _render_metrics() -> str:
    labels = f'service="{SERVICE_NAME}",namespace="{NAMESPACE}"'
    with _lock:
        lines = [
            "# HELP http_request_duration_seconds Request latency histogram.",
            "# TYPE http_request_duration_seconds histogram",
        ]
        for b in BUCKETS:
            lines.append(
                f'http_request_duration_seconds_bucket{{{labels},le="{b}"}} {_bucket_counts[b]}'
            )
        lines.append(
            f'http_request_duration_seconds_bucket{{{labels},le="+Inf"}} {_bucket_inf}'
        )
        lines.append(f"http_request_duration_seconds_sum{{{labels}}} {_duration_sum:.3f}")
        lines.append(f"http_request_duration_seconds_count{{{labels}}} {_duration_count}")

        lines.extend(
            [
                "# HELP http_requests_total Total HTTP requests by status code.",
                "# TYPE http_requests_total counter",
                f'http_requests_total{{{labels},status="200"}} {_requests_200}',
                f'http_requests_total{{{labels},status="503"}} {_requests_500}',
                "# HELP process_cpu_seconds_total Total user and system CPU time spent in seconds.",
                "# TYPE process_cpu_seconds_total counter",
                f"process_cpu_seconds_total{{{labels}}} {_cpu_seconds:.3f}",
                "# HELP container_memory_working_set_bytes Current working set in bytes.",
                "# TYPE container_memory_working_set_bytes gauge",
                f"container_memory_working_set_bytes{{{labels}}} {_mem_bytes}",
            ]
        )
    return "\n".join(lines) + "\n"


class DemoHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return

    def _send_json(self, code: int, body: dict[str, object]) -> None:
        raw = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/metrics":
            body = _render_metrics().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path == "/health":
            with _lock:
                mode = _fault_mode
            self._send_json(
                200,
                {
                    "status": "ok",
                    "service": SERVICE_NAME,
                    "namespace": NAMESPACE,
                    "fault_mode": mode,
                },
            )
            return
        self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        global _fault_mode
        parsed = urlparse(self.path)
        if parsed.path == "/fault/enable":
            qs = parse_qs(parsed.query)
            mode = qs.get("mode", ["db_pool"])[0]
            with _lock:
                _fault_mode = mode
            _record_sample(latency_s=6.5, status=503, cpu_delta=0.2, mem_bytes=482_344_960)
            _push_loki(
                f"ERROR checkout.fault Fault injection enabled: mode={mode}; "
                "psycopg2.OperationalError: connection timed out (QueuePool limit reached)",
                level="error",
            )
            self._send_json(200, {"fault_mode": mode, "enabled": True})
            return
        if parsed.path == "/fault/disable":
            with _lock:
                _fault_mode = "healthy"
            self._send_json(200, {"fault_mode": "healthy", "enabled": False})
            return
        self._send_json(404, {"error": "not found"})


def main() -> None:
    threading.Thread(target=_traffic_loop, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), DemoHandler)
    print(f"Demo service '{SERVICE_NAME}' ({NAMESPACE}) listening on :{PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
