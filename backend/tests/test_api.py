"""Tests for the FastAPI layer using TestClient."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import incident_agent.store as store_module
from incident_agent.config import get_settings
from incident_agent.main import create_app


@pytest.fixture(autouse=True)
def _reset_report_store():
    # The report store is a module-level singleton; reset it so tests that
    # list/count reports aren't affected by reports saved in other tests.
    store_module._store = None
    yield
    store_module._store = None


@pytest.fixture
def client():
    return TestClient(create_app())


def test_health(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["app"] == "aegis"
    assert body["mock_mode"] is True
    assert body["llm_provider"] == "mock"


def test_root(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert resp.json()["investigate"] == "POST /investigate"


def test_investigate_endpoint(client):
    resp = client.post(
        "/investigate",
        json={
            "title": "Production API latency increased to 8 seconds",
            "description": "Checkout API is slow",
            "severity": "critical",
            "service": "api",
        },
    )
    assert resp.status_code == 200
    report = resp.json()
    assert report["root_cause"]["recommended_action"] == "rollback"
    assert report["evidence"]
    assert report["approved"] is False
    assert report["id"].startswith("rpt_")


def test_get_report_roundtrip(client):
    created = client.post(
        "/investigate", json={"title": "latency spike", "service": "api"}
    ).json()
    report_id = created["id"]

    fetched = client.get(f"/reports/{report_id}")
    assert fetched.status_code == 200
    assert fetched.json()["id"] == report_id


def test_timestamped_investigation_survives_sql_store_restart(client, monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'round2.db'}")
    monkeypatch.setenv("REDIS_URL", "")
    get_settings.cache_clear()
    response = client.post("/investigate", json={
        "title": "Payment latency at checkout",
        "service": "api",
        "severity": "high",
        "incident_timestamp": "2026-12-10T18:20:00+05:30",
    })
    assert response.status_code == 200, response.text
    report = response.json()
    assert report["data_origin"] == "mock"
    assert "api" in report["affected_services"]
    assert report["change_attribution"]["incident_onset_at"] == "2026-12-10T12:50:00Z"
    assert client.get("/health").json()["storage_backend"] == "sql"
    store_module._store = None
    stored = client.get(f"/reports/{report['id']}")
    assert stored.status_code == 200
    assert stored.json()["signal_timeline"] == report["signal_timeline"]
    assert stored.json()["incident"] == report["incident"]


@pytest.mark.parametrize("payload", [
    {"title": "   "},
    {"title": "Checkout failures", "severity": "urgent"},
    {"title": "Checkout failures", "incident_timestamp": "not a date"},
    {"title": "Checkout failures", "incident_timestamp": "2026-12-10T12:50:00"},
])
def test_invalid_incident_is_rejected_without_creating_report(client, payload):
    response = client.post("/investigate", json=payload)
    assert response.status_code == 422
    assert all("input" not in error for error in response.json()["detail"])
    assert client.get("/reports").json()["total"] == 0


def test_get_report_404(client):
    resp = client.get("/reports/does-not-exist")
    assert resp.status_code == 404


def test_approval_flow(client, monkeypatch):
    import os

    if os.environ.get("AEGIS_ISOLATED_TEST_SANDBOX") == "1":
        from incident_agent.models import TestCaseResult
        from incident_agent.validate import IsolatedTestRunner

        monkeypatch.setattr(
            IsolatedTestRunner,
            "execute_selected",
            lambda self, targets: (
                [TestCaseResult(test_id=targets[0].test_id, runner=targets[0].runner, status="passed")],
                {"sandbox_mode": "nested_test_stub"},
            ),
        )

    created = client.post(
        "/investigate", json={"title": "latency spike", "service": "api"}
    ).json()
    report_id = created["id"]

    blocked = client.post(
        f"/reports/{report_id}/approval",
        json={"approved": True, "note": "rolling back now"},
    )
    assert blocked.status_code == 409

    val = client.post(
        f"/reports/{report_id}/validate",
        json={"max_tests": 1, "include_playwright": False},
    )
    assert val.status_code == 200, val.text
    assert val.json()["status"] == "pass"

    resp = client.post(
        f"/reports/{report_id}/approval",
        json={"approved": True, "note": "rolling back now"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["approved"] is True
    assert any("approved" in line for line in body["timeline"])


def test_direct_api_approval_and_execution_enforce_validation_gates(client, monkeypatch):
    from incident_agent.models import TestCaseResult
    from incident_agent.validate import IsolatedTestRunner

    created = client.post(
        "/investigate",
        json={"title": "Production API latency increased to 8 seconds", "service": "api", "namespace": "production"},
    ).json()
    rid = created["id"]

    # 1. Missing validation (not_run) -> blocked on both approval routes (even with override flag)
    for path in (f"/reports/{rid}/approval", f"/reports/{rid}/remediation/decision"):
        resp = client.post(
            path,
            json={"approved": True, "approver": "alice", "acknowledge_validation_failure": True},
        )
        assert resp.status_code == 409

    # 2. Incomplete validation -> blocked on both approval routes
    monkeypatch.setattr(
        IsolatedTestRunner,
        "execute_selected",
        lambda self, targets: (
            [TestCaseResult(test_id=targets[0].test_id, runner=targets[0].runner, status="incomplete")],
            {},
        ),
    )
    inc_val = client.post(f"/reports/{rid}/validate", json={"max_tests": 1, "include_playwright": False})
    assert inc_val.status_code == 200 and inc_val.json()["status"] == "incomplete"
    for path in (f"/reports/{rid}/approval", f"/reports/{rid}/remediation/decision"):
        assert client.post(path, json={"approved": True, "approver": "alice"}).status_code == 409

    # 3. Failed validation -> blocked even if acknowledge_validation_failure=True is sent directly
    monkeypatch.setattr(
        IsolatedTestRunner,
        "execute_selected",
        lambda self, targets: (
            [TestCaseResult(test_id=targets[0].test_id, runner=targets[0].runner, status="failed")],
            {},
        ),
    )
    fail_val = client.post(f"/reports/{rid}/validate", json={"max_tests": 1, "include_playwright": False})
    assert fail_val.status_code == 200 and fail_val.json()["status"] == "fail"
    for path in (f"/reports/{rid}/approval", f"/reports/{rid}/remediation/decision"):
        resp = client.post(
            path,
            json={"approved": True, "approver": "alice", "acknowledge_validation_failure": True},
        )
        assert resp.status_code == 409

    # 4. Passed validation -> approval succeeds -> execution succeeds -> duplicate execution is idempotent
    monkeypatch.setattr(
        IsolatedTestRunner,
        "execute_selected",
        lambda self, targets: (
            [TestCaseResult(test_id=targets[0].test_id, runner=targets[0].runner, status="passed")],
            {},
        ),
    )
    pass_val = client.post(f"/reports/{rid}/validate", json={"max_tests": 1, "include_playwright": False})
    assert pass_val.status_code == 200 and pass_val.json()["status"] == "pass"

    ok_approval = client.post(f"/reports/{rid}/approval", json={"approved": True, "approver": "alice"})
    assert ok_approval.status_code == 200

    first_exec = client.post(f"/reports/{rid}/remediation/execute", json={"actor": "alice"})
    assert first_exec.status_code == 200
    assert first_exec.json()["execution_status"] == "executed"

    dup_exec = client.post(f"/reports/{rid}/remediation/execute", json={"actor": "alice"})
    assert dup_exec.status_code == 200
    assert dup_exec.json()["executed_at"] == first_exec.json()["executed_at"]
    assert len(dup_exec.json()["audit_records"]) == len(first_exec.json()["audit_records"])


def test_list_reports_empty(client):
    resp = client.get("/reports")
    assert resp.status_code == 200
    body = resp.json()
    assert body == {"total": 0, "limit": 20, "offset": 0, "items": []}


def test_list_reports_returns_created_reports_newest_first(client):
    first = client.post("/investigate", json={"title": "incident one"}).json()
    second = client.post("/investigate", json={"title": "incident two"}).json()

    resp = client.get("/reports")
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 2
    ids_in_order = [item["id"] for item in body["items"]]
    assert ids_in_order == [second["id"], first["id"]]
    assert body["items"][0]["incident_title"] == "incident two"


def test_list_reports_pagination(client):
    for i in range(5):
        client.post("/investigate", json={"title": f"incident {i}"})

    resp = client.get("/reports", params={"limit": 2, "offset": 1})
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 5
    assert body["limit"] == 2
    assert body["offset"] == 1
    assert len(body["items"]) == 2


def test_list_reports_rejects_invalid_limit(client):
    resp = client.get("/reports", params={"limit": 0})
    assert resp.status_code == 422


def test_ui_and_static_assets(client):
    ui = client.get("/ui")
    assert ui.status_code == 200
    assert "text/html" in ui.headers["content-type"]
    assert "AEGIS" in ui.text
    assert 'id="console-view"' in ui.text
    assert 'id="workbench-investigate"' in ui.text
    assert 'id="workbench-validate"' in ui.text
    assert 'id="workbench-remediate"' in ui.text
    assert 'id="collector-statuses-panel"' in ui.text
    assert 'id="evidence-refs-wrap"' in ui.text
    assert 'id="provider-alert"' in ui.text

    browser_root = client.get("/", headers={"Accept": "text/html,application/xhtml+xml"})
    assert browser_root.status_code == 200
    assert "text/html" in browser_root.headers["content-type"]
    assert "AEGIS" in browser_root.text
    assert 'id="cv"' in browser_root.text
    assert "Evidence-grounded" in browser_root.text

    css = client.get("/static/styles.css")
    assert css.status_code == 200
    js = client.get("/static/app.js")
    assert js.status_code == 200


def test_report_markdown_endpoint(client):
    created = client.post(
        "/investigate",
        json={"title": "Production API latency increased to 8 seconds", "service": "api"},
    ).json()
    report_id = created["id"]

    md = client.get(f"/reports/{report_id}/markdown")
    assert md.status_code == 200
    assert "text/markdown" in md.headers["content-type"]
    assert f"# Incident Report — {created['incident']['title']}" in md.text

    missing = client.get("/reports/does-not-exist/markdown")
    assert missing.status_code == 404


def test_investigate_live_mode_surfaces_unconfigured_statuses(client, monkeypatch):
    from incident_agent.config import get_settings

    monkeypatch.setenv("MOCK_MODE", "false")
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    get_settings.cache_clear()

    resp = client.post(
        "/investigate",
        json={"title": "Live mode check", "service": "api", "severity": "high"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["mode"] == "live"
    assert body["evidence"] == []
    assert body["provider_status"] == "unconfigured"
    assert len(body["collector_statuses"]) == 7
    assert all(cs["status"] == "unconfigured" for cs in body["collector_statuses"])

    health = client.get("/health").json()
    assert health["mock_mode"] is False
    assert health["provider_issue"] is not None
    assert health["collectors_available"]["prometheus"] is False


def test_settings_ignores_docker_compose_comment_only_values(monkeypatch):
    from incident_agent.config import Settings

    monkeypatch.setenv("PROMETHEUS_URL", "# e.g. http://localhost:9090")
    monkeypatch.setenv("LLM_MODEL", "   ")
    s = Settings(mock_mode=False)
    assert s.prometheus_url is None
    assert s.llm_model is None


def test_eval_scenarios_and_run_endpoint(client, monkeypatch):
    from incident_agent.config import get_settings

    monkeypatch.setenv("MOCK_MODE", "true")
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    get_settings.cache_clear()

    scenarios_resp = client.get("/eval/scenarios")
    assert scenarios_resp.status_code == 200
    names = [item["name"] for item in scenarios_resp.json()]
    assert "oomkill-checkout" in names
    assert "db-pool-latency" in names

    run_resp = client.post(
        "/eval/run",
        json={"scenario": "oomkill-checkout", "allow_heuristic_baseline": True},
    )
    assert run_resp.status_code == 200
    body = run_resp.json()
    assert body["mode"] == "live"
    assert body["live_collectors"] == 7
    assert body["citation_precision"] == 1.0
    assert body["human_gate_preserved"] is True
    assert body["report"]["id"].startswith("rpt_")

    stored = client.get(f"/reports/{body['report']['id']}")
    assert stored.status_code == 200

    missing = client.post("/eval/run", json={"scenario": "no-such-fault"})
    assert missing.status_code == 404
