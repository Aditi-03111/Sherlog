"""Round 2 MVP end-to-end verification tests for AEGIS Investigate."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import incident_agent.store as store_module
from incident_agent.agent import run_investigation
from incident_agent.collectors.base import Collector
from incident_agent.config import Settings, get_settings
from incident_agent.eval import SCENARIOS, evaluate_scenario
from incident_agent.llm.gemini import GeminiProvider
from incident_agent.llm.prompts import parse_root_cause
from incident_agent.main import create_app
from incident_agent.models import (
    CollectorStatus,
    Evidence,
    EvidenceKind,
    Incident,
    RemediationDecisionRequest,
    RemediationExecuteRequest,
    RemediationType,
    Severity,
)
from incident_agent.remediate import (
    execute_remediation,
    preview_dry_run,
    record_remediation_decision,
)
from incident_agent.reporting import report_to_markdown
from incident_agent.store import ReportStore
from incident_agent.validate import IsolatedTestRunner, run_fix_validation


@pytest.fixture(autouse=True)
def _reset_round2_state():
    get_settings.cache_clear()
    store_module._store = None
    yield
    get_settings.cache_clear()
    store_module._store = None


def test_round2_valid_and_invalid_incident_intake(monkeypatch):
    monkeypatch.setenv("MOCK_MODE", "true")
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    monkeypatch.delenv("API_AUTH_TOKEN", raising=False)
    get_settings.cache_clear()
    client = TestClient(create_app())

    # Valid submission with explicit incident timestamp & demo flag
    custom_ts = "2026-12-10T18:30:00Z"
    ok_resp = client.post(
        "/investigate",
        json={
            "title": "Payment gateway DB timeouts",
            "description": "High checkout traffic causing 503s",
            "severity": "critical",
            "service": "payment-service",
            "namespace": "payments",
            "timestamp": custom_ts,
        },
    )
    assert ok_resp.status_code == 200
    body = ok_resp.json()
    assert body["incident"]["created_at"].startswith("2026-12-10T18:30:00")
    assert body["is_demo"] is True
    assert body["root_cause"]["affected_services"]
    assert body["root_cause"]["contradictory_evidence"]

    # Invalid inputs rejected via Pydantic 422
    for bad_payload in (
        {"title": ""},
        {"title": "   "},
        {"title": "ab"},
        {"title": "Valid title", "severity": "fatal"},
        {"title": "Valid title", "timestamp": "not-a-timestamp"},
    ):
        bad = client.post("/investigate", json=bad_payload)
        assert bad.status_code == 422, f"Expected 422 for {bad_payload}, got {bad.status_code}"


def test_round2_partial_collector_failure_does_not_crash_investigation(monkeypatch):
    class _BrokenProm(Collector):
        name = "prometheus"

        def available(self) -> bool:
            return True

        def _mock(self, incident: Incident) -> list[Evidence]:
            return []

        def _collect_live(self, incident: Incident) -> list[Evidence]:
            raise ConnectionError("Prometheus unreachable with token super_secret_tok")

    class _WorkingLoki(Collector):
        name = "loki"

        def available(self) -> bool:
            return True

        def _mock(self, incident: Incident) -> list[Evidence]:
            return []

        def _collect_live(self, incident: Incident) -> list[Evidence]:
            return [
                Evidence(
                    source="loki",
                    kind=EvidenceKind.LOG,
                    service="payment-service",
                    summary="psycopg2.OperationalError: QueuePool limit reached",
                    severity=Severity.CRITICAL,
                    anomalous=True,
                )
            ]

    monkeypatch.setattr(
        "incident_agent.agent.graph.build_collectors",
        lambda s: [_BrokenProm(s), _WorkingLoki(s)],
    )
    settings = Settings(
        mock_mode=False,
        llm_provider="mock",
        prometheus_url="http://prom.local:9090",
        jenkins_token="super_secret_tok",
    )
    report = run_investigation(
        Incident(title="Payment 503 spike", service="payment-service"),
        settings=settings,
        use_langgraph=True,
    )
    statuses = {c.source: c for c in report.collector_statuses}
    assert statuses["prometheus"].status == CollectorStatus.ERROR
    assert "super_secret_tok" not in (statuses["prometheus"].error or "")
    assert statuses["loki"].status == CollectorStatus.LIVE
    assert len(report.evidence) == 1
    assert any("prometheus (error)" in n.lower() for n in report.root_cause.uncertainty_notes)


def test_round2_evidence_scope_ownership_source_and_claim_audit():
    inc_current = Incident(id="inc_current", title="Payment failures", service="payment-service")
    foreign_ev = Evidence(
        id="ev_foreign",
        incident_id="inc_other_999",
        source="loki",
        kind=EvidenceKind.LOG,
        service="payment-service",
        summary="psycopg2.OperationalError: connection pool exhausted",
        anomalous=True,
    )
    missing_src_ev = Evidence(
        id="ev_nosrc",
        incident_id=inc_current.id,
        source="",
        kind=EvidenceKind.LOG,
        service="payment-service",
        summary="QueuePool error",
        anomalous=True,
    )
    healthy_ev = Evidence(
        id="ev_healthy",
        incident_id=inc_current.id,
        source="kubernetes",
        kind=EvidenceKind.K8S_EVENT,
        service="payment-service",
        summary="Pod payment-service-7c9f Running normally",
        anomalous=False,
    )
    llm_json = (
        '{"summary": "Database pool exhausted under high traffic", '
        '"confidence": 0.88, '
        '"affected_services": ["payment-service"], '
        '"contributing_factors": ["[ev_foreign] Foreign incident log", "[ev_healthy] Healthy pod"], '
        '"evidence_refs": ["ev_foreign", "ev_nosrc", "ev_healthy"], '
        '"contradictory_evidence": ["[ev_healthy] Pod running normally with 0 restarts"], '
        '"alternative_hypotheses": [], '
        '"uncertainty_notes": [], '
        '"insufficient_evidence": false, '
        '"recommended_action": "rollback", '
        '"recommendation_detail": "Restore pool size", '
        '"risk": "Low"}'
    )
    rc = parse_root_cause(
        llm_json,
        evidence=[foreign_ev, missing_src_ev, healthy_ev],
        incident_id=inc_current.id,
    )
    assert "ev_foreign" in rc.unverified_refs
    assert "ev_nosrc" in rc.unverified_refs
    assert "ev_foreign" not in rc.evidence_refs
    assert rc.contradictory_evidence_refs == ["ev_healthy"]
    assert rc.insufficient_evidence is True
    assert rc.citation_audit is not None
    assert rc.citation_audit.unsupported_claims_count >= 1


def test_round2_invalid_ai_json_and_gemini_failure_isolation(monkeypatch):
    provider = GeminiProvider(api_key="AIzaFakeKey12345678901234567890", max_retries=0)
    monkeypatch.setattr(
        provider,
        "_client",
        lambda: SimpleNamespace(
            models=SimpleNamespace(
                generate_content=lambda **kw: SimpleNamespace(text="NOT_VALID_JSON_AT_ALL")
            )
        ),
    )
    inc = Incident(title="Payment outage", service="payment-service")
    ev = [
        Evidence(
            id="ev_1",
            incident_id=inc.id,
            source="loki",
            kind=EvidenceKind.LOG,
            service="payment-service",
            summary="DB pool error",
            anomalous=True,
        )
    ]
    rc, pname, pstatus, perr = provider.analyze_with_status(inc, ev)
    assert pname == "gemini"
    assert pstatus == "error"
    assert perr is not None
    assert rc.insufficient_evidence is True
    assert rc.recommended_action == RemediationType.INVESTIGATE


def test_round2_ecommerce_payment_pool_100_to_10_demo_scenario(tmp_path):
    assert "payment-pool-exhaustion" in SCENARIOS
    res = evaluate_scenario(
        "payment-pool-exhaustion",
        settings=Settings(mock_mode=False, llm_provider="mock"),
        allow_heuristic_baseline=True,
    )
    report = res.report
    assert report.is_demo is True
    assert "DEMO DATA" in report.incident.title
    assert report.mode == "live"
    assert res.live_collectors == 7, [
        (c.source, c.status, c.error) for c in report.collector_statuses
    ]
    assert res.valid_citations >= 1
    assert res.unverified_citations == 0

    # Temporal + change attribution: blames DB_POOL_SIZE 100->10, excludes unrelated frontend deploy (-3m)
    ca = report.change_attribution
    assert ca is not None
    assert ca.suspected_change_id == "gh_dep_412"
    assert "gh_dep_419" in ca.innocent_deployments

    by_id = {c.change_id: c for c in ca.changes}
    assert any("100" in item or "10" in item for item in by_id["gh_dep_412"].config_changes)
    assert by_id["gh_dep_419"].classification == "innocent_unrelated_service"

    rc = report.root_cause
    assert rc.recommended_action == RemediationType.ROLLBACK
    assert "payment-service" in rc.affected_services
    assert rc.contradictory_evidence  # Healthy pod / innocent frontend deploy captured explicitly
    assert rc.claim_mappings and all(m.supported for m in rc.claim_mappings)

    # Markdown & SQLite Persistence check
    md = report_to_markdown(report)
    assert "DEMO / SYNTHETIC TELEMETRY" in md
    assert "Affected services" in md
    assert "Contradictory / Non-Supporting Evidence" in md

    db_url = f"sqlite:///{tmp_path / 'round2.db'}"
    store = ReportStore(Settings(mock_mode=True, llm_provider="mock", database_url=db_url))
    store.save(report)
    reloaded = ReportStore(Settings(mock_mode=True, llm_provider="mock", database_url=db_url)).get(
        report.id
    )
    assert reloaded is not None
    assert reloaded.is_demo is True
    assert reloaded.change_attribution is not None
    assert reloaded.change_attribution.suspected_change_id == "gh_dep_412"

    # Existing Validate & Remediate workflow remains intact and proposes pool 10 -> 100 rollback
    class _FastPassRunner(IsolatedTestRunner):
        def execute_selected(self, selected_tests):
            from incident_agent.models import TestCaseResult

            return (
                [TestCaseResult(test_id=t.test_id, runner=t.runner, status="passed", duration_ms=10.0) for t in selected_tests],
                {"sandbox_mode": "isolated_temp_subprocess"},
            )

    vr = run_fix_validation(report, runner=_FastPassRunner())
    report.validation_report = vr
    assert vr.proposed_fix.after_config.get("SQLALCHEMY_POOL_SIZE") == 100 or vr.proposed_fix.after_config.get("DB_POOL_SIZE") == 100
    assert vr.status == "pass"

    preview_dry_run(report, actor="round2-sre")
    record_remediation_decision(report, RemediationDecisionRequest(approved=True, approver="round2-sre"))
    executed = execute_remediation(report, RemediationExecuteRequest(actor="round2-sre"))
    assert executed.execution_status == "executed"


def test_round2_verify_integrations_reports_status_without_mock_substitution():
    from incident_agent.eval.verify_integrations import verify_integrations

    summary = verify_integrations(
        Settings(mock_mode=True, llm_provider="mock"),
        include_llm=True,
    )
    assert summary.error_count == 0
    assert summary.verified_live_count == 0
    # 7 collectors + postgres + redis + llm:mock = 10 checks
    assert len(summary.checks) == 10
    assert all(c.status == "unconfigured" for c in summary.checks)


def test_round2_proposed_fix_derives_pool_diff_for_config_change_action():
    from incident_agent.models import ChangeAttributionReport, ChangeRecord, Report, RootCause
    from incident_agent.validate import generate_proposed_fix

    report = Report(
        incident=Incident(title="Payment pool bottleneck", service="payment-service"),
        root_cause=RootCause(
            summary="DB_POOL_SIZE reduced from 100 to 10",
            recommended_action=RemediationType.CONFIG_CHANGE,
        ),
        change_attribution=ChangeAttributionReport(
            incident_onset_at=Incident(title="x").created_at,
            suspected_service="payment-service",
            suspected_change_id="gh_dep_412",
            changes=[
                ChangeRecord(
                    change_id="gh_dep_412",
                    source="github",
                    changed_files=["services/payment-service/config.py"],
                    config_changes=[
                        "services/payment-service/config.py: -DB_POOL_SIZE = 100",
                        "services/payment-service/config.py: +DB_POOL_SIZE = 10",
                    ],
                    affected_services=["payment-service"],
                )
            ],
        ),
    )
    fix = generate_proposed_fix(report)
    assert fix.action_type == RemediationType.ROLLBACK
    assert fix.before_config.get("DB_POOL_SIZE") == 10
    assert fix.after_config.get("DB_POOL_SIZE") == 100
    assert "+DB_POOL_SIZE = 100" in fix.config_diff
