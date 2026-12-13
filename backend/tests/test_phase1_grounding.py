"""Phase 1 tests: evidence grounding, Gemini schema/retries, security, and recollection."""

from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient

from incident_agent.agent import run_investigation
from incident_agent.collectors import PrometheusCollector
from incident_agent.config import Settings, get_settings
from incident_agent.llm.gemini import GeminiProvider
from incident_agent.llm.prompts import parse_root_cause
from incident_agent.main import create_app
from incident_agent.models import (
    CollectorOutcome,
    CollectorStatus,
    Evidence,
    EvidenceKind,
    Incident,
    RemediationType,
)
from incident_agent.security import redact_secrets


def test_evidence_records_source_timestamp_service_and_fingerprint(settings, sample_incident):
    report = run_investigation(sample_incident, settings, use_langgraph=False)
    assert report.evidence
    for ev in report.evidence:
        assert ev.id.startswith("ev_")
        assert ev.source
        assert ev.timestamp is not None
        assert ev.service == "api"
        assert ev.fingerprint and len(ev.fingerprint) == 16


def test_gemini_client_construction_compatible_with_installed_sdk():
    provider = GeminiProvider(api_key="AIzaFakeKey12345678901234567890", timeout_ms=5000)
    client = provider._client()
    assert client is not None


def test_gemini_retries_rate_limit_and_tracks_usage(monkeypatch):
    calls = {"n": 0}

    class _FakeModels:
        def generate_content(self, *, model, contents, config):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("429 RESOURCE_EXHAUSTED: rate limit exceeded")
            return SimpleNamespace(
                text=(
                    '{"summary": "DB pool exhaustion from commit a1b2c3d", '
                    '"confidence": 0.91, '
                    '"contributing_factors": ["[ev_1] p99 latency 8.1s"], '
                    '"evidence_refs": ["ev_1"], '
                    '"alternative_hypotheses": ['
                    '{"statement": "Downstream DB lock contention", "confidence": 0.25, '
                    '"evidence_refs": ["ev_1"], "rationale": "Slow queries could mimic pool exhaustion."}'
                    '], '
                    '"uncertainty_notes": [], '
                    '"insufficient_evidence": false, '
                    '"recommended_action": "rollback", '
                    '"recommendation_detail": "Revert commit a1b2c3d", '
                    '"risk": "Low"}'
                ),
                usage_metadata=SimpleNamespace(
                    prompt_token_count=320,
                    candidates_token_count=95,
                    total_token_count=415,
                ),
            )

    provider = GeminiProvider(
        api_key="AIzaFakeKey12345678901234567890",
        model="gemini-3.5-flash-lite",
        max_retries=2,
        retry_base_delay_s=0.0,
    )
    monkeypatch.setattr(provider, "_client", lambda: SimpleNamespace(models=_FakeModels()))

    ev = [
        Evidence(
            id="ev_1",
            source="prometheus",
            kind=EvidenceKind.METRIC,
            service="api",
            summary="p99 latency 8.1s",
            anomalous=True,
        )
    ]
    rc, name, status, err = provider.analyze_with_status(
        Incident(title="API latency", service="api"), ev
    )
    assert calls["n"] == 2
    assert name == "gemini"
    assert status == "ok"
    assert err is None
    assert rc.observed_facts and rc.observed_facts[0].evidence_id == "ev_1"
    assert len(rc.alternative_hypotheses) == 1
    assert rc.alternative_hypotheses[0].evidence_refs == ["ev_1"]
    assert rc.citation_audit is not None
    assert rc.citation_audit.validity_rate == 1.0
    assert provider.last_usage is not None
    assert provider.last_usage.prompt_tokens == 320
    assert provider.last_usage.completion_tokens == 95
    assert provider.last_usage.total_tokens == 415
    assert provider.last_usage.attempts == 2
    assert provider.last_usage.estimated_cost_usd > 0


def test_gemini_rate_limit_exhausted_preserves_partial_evidence_and_redacts_key(
    monkeypatch, sample_incident
):
    secret_key = "AIzaTestSecretKey9876543210987654321"

    class _RateLimitedGemini(GeminiProvider):
        def __init__(self):
            super().__init__(
                api_key=secret_key,
                model="gemini-3.5-flash-lite",
                max_retries=1,
                retry_base_delay_s=0.0,
            )

        def _client(self):
            class _Models:
                def generate_content(self, **kwargs):
                    raise RuntimeError(f"429 RESOURCE_EXHAUSTED with key {secret_key}")

            return SimpleNamespace(models=_Models())

    monkeypatch.setattr(
        PrometheusCollector,
        "_collect_live",
        lambda self, inc: [
            Evidence(source="prometheus", service="api", summary="p99=5.1s", anomalous=True)
        ],
    )
    monkeypatch.setattr("incident_agent.agent.graph.build_llm", lambda s: _RateLimitedGemini())

    live_settings = Settings(
        mock_mode=False,
        llm_provider="gemini",
        gemini_api_key=secret_key,
        prometheus_url="http://localhost:9090",
    )
    report = run_investigation(sample_incident, live_settings, use_langgraph=False)
    assert report.mode == "live"
    assert len(report.evidence) == 1
    assert report.provider_status == "error"
    assert report.provider_error_kind == "rate_limit"
    assert secret_key not in (report.provider_error or "")
    assert report.root_cause.insufficient_evidence is True
    assert report.root_cause.recommended_action == RemediationType.INVESTIGATE


def test_parse_root_cause_flags_partial_hallucinations_and_missing_collectors():
    ev = [
        Evidence(
            id="ev_1",
            source="prometheus",
            kind=EvidenceKind.METRIC,
            service="api",
            summary="p99 latency 6.2s",
            anomalous=True,
        )
    ]
    collector_statuses = [
        CollectorOutcome(source="prometheus", status=CollectorStatus.LIVE, findings_count=1, anomalous_count=1),
        CollectorOutcome(source="loki", status=CollectorStatus.UNCONFIGURED, error="not configured"),
    ]
    raw = (
        '{"summary": "Latency regression", "confidence": 0.85, '
        '"contributing_factors": ["[ev_1] p99 high", "[ev_777] fabricated log line"], '
        '"evidence_refs": ["ev_1", "ev_999"], '
        '"alternative_hypotheses": [{"statement": "Alt", "confidence": 0.3, "evidence_refs": ["ev_888"], "rationale": "x"}], '
        '"uncertainty_notes": [], "insufficient_evidence": false, '
        '"recommended_action": "rollback", "recommendation_detail": "Revert", "risk": "Low"}'
    )
    rc = parse_root_cause(
        raw,
        valid_evidence_ids={"ev_1"},
        evidence=ev,
        collector_statuses=collector_statuses,
    )
    assert rc.evidence_refs == ["ev_1"]
    assert set(rc.unverified_refs) == {"ev_999", "ev_777", "ev_888"}
    assert rc.citation_audit is not None
    assert rc.citation_audit.has_hallucinations is True
    assert len(rc.observed_facts) == 1
    assert rc.observed_facts[0].evidence_id == "ev_1"
    assert rc.alternative_hypotheses[0].evidence_refs == []
    assert rc.alternative_hypotheses[0].unverified_refs == ["ev_888"]
    assert any("unverified evidence refs" in n.lower() for n in rc.uncertainty_notes)
    assert any("loki (unconfigured)" in n.lower() for n in rc.uncertainty_notes)


def test_recollection_preserves_evidence_ids_and_widens_live_lookback(
    monkeypatch, sample_incident
):
    seen_lookbacks = []

    def _collect_live(self, inc):
        seen_lookbacks.append(self._lookback_minutes)
        if self._lookback_minutes <= 15:
            return [Evidence(source="prometheus", summary="initial p99=2.0s", anomalous=True)]
        return [
            Evidence(source="prometheus", summary="initial p99=2.0s", anomalous=True),
            Evidence(source="prometheus", summary="earlier spike p99=7.4s", anomalous=True),
        ]

    class _LowThenHighLLM:
        name = "gemini"

        def __init__(self):
            self.calls = 0
            self.last_usage = None

        def analyze_with_status(self, inc, ev, similar_incidents=None, collector_statuses=None):
            self.calls += 1
            from incident_agent.models import RootCause

            if self.calls == 1:
                return (
                    RootCause(summary="unclear", confidence=0.3, evidence_refs=["ev_1"]),
                    "gemini",
                    "ok",
                    None,
                )
            return (
                RootCause(summary="confirmed spike", confidence=0.88, evidence_refs=["ev_1", "ev_2"]),
                "gemini",
                "ok",
                None,
            )

    monkeypatch.setattr(PrometheusCollector, "_collect_live", _collect_live)
    fake_llm = _LowThenHighLLM()
    monkeypatch.setattr("incident_agent.agent.graph.build_llm", lambda s: fake_llm)

    live_settings = Settings(
        mock_mode=False,
        llm_provider="gemini",
        gemini_api_key="AIzaFakeKey12345678901234567890",
        prometheus_url="http://localhost:9090",
    )
    report = run_investigation(sample_incident, live_settings, use_langgraph=False)
    assert seen_lookbacks == [15, 60]
    assert report.recollection_triggered is True
    assert report.lookback_minutes == 60
    # Deduplicated: initial item kept at ev_1, new widened item added as ev_2
    assert [e.id for e in report.evidence] == ["ev_1", "ev_2"]


def test_secret_redaction_and_optional_api_auth(monkeypatch):
    msg = "Failed calling https://user:supersecret@jenkins.local with Bearer tok123456789 and AIzaSyD12345678901234567890"
    redacted = redact_secrets(msg, extra_secrets=["supersecret"])
    assert "supersecret" not in redacted
    assert "tok123456789" not in redacted
    assert "AIzaSyD12345678901234567890" not in redacted

    monkeypatch.setenv("MOCK_MODE", "true")
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    monkeypatch.setenv("API_AUTH_TOKEN", "top-secret-aegis-token")
    get_settings.cache_clear()

    client = TestClient(create_app())
    assert client.get("/health").status_code == 200
    assert client.get("/health").json()["auth_enabled"] is True
    assert client.get("/reports").status_code == 401
    assert client.post("/investigate", json={"title": "Auth check"}).status_code == 401
    ok = client.post(
        "/investigate",
        json={"title": "Auth check"},
        headers={"Authorization": "Bearer top-secret-aegis-token"},
    )
    assert ok.status_code == 200
    get_settings.cache_clear()


def test_collector_retries_transient_503(sample_incident, monkeypatch):
    import httpx

    attempts = {"count": 0}

    class _FakeResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload

        def raise_for_status(self):
            if self.status_code >= 400:
                raise httpx.HTTPStatusError(
                    "err", request=None, response=SimpleNamespace(status_code=self.status_code)
                )

        def json(self):
            return self._payload

    class _FlakyClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, params=None):
            attempts["count"] += 1
            if attempts["count"] == 1:
                return _FakeResp(503, {})
            return _FakeResp(200, {"data": {"result": []}})

    monkeypatch.setattr(httpx, "Client", _FlakyClient)
    live_settings = Settings(
        mock_mode=False,
        prometheus_url="http://localhost:9090",
        collector_max_retries=1,
    )
    items, outcome = PrometheusCollector(live_settings).collect_with_status(sample_incident)
    assert outcome.status == CollectorStatus.LIVE
    assert len(items) == 4
    assert attempts["count"] == 5  # 1 failed + 4 succeeded queries


def test_gemini_provider_handles_legacy_sdk_schema_ref_rejection(monkeypatch):
    calls = []

    class _FakeModels:
        def generate_content(self, *, model, contents, config):
            calls.append(getattr(config, "response_schema", None))
            if getattr(config, "response_schema", None) is not None:
                raise ValueError(
                    "2 validation errors for Schema\nproperties.alternative_hypotheses.items.$ref"
                )
            return SimpleNamespace(
                text='{"summary": "DB pool size 5", "confidence": 0.9, "evidence_refs": ["ev_1"], "recommended_action": "rollback"}',
                usage_metadata=SimpleNamespace(prompt_token_count=100, candidates_token_count=40, total_token_count=140),
            )

    provider = GeminiProvider(api_key="AIzaFakeKey12345678901234567890")
    monkeypatch.setattr(provider, "_client", lambda: SimpleNamespace(models=_FakeModels()))
    ev = [Evidence(id="ev_1", source="prometheus", summary="p99=6s", anomalous=True)]
    rc, _, status, _ = provider.analyze_with_status(Incident(title="slow", service="api"), ev)
    assert status == "ok"
    assert rc.evidence_refs == ["ev_1"]
    assert len(calls) == 2 and calls[0] is not None and calls[1] is None


def test_claim_level_evidence_mapping_rejects_unrelated_existing_citations():
    from incident_agent.llm.prompts import parse_root_cause
    from incident_agent.models import EvidenceKind, Severity

    ev_list = [
        Evidence(
            id="ev_css",
            source="github",
            kind=EvidenceKind.DEPLOYMENT,
            service="frontend",
            summary="Frontend CSS spacing deploy 2m before onset",
            detail="[innocent_unrelated_service] unrelated frontend change",
            severity=Severity.INFO,
            anomalous=False,
        ),
        Evidence(
            id="ev_cpu",
            source="prometheus",
            kind=EvidenceKind.METRIC,
            service="api",
            summary="CPU usage is healthy at 18%",
            severity=Severity.INFO,
            anomalous=False,
        ),
        Evidence(
            id="ev_oom",
            source="kubernetes",
            kind=EvidenceKind.K8S_EVENT,
            service="checkout-worker",
            summary="Pod checkout-worker killed with OOMKilled (exit_code=137)",
            severity=Severity.CRITICAL,
            anomalous=True,
        ),
    ]
    # Existing IDs ev_css (excluded innocent deploy) and ev_cpu (healthy CPU) are cited for DB pool fault
    llm_json = (
        '{"summary": "PostgreSQL database connection pool exhausted due to faulty deployment", '
        '"confidence": 0.91, '
        '"contributing_factors": ["[ev_cpu] Database pool saturated", "[ev_oom] Worker OOMKilled exit 137"], '
        '"evidence_refs": ["ev_css", "ev_cpu"], '
        '"alternative_hypotheses": [{"statement": "Container OOMKilled under load", "confidence": 0.4, "evidence_refs": ["ev_oom"], "rationale": "Exit 137 observed"}], '
        '"uncertainty_notes": [], "insufficient_evidence": false, '
        '"recommended_action": "rollback", "recommendation_detail": "Rollback", "risk": "Low"}'
    )
    rc = parse_root_cause(llm_json, evidence=ev_list)
    assert rc.claim_mappings
    summary_map = next(m for m in rc.claim_mappings if m.claim_id == "claim_summary")
    assert summary_map.supported is False
    assert summary_map.verified_support_ids == []
    assert set(summary_map.weak_or_mismatch_ids) == {"ev_css", "ev_cpu"}
    assert rc.insufficient_evidence is True
    assert rc.confidence < 0.5
    assert rc.recommended_action.value == "investigate"
    assert rc.citation_audit is not None
    assert rc.citation_audit.weak_citations_count >= 2
    assert rc.citation_audit.unsupported_claims_count >= 1
    assert any("claim-level audit" in n.lower() for n in rc.uncertainty_notes)

    alt_map = next(m for m in rc.claim_mappings if m.claim_id == "hyp_2")
    assert alt_map.supported is True
    assert alt_map.verified_support_ids == ["ev_oom"]


def test_counterevidence_checks_current_report_source_and_id():
    evidence = [
        Evidence(
            id="ev_frontend",
            source="github",
            kind=EvidenceKind.DEPLOYMENT,
            summary="Frontend was deployed after onset",
            detail="[post_onset_unrelated] Deployed after onset.",
        ),
        Evidence(
            id="ev_no_source",
            source="",
            summary="An unspecified report claimed a timeout",
        ),
    ]
    root = parse_root_cause(
        '{"summary":"Possible deployment regression",'
        '"evidence_refs":["ev_no_source"],'
        '"contradictory_evidence":['
        '{"evidence_id":"ev_frontend","explanation":"Frontend deployed after onset"},'
        '{"evidence_id":"ev_previous","explanation":"Prior incident evidence"}]}',
        evidence=evidence,
    )
    assert not root.evidence_refs
    assert set(root.unverified_refs) == {"ev_no_source", "ev_previous"}
    assert [item.evidence_id for item in root.contradictory_evidence] == ["ev_frontend"]


def test_claim_level_evidence_mapping_verifies_aligned_claims():
    from incident_agent.llm.prompts import parse_root_cause
    from incident_agent.models import EvidenceKind, Severity

    ev_list = [
        Evidence(
            id="ev_db",
            source="loki",
            kind=EvidenceKind.LOG,
            service="api",
            summary="psycopg2 OperationalError: QueuePool limit timeout on database",
            severity=Severity.HIGH,
            anomalous=True,
        ),
        Evidence(
            id="ev_dep",
            source="github",
            kind=EvidenceKind.DEPLOYMENT,
            service="api",
            summary="Deployed SQLALCHEMY_POOL_SIZE=5 change",
            severity=Severity.HIGH,
            anomalous=True,
        ),
    ]
    llm_json = (
        '{"summary": "Recent deployment reduced PostgreSQL connection pool causing DB timeouts", '
        '"confidence": 0.9, '
        '"contributing_factors": ["[ev_db] QueuePool timeout errors in api logs"], '
        '"evidence_refs": ["ev_db", "ev_dep"], '
        '"alternative_hypotheses": [], "uncertainty_notes": [], "insufficient_evidence": false, '
        '"recommended_action": "rollback", "recommendation_detail": "Revert pool config", "risk": "Low"}'
    )
    rc = parse_root_cause(llm_json, evidence=ev_list)
    assert rc.insufficient_evidence is False
    assert rc.citation_audit is not None
    assert rc.citation_audit.claim_support_rate == 1.0
    assert rc.citation_audit.weak_citations_count == 0
    assert all(m.supported for m in rc.claim_mappings)
