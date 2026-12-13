"""Stage 5 regressions for production auth and concurrent execution."""

from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from time import sleep

import httpx
import pytest

from incident_agent.agent import reason_root_cause
from incident_agent.collectors.jaeger import JaegerTraceCollector
from incident_agent.config import Settings, get_settings
from incident_agent.models import Incident

from .test_stage4_integration import AUTH, fresh_app, ok


@pytest.mark.parametrize("missing", [False, True])
def test_jaeger_v3_reports_trace_evidence_or_missing_data(monkeypatch, missing):
    requests = []
    start_ns = 1_790_000_000_000_000_000

    def query(request):
        requests.append(request.url.path)
        if request.url.path == "/api/traces":
            return httpx.Response(404)
        assert request.url.path == "/api/v3/traces"
        assert request.url.params["query.serviceName"] == "checkout"
        assert "query.startTimeMin" in request.url.params
        if missing:
            return httpx.Response(404, json={"error": {"httpCode": 404, "message": "No traces found"}})
        return httpx.Response(200, json={"result": {"resourceSpans": [{
            "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "checkout"}}]},
            "scopeSpans": [{"spans": [{
                "traceId": "trace", "spanId": "child", "parentSpanId": "parent", "name": "SELECT payment",
                "startTimeUnixNano": str(start_ns), "endTimeUnixNano": str(start_ns + 800_000_000),
                "attributes": [{"key": "db.system.name", "value": {"stringValue": "postgresql"}}],
                "status": {"code": 2, "message": "connection pool exhausted"},
            }]}],
        }]}})

    client_type = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client_type(
        transport=httpx.MockTransport(query), **kwargs,
    ))
    collector = JaegerTraceCollector(Settings(mock_mode=False, jaeger_url="http://jaeger.test"))
    evidence, outcome = collector.collect_with_status(Incident(title="Checkout unavailable", service="checkout"))
    assert requests == ["/api/traces", "/api/v3/traces"]
    assert outcome.status.value == "live"
    finding, = evidence
    if missing:
        assert finding.raw["trace_count"] == 0
        assert finding.timestamp_origin != "source"
        assert not finding.anomalous
        return
    span, = finding.raw["spans"]
    assert finding.timestamp_origin == "source"
    assert finding.timestamp.timestamp() == start_ns / 1_000_000_000
    assert span["parent_span_id"] == "parent"
    assert span["service_name"] == "checkout"
    assert span["error_message"] == "connection pool exhausted"
    assert span["db_latency_ms"] == 800.0
    assert span["db_system"] == "postgresql"


def test_production_requires_api_access_and_redacts_audit_input(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("ALLOW_UNAUTHENTICATED_PRODUCTION", "false")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'auth.sqlite'}")
    monkeypatch.setenv("REDIS_URL", "")
    monkeypatch.setenv("API_AUTH_TOKEN", "")
    with fresh_app() as client:
        assert client.post("/eval/payment-demo").status_code == 503
    monkeypatch.setenv("API_AUTH_TOKEN", AUTH["X-API-Key"])
    get_settings.cache_clear()
    with fresh_app() as client:
        assert client.get("/reports", headers={"X-API-Key": ""}).status_code == 401
        report = ok(client.post("/eval/payment-demo"))
        assert ok(client.post(
            f"/reports/{report['id']}/validate",
            json={"max_tests": 1, "include_playwright": False},
        ))["status"] == "pass"
        plan = ok(client.post(
            f"/reports/{report['id']}/remediation/decision",
            json={"approved": True, "approver": "reviewer", "note": AUTH["X-API-Key"]},
        ))
        assert AUTH["X-API-Key"] not in str(plan)
        assert "[REDACTED]" in plan["approval_note"]


def test_live_reasoning_without_a_key_reports_unavailable(monkeypatch):
    monkeypatch.setenv("MOCK_MODE", "false")
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("API_AUTH_TOKEN", AUTH["X-API-Key"])
    with fresh_app() as client:
        health = ok(client.get("/health"))
        assert health["llm_provider"] == "gemini"
        assert health["provider_issue"]
    root = reason_root_cause(
        Incident(title="Checkout unavailable"), [],
        settings=Settings(mock_mode=False, llm_provider="gemini", gemini_api_key=None),
    )
    assert root.insufficient_evidence and root.confidence == 0.0


def test_parallel_execute_applies_an_approved_demo_action_once(monkeypatch, tmp_path):
    from incident_agent.remediate import IsolatedDemoTarget

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'parallel.sqlite'}")
    monkeypatch.setenv("REDIS_URL", "")
    monkeypatch.setenv("API_AUTH_TOKEN", AUTH["X-API-Key"])
    calls = []
    lock = Lock()
    original = IsolatedDemoTarget.apply_allowlisted_action

    def measured(self, action, service, after_config):
        with lock:
            calls.append(action)
        sleep(0.15)
        return original(self, action, service, after_config)

    monkeypatch.setattr(IsolatedDemoTarget, "apply_allowlisted_action", measured)
    with fresh_app() as client:
        report = ok(client.post("/eval/payment-demo"))
        path = f"/reports/{report['id']}/remediation"
        assert ok(client.post(
            f"/reports/{report['id']}/validate",
            json={"max_tests": 1, "include_playwright": False},
        ))["status"] == "pass"
        ok(client.post(path + "/decision", json={"approved": True, "approver": "reviewer"}))
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(
                lambda _: ok(client.post(path + "/execute", json={"actor": "reviewer"})), range(2),
            ))
        assert len(calls) == 1
        assert results[0]["executed_at"] == results[1]["executed_at"]
        assert sum(row["event"] == "executed" for row in ok(client.get(path))["audit_records"]) == 1
