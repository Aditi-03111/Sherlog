"""Reproducible end-to-end verification against the live observability Docker Compose stack.

Usage:
    docker compose -f docker-compose.yml -f docker-compose.observability.yml up -d --wait
    python3 ops/observability/verify_live_stack.py
"""

from __future__ import annotations

import json
import sys
import time
import urllib.parse
import urllib.request


def _get_json(url: str) -> tuple[int, dict | list]:
    with urllib.request.urlopen(url, timeout=10) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def _post_json(url: str, payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def main() -> int:
    print("1. Checking veronica_protocol /health (LIVE mode)...")
    status, health = _get_json("http://127.0.0.1:8000/health")
    print("   health:", json.dumps(health))
    assert status == 200
    assert health["mock_mode"] is False, f"Expected mock_mode=false, got {health}"
    assert health["storage_backend"] == "sql"
    for col in ("prometheus", "alertmanager", "loki"):
        assert health["collectors_available"][col] is True, f"{col} should be available"

    print("2. Injecting DB pool latency fault on demo-service (port 8081)...")
    st, fault_resp = _post_json("http://127.0.0.1:8081/fault/enable?mode=db_pool")
    print("   fault_enable:", st, fault_resp)
    assert st == 200 and fault_resp["enabled"] is True

    try:
        print("3. Waiting for real Prometheus alert -> Alertmanager & Loki logs...")
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline:
            _, alerts = _get_json("http://127.0.0.1:9093/api/v2/alerts?active=true")
            loki_q = urllib.parse.urlencode(
                {
                    "query": '{app="checkout", namespace="production"} |~ "(?i)error|timeout"',
                    "limit": "5",
                }
            )
            _, loki_data = _get_json(f"http://127.0.0.1:3100/loki/api/v1/query_range?{loki_q}")
            loki_streams = loki_data.get("data", {}).get("result", [])

            prom_q = urllib.parse.urlencode(
                {
                    "query": 'histogram_quantile(0.99, sum(rate(http_request_duration_seconds_bucket{service="checkout",namespace="production"}[5m])) by (le))'
                }
            )
            _, prom_data = _get_json(f"http://127.0.0.1:9090/api/v1/query?{prom_q}")
            prom_res = prom_data.get("data", {}).get("result", [])
            prom_p99 = float(prom_res[0]["value"][1]) if prom_res else 0.0

            if alerts and loki_streams and prom_p99 > 1.0:
                print(
                    f"   Telemetry ready: prom_p99={prom_p99:.2f}s, "
                    f"active_alerts={len(alerts)}, loki_streams={len(loki_streams)}"
                )
                break
            time.sleep(2.0)
        else:
            raise TimeoutError("Timed out waiting for Prometheus/Alertmanager/Loki live telemetry")

        print("4. Running POST /investigate against live telemetry + Gemini...")
        st, report = _post_json(
            "http://127.0.0.1:8000/investigate",
            {
                "title": "Checkout 503 spike and high latency in production",
                "description": "HighServiceLatency firing on checkout service with 503 errors.",
                "severity": "critical",
                "service": "checkout",
                "namespace": "production",
            },
        )
        assert st == 200
        statuses = {c["source"]: c["status"] for c in report["collector_statuses"]}
        print("   report_id        :", report["id"])
        print("   mode / provider  :", report["mode"], "/", report["provider"], f"({report['provider_status']})")
        print("   duration_ms      :", report["duration_ms"])
        print("   collector_status :", statuses)
        print("   evidence_refs    :", report["root_cause"]["evidence_refs"])
        print("   unverified_refs  :", report["root_cause"]["unverified_refs"])
        print("   action / gate    :", report["root_cause"]["recommended_action"], "/ approved=", report["approved"])
        print("   summary          :", report["root_cause"]["summary"])

        assert report["mode"] == "live"
        assert report["provider"] == "gemini"
        assert report["provider_status"] == "ok", report.get("provider_error")
        assert statuses["prometheus"] == "live"
        assert statuses["alertmanager"] == "live"
        assert statuses["loki"] == "live"
        assert len(report["root_cause"]["evidence_refs"]) >= 1
        assert report["root_cause"]["unverified_refs"] == []
        assert report["approved"] is False
    finally:
        print("5. Disabling fault on demo-service...")
        _post_json("http://127.0.0.1:8081/fault/disable")

    print("LIVE OBSERVABILITY STACK VERIFICATION PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
