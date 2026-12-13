"""Exercise the three modules through HTTP using a persisted report ID."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

import incident_agent.store as store_module
from incident_agent.main import create_app
from incident_agent.models import TestCaseResult
from incident_agent.validate import IsolatedTestRunner

AUTH = {"X-API-Key": "stage4-integration-test"}
VALIDATE = {"max_tests": 1, "include_playwright": False}


@pytest.fixture
def database(monkeypatch, tmp_path):
    path = tmp_path / "stage4.sqlite"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path}")
    monkeypatch.setenv("REDIS_URL", "")
    monkeypatch.setenv("API_AUTH_TOKEN", AUTH["X-API-Key"])
    return path


@contextmanager
def fresh_app():
    previous = store_module._store
    store_module._store = None
    try:
        with TestClient(create_app(), headers=AUTH) as client:
            yield client
    finally:
        store = store_module._store
        if store is not None and store._engine is not None:
            store._engine.dispose()
        store_module._store = previous


def ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def run_payment_workflow() -> dict:
    with fresh_app() as client:
        started = ok(client.post("/eval/payment-demo"))
        assert started["data_origin"] == "demo"
        report_url = f"/reports/{started['id']}"
        assert not started["approved"]

    with fresh_app() as client:
        persisted = ok(client.get(report_url))
        assert persisted["change_attribution"] == started["change_attribution"]
        validation = ok(client.post(f"{report_url}/validate", json=VALIDATE))
        assert validation["status"] == "pass"
        assert validation["linked_change_id"] == persisted["change_attribution"]["suspected_change_id"]

    with fresh_app() as client:
        plan = ok(client.post(f"{report_url}/remediation/dry-run?actor=reviewer"))
        assert plan["validation_status"] == "pass"
        assert plan["after_config"] == validation["proposed_fix"]["after_config"]
        assert ok(client.get(report_url))["payment_demo_recovery"]["after"] is None
        approval = ok(client.post(f"{report_url}/remediation/decision", json={"approved": True, "approver": "reviewer"}))
        assert approval["approved_validation_id"] == validation["validation_id"]

    with fresh_app() as client:
        execution = ok(client.post(f"{report_url}/remediation/execute", json={"actor": "reviewer"}))
        assert execution["execution_status"] == "executed"

    with fresh_app() as client:
        retry = ok(client.post(f"{report_url}/remediation/execute", json={"actor": "reviewer"}))
        assert retry["audit_records"] == execution["audit_records"]
        report = ok(client.get(report_url))
        assert report["payment_demo_recovery"]["status"] == "recovered"
        assert sum(window["completed"] for window in report["payment_demo_recovery"]["after"]["windows"]) == 90
        return report


def test_payment_persists_between_all_three_modules(database):
    run_payment_workflow()


def test_failed_validation_invalidates_earlier_approval(database, monkeypatch):
    with fresh_app() as client:
        started = ok(client.post("/eval/payment-demo"))
        url = f"/reports/{started['id']}"
        assert client.post(
            f"{url}/remediation/decision", json={"approved": True, "approver": "reviewer"},
        ).status_code == 409
        passed = ok(client.post(f"{url}/validate", json=VALIDATE))
        assert passed["status"] == "pass"
        ok(client.post(f"{url}/remediation/decision", json={"approved": True, "approver": "reviewer"}))
        monkeypatch.setattr(
            IsolatedTestRunner, "execute_selected",
            lambda self, targets: ([TestCaseResult(test_id=targets[0].test_id, status="failed")], {}),
        )
        validation = ok(client.post(f"{url}/validate", json=VALIDATE))
        assert validation["status"] == "fail"
    with fresh_app() as client:
        assert client.post(f"{url}/remediation/execute", json={"actor": "reviewer"}).status_code == 409
        assert client.post(
            f"{url}/remediation/decision", json={"approved": True, "approver": "reviewer"},
        ).status_code == 409
        report = ok(client.get(url))
        assert not report["approved"] and report["payment_demo_recovery"]["after"] is None
        assert any(event["event"] == "approval_invalidated" for event in report["remediation_plan"]["audit_records"])


def test_unauthorized_and_rejected_execution_leave_checkout_degraded(database):
    with fresh_app() as client:
        report = ok(client.post("/eval/payment-demo"))
        url = f"/reports/{report['id']}"
        ok(client.post(f"{url}/remediation/decision", json={"approved": False, "approver": "reviewer"}))
    with fresh_app() as client:
        assert client.post(
            f"{url}/remediation/execute", json={"actor": "reviewer"}, headers={"X-API-Key": "wrong"},
        ).status_code == 401
        before = ok(client.get(url))
        assert before["remediation_plan"]["execution_status"] == "blocked_rejected"
        assert not any(event["event"] == "execution_blocked" for event in before["remediation_plan"]["audit_records"])
        assert client.post(f"{url}/remediation/execute", json={"actor": "reviewer"}).status_code == 409
        after = ok(client.get(url))
        assert after["payment_demo_recovery"]["after"] is None
        assert after["remediation_plan"]["audit_records"][-1]["status"] == "blocked_rejected"


@pytest.mark.parametrize(("scenario", "missing", "provider_error"), [
    ("missing-logs", "loki", None),
    ("gemini-timeout", None, "timeout"),
])
def test_missing_signals_and_gemini_errors_survive_persistence(database, scenario, missing, provider_error):
    with fresh_app() as client:
        report = ok(client.post("/eval/run", json={"scenario": scenario, "allow_heuristic_baseline": True}))["report"]
    with fresh_app() as client:
        stored = ok(client.get(f"/reports/{report['id']}"))
        assert stored["evidence"]
        if missing:
            assert {outcome["source"]: outcome["status"] for outcome in stored["collector_statuses"]}[missing] == "unconfigured"
            assert not any(item["source"] == missing for item in stored["evidence"])
        if provider_error:
            assert stored["provider_status"] == "error"
            assert stored["provider_error_kind"] == provider_error
            assert stored["root_cause"]["recommended_action"] == "investigate"
            plan = ok(client.get(f"/reports/{report['id']}/remediation"))
            assert plan["allowlisted_action"] is None
            assert ok(client.post(f"/reports/{report['id']}/validate", json=VALIDATE))["status"] == "pass"
            ok(client.post(
                f"/reports/{report['id']}/remediation/decision",
                json={"approved": True, "approver": "reviewer"},
            ))
            assert client.post(
                f"/reports/{report['id']}/remediation/execute", json={"actor": "reviewer"},
            ).status_code == 409


def test_database_failure_blocks_execution_without_using_a_cached_report(database, monkeypatch):
    with fresh_app() as client:
        report = ok(client.post("/eval/payment-demo"))
        url = f"/reports/{report['id']}"
        assert ok(client.post(f"{url}/validate", json=VALIDATE))["status"] == "pass"
        ok(client.post(f"{url}/remediation/decision", json={"approved": True, "approver": "reviewer"}))
        ok(client.get(url))
        with sqlite3.connect(database) as connection:
            connection.execute("ALTER TABLE incident_reports RENAME TO integration_test_offline")
        monkeypatch.setattr("incident_agent.api.execute_remediation", lambda *args, **kwargs: pytest.fail("remediation ran during database failure"))
        assert client.get("/health").status_code == 503
        response = client.post(f"{url}/remediation/execute", json={"actor": "reviewer"})
        assert response.status_code == 503
        assert response.json() == {"detail": "Report database unavailable."}
        with sqlite3.connect(database) as connection:
            connection.execute("ALTER TABLE integration_test_offline RENAME TO incident_reports")
        assert ok(client.get("/health"))["status"] == "ok"
        assert ok(client.get(url))["payment_demo_recovery"]["after"] is None


@pytest.mark.skipif(
    not (os.getenv("AEGIS_STAGE4_TEST_DATABASE_URL") and os.getenv("AEGIS_STAGE4_TEST_REDIS_URL")),
    reason="requires the isolated Stage 4 PostgreSQL and Redis Compose services",
)
def test_payment_workflow_with_compose_postgres_and_redis(monkeypatch):
    from redis import Redis

    monkeypatch.setenv("DATABASE_URL", os.environ["AEGIS_STAGE4_TEST_DATABASE_URL"])
    monkeypatch.setenv("REDIS_URL", os.environ["AEGIS_STAGE4_TEST_REDIS_URL"])
    monkeypatch.setenv("API_AUTH_TOKEN", AUTH["X-API-Key"])
    report = run_payment_workflow()
    with Redis.from_url(os.environ["REDIS_URL"], decode_responses=True) as redis:
        assert redis.ping()
        cached = json.loads(redis.get(f"incident_report:{report['id']}"))
        assert cached["remediation_plan"]["execution_status"] == "executed"
        assert cached["validation_report"]["validation_id"] == report["validation_report"]["validation_id"]
        assert redis.zscore("incident_reports:index", report["id"]) is not None
