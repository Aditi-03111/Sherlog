"""Tests for the pluggable LLM layer."""

from __future__ import annotations

from incident_agent.config import Settings
from incident_agent.llm import MockProvider, build_llm, build_llm_with_status
from incident_agent.llm.base import LLMProvider
from incident_agent.llm.heuristics import heuristic_root_cause
from incident_agent.llm.prompts import build_user_prompt, parse_root_cause
from incident_agent.models import (
    Evidence,
    EvidenceKind,
    Incident,
    RemediationType,
)


def _deploy_and_db_evidence() -> list[Evidence]:
    return [
        Evidence(
            source="prometheus",
            kind=EvidenceKind.METRIC,
            summary="p99 latency spiked to 8s",
            anomalous=True,
        ),
        Evidence(
            source="loki",
            kind=EvidenceKind.LOG,
            summary="database connection timeout errors",
            anomalous=True,
        ),
        Evidence(
            source="github",
            kind=EvidenceKind.DEPLOYMENT,
            summary="deployment shipped 8 minutes ago",
            anomalous=True,
        ),
    ]


def test_factory_returns_mock_in_mock_mode(settings):
    llm = build_llm(settings)
    assert isinstance(llm, MockProvider)
    assert llm.name == "mock"


def test_factory_falls_back_when_no_api_key():
    s = Settings(mock_mode=False, llm_provider="gemini", gemini_api_key=None)
    llm = build_llm(s)
    assert isinstance(llm, MockProvider)


def test_heuristic_recommends_rollback():
    incident = Incident(title="latency spike")
    rc = heuristic_root_cause(incident, _deploy_and_db_evidence())
    assert rc.recommended_action == RemediationType.ROLLBACK
    assert rc.confidence >= 0.8
    assert rc.contributing_factors


def test_heuristic_detects_oom():
    incident = Incident(title="pods dying")
    evidence = [
        Evidence(source="k8s", summary="Pod OOMKilled", anomalous=True),
    ]
    rc = heuristic_root_cause(incident, evidence)
    assert rc.recommended_action == RemediationType.SCALE


def test_heuristic_detects_crashloop():
    incident = Incident(title="pods dying")
    evidence = [
        Evidence(source="k8s", summary="Pod stuck in CrashLoopBackOff", anomalous=True),
    ]
    rc = heuristic_root_cause(incident, evidence)
    assert rc.recommended_action == RemediationType.RESTART


def test_heuristic_ignores_unrelated_backoff_mentions():
    # A generic retry/backoff log line should NOT be misread as
    # CrashLoopBackOff (regression: previously matched on "backoff" alone).
    incident = Incident(title="retries observed")
    evidence = [
        Evidence(
            source="loki",
            summary="Client using exponential backoff before retrying request",
            anomalous=True,
        ),
    ]
    rc = heuristic_root_cause(incident, evidence)
    assert rc.recommended_action != RemediationType.RESTART


def test_mock_provider_analyze(settings):
    incident = Incident(title="latency spike")
    rc = MockProvider().analyze(incident, _deploy_and_db_evidence())
    assert rc.summary
    assert 0.0 <= rc.confidence <= 1.0


def test_parse_root_cause_handles_fenced_json():
    text = (
        "Here is the result:\n```json\n"
        '{"summary": "bad deploy", "confidence": 0.9, '
        '"recommended_action": "rollback"}\n```'
    )
    rc = parse_root_cause(text)
    assert rc.summary == "bad deploy"
    assert rc.confidence == 0.9
    assert rc.recommended_action == RemediationType.ROLLBACK


def test_parse_root_cause_handles_garbage():
    rc = parse_root_cause("not json at all")
    assert rc.summary == "Undetermined root cause"
    assert rc.confidence == 0.0


def test_parse_root_cause_handles_trailing_prose_after_json():
    # Regression: a greedy brace-match used to span from the first "{" to
    # the last "}" in the whole text, swallowing trailing commentary and
    # producing invalid JSON.
    text = (
        '{"summary": "deploy broke it", "confidence": 0.9}\n'
        "Let me know if you need more detail. Some more {curly} text after."
    )
    rc = parse_root_cause(text)
    assert rc.summary == "deploy broke it"
    assert rc.confidence == 0.9


def test_parse_root_cause_handles_leading_prose_with_stray_braces():
    text = (
        "Note: {this is not json}\n"
        '{"summary": "real one", "confidence": 0.5}'
    )
    rc = parse_root_cause(text)
    assert rc.summary == "real one"
    assert rc.confidence == 0.5


def test_build_user_prompt_includes_evidence():
    incident = Incident(title="latency spike", service="api")
    prompt = build_user_prompt(incident, _deploy_and_db_evidence())
    assert "latency spike" in prompt
    assert "database connection timeout" in prompt
    assert "[ANOMALY]" in prompt


class _FakeLLM(LLMProvider):
    """A provider whose complete() returns canned JSON, to test analyze()."""

    name = "fake"

    def __init__(self, payload: str):
        super().__init__("fake-model")
        self._payload = payload

    def complete(self, system: str, user: str) -> str:
        return self._payload


def test_base_analyze_uses_llm_output():
    llm = _FakeLLM('{"summary": "custom cause", "confidence": 0.77, '
                   '"recommended_action": "restart"}')
    rc = llm.analyze(Incident(title="x"), [])
    assert rc.summary == "custom cause"
    assert rc.recommended_action == RemediationType.RESTART


def test_base_analyze_falls_back_on_bad_output():
    llm = _FakeLLM("total garbage, no json")
    rc = llm.analyze(Incident(title="x"), _deploy_and_db_evidence())
    # Falls back to heuristic -> rollback for deploy+db signature.
    assert rc.recommended_action == RemediationType.ROLLBACK


def test_live_mode_build_llm_with_status_reports_missing_key():
    s = Settings(mock_mode=False, llm_provider="gemini", gemini_api_key=None)
    llm, name, status, err = build_llm_with_status(s)
    assert llm is None
    assert name == "gemini"
    assert status == "unconfigured"
    assert err is not None and "gemini" in err


class _ExplodingLLM(LLMProvider):
    name = "gemini"

    def __init__(self):
        super().__init__("gemini-1.5-flash")

    def complete(self, system: str, user: str) -> str:
        raise RuntimeError("401 invalid API key")


def test_analyze_with_status_surfaces_error_without_silent_heuristic():
    llm = _ExplodingLLM()
    rc, name, status, err = llm.analyze_with_status(
        Incident(title="latency spike"), _deploy_and_db_evidence()
    )
    assert name == "gemini"
    assert status == "error"
    assert err is not None and "401 invalid API key" in err
    assert rc.confidence == 0.0
    assert rc.recommended_action == RemediationType.INVESTIGATE


def test_parse_root_cause_filters_unverified_evidence_citations():
    text = (
        '{"summary": "DB pool exhaustion", "confidence": 0.88, '
        '"evidence_refs": ["ev_1", "ev_999", "[ev_2]"], '
        '"recommended_action": "rollback"}'
    )
    rc = parse_root_cause(text, valid_evidence_ids={"ev_1", "ev_2"})
    assert rc.evidence_refs == ["ev_1", "ev_2"]
    assert rc.unverified_refs == ["ev_999"]


def test_analyze_with_status_rejects_ungrounded_citations():
    ev = _deploy_and_db_evidence()
    ev[0].id = "ev_1"
    llm = _FakeLLM(
        '{"summary": "hallucinated cause", "confidence": 0.9, '
        '"evidence_refs": ["ev_404"], "recommended_action": "rollback"}'
    )
    rc, _, status, err = llm.analyze_with_status(Incident(title="latency"), [ev[0]])
    assert status == "error"
    assert "citation" in (err or "").lower()
    assert rc.confidence == 0.0
    assert rc.evidence_refs == []


def test_gemini_provider_uses_google_genai_json_mode(monkeypatch):
    from types import SimpleNamespace

    from incident_agent.llm.gemini import GeminiProvider

    captured = {}

    class _FakeModels:
        def generate_content(self, *, model, contents, config):
            captured["model"] = model
            captured["contents"] = contents
            captured["config"] = config
            return SimpleNamespace(
                text=(
                    '{"summary": "DB pool regression in deploy", "confidence": 0.91, '
                    '"contributing_factors": ["[ev_1] p99 latency 8.1s"], '
                    '"evidence_refs": ["ev_1"], "recommended_action": "rollback", '
                    '"recommendation_detail": "Revert commit", "risk": "Low"}'
                )
            )

    provider = GeminiProvider(api_key="fake-key", model="gemini-3.5-flash-lite")
    monkeypatch.setattr(provider, "_client", lambda: SimpleNamespace(models=_FakeModels()))

    ev = _deploy_and_db_evidence()
    ev[0].id = "ev_1"
    rc, name, status, err = provider.analyze_with_status(
        Incident(title="API latency", service="api"), [ev[0]]
    )
    assert name == "gemini"
    assert status == "ok"
    assert err is None
    assert rc.evidence_refs == ["ev_1"]
    assert rc.confidence == 0.91
    assert captured["model"] == "gemini-3.5-flash-lite"
    assert captured["config"].response_mime_type == "application/json"
    assert "[ev_1]" in captured["contents"]
