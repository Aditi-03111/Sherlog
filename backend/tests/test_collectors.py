"""Tests for evidence collectors in mock mode."""

from __future__ import annotations

import pytest

from incident_agent.collectors import (
    COLLECTOR_CLASSES,
    AlertmanagerCollector,
    GitHubCollector,
    JaegerTraceCollector,
    JenkinsCollector,
    KubernetesCollector,
    LokiCollector,
    PrometheusCollector,
    build_collectors,
)
from incident_agent.config import Settings
from incident_agent.models import CollectorStatus, Evidence


def test_build_collectors_returns_all(settings):
    collectors = build_collectors(settings)
    assert len(collectors) == len(COLLECTOR_CLASSES)
    names = {c.name for c in collectors}
    assert names == {
        "prometheus",
        "alertmanager",
        "loki",
        "jaeger",
        "kubernetes",
        "github",
        "jenkins",
    }


@pytest.mark.parametrize(
    "collector_cls",
    [
        PrometheusCollector,
        AlertmanagerCollector,
        LokiCollector,
        JaegerTraceCollector,
        KubernetesCollector,
        GitHubCollector,
        JenkinsCollector,
    ],
)
def test_collector_returns_evidence(collector_cls, settings, sample_incident):
    collector = collector_cls(settings)
    evidence = collector.collect(sample_incident)
    assert evidence, f"{collector.name} returned no evidence"
    assert all(isinstance(e, Evidence) for e in evidence)
    assert all(e.source == collector.name for e in evidence)


def test_prometheus_flags_latency_anomaly(settings, sample_incident):
    evidence = PrometheusCollector(settings).collect(sample_incident)
    assert any(e.anomalous and "latency" in e.summary.lower() for e in evidence)


def test_github_flags_recent_deploy(settings, sample_incident):
    evidence = GitHubCollector(settings).collect(sample_incident)
    assert any(e.anomalous for e in evidence)


def test_alertmanager_flags_firing_critical_alert(settings, sample_incident):
    evidence = AlertmanagerCollector(settings).collect(sample_incident)
    assert any(e.anomalous for e in evidence)


def test_alertmanager_available_with_url(settings):
    settings.alertmanager_url = "http://localhost:9093"
    assert AlertmanagerCollector(settings).available() is True


def test_collectors_not_available_without_config(settings):
    # In mock settings none of the live endpoints are configured.
    for c in build_collectors(settings):
        assert c.available() is False


def test_kubernetes_available_with_kubeconfig(settings):
    settings.kubeconfig = "/some/path/kubeconfig.yaml"
    assert KubernetesCollector(settings).available() is True


def test_kubernetes_available_in_cluster(settings, monkeypatch):
    # No explicit kubeconfig, but running with an in-cluster service account
    # token should still report available (regression: previously only
    # checked `kubeconfig`, ignoring in-cluster credentials).
    collector = KubernetesCollector(settings)
    monkeypatch.setattr(collector, "_in_cluster", lambda: True)
    assert collector.available() is True


def test_kubernetes_unavailable_without_kubeconfig_or_incluster(settings, monkeypatch):
    collector = KubernetesCollector(settings)
    monkeypatch.setattr(collector, "_in_cluster", lambda: False)
    assert collector.available() is False


def test_mock_mode_returns_mock_status(settings, sample_incident):
    items, outcome = PrometheusCollector(settings).collect_with_status(sample_incident)
    assert items
    assert outcome.status == CollectorStatus.MOCK
    assert outcome.findings_count == len(items)
    assert outcome.error is None


def test_live_mode_unconfigured_collector_never_returns_mock(sample_incident):
    live_settings = Settings(mock_mode=False, prometheus_url=None)
    items, outcome = PrometheusCollector(live_settings).collect_with_status(sample_incident)
    assert items == []
    assert outcome.status == CollectorStatus.UNCONFIGURED
    assert outcome.findings_count == 0
    assert outcome.error is not None


def test_live_mode_failing_collector_surfaces_error_without_mock_fallback(
    sample_incident, monkeypatch
):
    live_settings = Settings(mock_mode=False, prometheus_url="http://localhost:9090")
    collector = PrometheusCollector(live_settings)

    def _boom(_incident):
        raise RuntimeError("prometheus connection refused")

    monkeypatch.setattr(collector, "_collect_live", _boom)
    items, outcome = collector.collect_with_status(sample_incident)
    assert items == []
    assert outcome.status == CollectorStatus.ERROR
    assert "prometheus connection refused" in (outcome.error or "")


def test_kubernetes_live_collects_oomkill_logs_and_warning_events(
    sample_incident, monkeypatch
):
    from types import SimpleNamespace

    import kubernetes

    pod = SimpleNamespace(
        metadata=SimpleNamespace(name="api-7f9c", labels={"app": "api"}),
        status=SimpleNamespace(
            phase="Running",
            container_statuses=[
                SimpleNamespace(
                    name="api",
                    restart_count=4,
                    state=SimpleNamespace(waiting=None, terminated=None),
                    last_state=SimpleNamespace(
                        terminated=SimpleNamespace(reason="OOMKilled", exit_code=137)
                    ),
                )
            ],
        ),
    )
    warn_event = SimpleNamespace(
        type="Warning",
        reason="OOMKilling",
        message="Memory cgroup out of memory: Killed process 123 (python)",
        count=3,
        involved_object=SimpleNamespace(name="api-7f9c"),
    )

    class _FakeCoreV1:
        def list_namespaced_pod(self, namespace, **kwargs):
            return SimpleNamespace(items=[pod])

        def read_namespaced_pod_log(self, **kwargs):
            return "FATAL: allocating 2Gi buffer\nKilled"

        def list_namespaced_event(self, namespace, **kwargs):
            return SimpleNamespace(items=[warn_event])

    monkeypatch.setattr(kubernetes.config, "load_kube_config", lambda **kw: None)
    monkeypatch.setattr(kubernetes.client, "CoreV1Api", _FakeCoreV1)

    live_settings = Settings(mock_mode=False, kubeconfig="/tmp/fake-kubeconfig")
    items, outcome = KubernetesCollector(live_settings).collect_with_status(sample_incident)

    assert outcome.status == CollectorStatus.LIVE
    assert any("OOMKilled" in e.summary and e.anomalous for e in items)
    assert any("exit_code=137" in (e.detail or "") for e in items)
    assert any("Killed process 123" in e.summary and e.anomalous for e in items)


def test_prometheus_live_scopes_queries_and_handles_empty_series(
    sample_incident, monkeypatch
):
    import httpx

    seen_queries = []

    class _FakeResp:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, params=None):
            q = params["query"]
            seen_queries.append(q)
            if "http_request_duration_seconds_bucket" in q:
                return _FakeResp({"data": {"result": [{"value": [0, "5.2"]}]}})
            return _FakeResp({"data": {"result": []}})

    monkeypatch.setattr(httpx, "Client", _FakeClient)
    live_settings = Settings(mock_mode=False, prometheus_url="http://localhost:9090")
    items, outcome = PrometheusCollector(live_settings).collect_with_status(sample_incident)

    assert outcome.status == CollectorStatus.LIVE
    assert all('service="api"' in q for q in seen_queries)
    assert any(e.anomalous and "5.2" in e.summary for e in items)
    assert any("no Prometheus series matched" in e.summary and not e.anomalous for e in items)


def test_loki_live_extracts_sample_log_lines(sample_incident, monkeypatch):
    import httpx

    class _FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "data": {
                    "result": [
                        {
                            "values": [
                                ["1700000000", "ERROR psycopg2.OperationalError: timeout"],
                                ["1700000001", "ERROR MemoryError: unable to allocate"],
                            ]
                        }
                    ]
                }
            }

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, params=None):
            return _FakeResp()

    monkeypatch.setattr(httpx, "Client", _FakeClient)
    live_settings = Settings(mock_mode=False, loki_url="http://localhost:3100")
    items, outcome = LokiCollector(live_settings).collect_with_status(sample_incident)

    assert outcome.status == CollectorStatus.LIVE
    assert len(items) == 1
    assert items[0].anomalous is True
    assert "psycopg2.OperationalError" in (items[0].detail or "")
    assert len(items[0].raw["sample_lines"]) == 2


def test_github_live_only_flags_recent_or_matching_commits(sample_incident, monkeypatch):
    from datetime import timedelta

    import httpx

    stale_dt = (sample_incident.created_at - timedelta(days=10)).isoformat()

    class _FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return [
                {
                    "sha": "old1234567",
                    "commit": {
                        "message": "docs: update README typo",
                        "committer": {"date": stale_dt},
                    },
                }
            ]

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, params=None):
            return _FakeResp()

    monkeypatch.setattr(httpx, "Client", _FakeClient)
    live_settings = Settings(
        mock_mode=False, github_token="tok", github_repo="org/repo"
    )
    items, outcome = GitHubCollector(live_settings).collect_with_status(sample_incident)

    assert outcome.status == CollectorStatus.LIVE
    assert len(items) == 1
    assert items[0].anomalous is False


def test_github_live_public_repo_works_without_token(sample_incident, monkeypatch):
    from datetime import timedelta

    import httpx

    seen_headers = []
    recent_dt = (sample_incident.created_at - timedelta(minutes=5)).isoformat()

    class _FakeResp:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    class _FakeClient:
        def __init__(self, *args, headers=None, **kwargs):
            seen_headers.append(dict(headers or {}))

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, params=None):
            if url.endswith("/commits"):
                return _FakeResp(
                    [
                        {
                            "sha": "pub1234567",
                            "commit": {
                                "message": "api: adjust pool size",
                                "author": {"date": recent_dt},
                            },
                        }
                    ]
                )
            return _FakeResp([])

    monkeypatch.setattr(httpx, "Client", _FakeClient)
    live_settings = Settings(
        mock_mode=False, github_token=None, github_repo="Aditi-03111/Sherlog"
    )
    collector = GitHubCollector(live_settings)
    assert collector.available() is True
    items, outcome = collector.collect_with_status(sample_incident)

    assert outcome.status == CollectorStatus.LIVE
    assert len(items) == 1
    assert "Authorization" not in seen_headers[0]
