"""End-to-end reproducible fault-injection tests in LIVE mode."""

from __future__ import annotations

from types import SimpleNamespace

from incident_agent.config import Settings
from incident_agent.eval.fault_injection import evaluate_scenario, main
from incident_agent.llm.gemini import GeminiProvider


def test_fault_injection_oomkill_live_collectors_and_metrics():
    settings = Settings(mock_mode=False, llm_provider="mock")
    res = evaluate_scenario(
        "oomkill-checkout", settings=settings, allow_heuristic_baseline=True
    )

    assert res.mode == "live"
    assert res.live_collectors == 6
    assert res.total_collectors == 6
    assert res.evidence_count >= 7
    assert res.anomalous_count >= 4
    assert res.valid_citations >= 1
    assert res.unverified_citations == 0
    assert res.citation_precision == 1.0
    assert res.action_matched is True
    assert res.human_gate_preserved is True
    assert res.duration_ms >= 0

    blob = " ".join(
        f"{e.summary} {e.detail or ''}" for e in res.report.evidence
    )
    assert "OOMKilled" in blob
    assert "exit_code=137" in blob
    assert "MemoryError" in blob
    assert "KubePodCrashLooping" in blob


def test_fault_injection_db_pool_latency_with_gemini_provider(monkeypatch):
    def _fake_generate(self, *, model, contents, config):
        # Cite the first two evidence IDs surfaced in the prompt.
        assert "[ev_1]" in contents
        return SimpleNamespace(
            text=(
                '{"summary": "Recent commit reduced SQLALCHEMY_POOL_SIZE causing timeouts.", '
                '"confidence": 0.93, '
                '"contributing_factors": ["[ev_1] p99 latency 6.4s", "[ev_4] QueuePool exhausted"], '
                '"evidence_refs": ["ev_1", "ev_4"], '
                '"recommended_action": "rollback", '
                '"recommendation_detail": "Revert commit a1b2c3d on api deployment.", '
                '"risk": "Low — reverts recent pool config change."}'
            )
        )

    monkeypatch.setattr(
        GeminiProvider,
        "_client",
        lambda self: SimpleNamespace(models=SimpleNamespace(generate_content=_fake_generate.__get__(self))),
    )

    settings = Settings(
        mock_mode=False, llm_provider="gemini", gemini_api_key="test-key"
    )
    res = evaluate_scenario("db-pool-latency", settings=settings)

    assert res.mode == "live"
    assert res.provider == "gemini"
    assert res.provider_status == "ok"
    assert res.live_collectors == 6
    assert res.valid_citations == 2
    assert res.unverified_citations == 0
    assert res.citation_precision == 1.0
    assert res.recommended_action == "rollback"
    assert res.action_matched is True
    assert res.human_gate_preserved is True


def test_fault_injection_cli_refuses_missing_gemini_key_without_flag(
    monkeypatch, capsys
):
    monkeypatch.setenv("MOCK_MODE", "false")
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    from incident_agent.config import get_settings

    get_settings.cache_clear()
    code = main(["--scenario", "oomkill-checkout"])
    captured = capsys.readouterr()
    assert code == 2
    assert "GEMINI_API_KEY" in captured.err or "gemini" in captured.err
