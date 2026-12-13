"""Phase 2 tests: change-aware temporal correlation, dependency graph, and Jaeger traces."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from incident_agent.agent import run_investigation
from incident_agent.agent.correlation import ServiceDependencyGraph, correlate_changes
from incident_agent.collectors import (
    GitHubCollector,
    JaegerTraceCollector,
    KubernetesCollector,
)
from incident_agent.config import Settings
from incident_agent.models import (
    CollectorStatus,
    Evidence,
    EvidenceKind,
    Incident,
    RemediationType,
    Severity,
)


def test_innocent_frontend_deployment_is_excluded_from_attribution():
    onset = datetime(2026, 12, 3, 10, 0, 0, tzinfo=timezone.utc)
    incident = Incident(
        title="Payment service DB pool timeout spike",
        service="payments",
        namespace="production",
        severity=Severity.CRITICAL,
        created_at=onset,
    )
    evidence = [
        Evidence(
            id="ev_1",
            source="prometheus",
            kind=EvidenceKind.METRIC,
            service="payments",
            summary="p99 latency 7.2s on payments",
            anomalous=True,
        ),
        Evidence(
            id="ev_2",
            source="loki",
            kind=EvidenceKind.LOG,
            service="payments",
            summary="QueuePool limit reached on payments",
            anomalous=True,
        ),
        Evidence(
            id="ev_3",
            source="github",
            kind=EvidenceKind.DEPLOYMENT,
            service="frontend",
            summary="Deployment shipped 5m ago to frontend (CSS spacing tweak)",
            anomalous=True,
            raw={
                "commit_sha": "fe11223",
                "deployment_id": "dep_frontend_99",
                "affected_services": ["frontend"],
                "changed_files": ["frontend/styles.css"],
                "commit_created_at": (onset - timedelta(minutes=12)).isoformat(),
                "commit_merged_at": (onset - timedelta(minutes=7)).isoformat(),
                "deployed_at": (onset - timedelta(minutes=5)).isoformat(),
            },
        ),
    ]
    report = correlate_changes(incident, evidence)
    assert report.suspected_change_id is None
    assert "dep_frontend_99" in report.innocent_deployments
    assert report.changes[0].classification == "innocent_unrelated_service"
    assert report.changes[0].service_relation == "unrelated"
    assert evidence[2].anomalous is False


def test_post_onset_deployment_is_excluded():
    onset = datetime(2026, 12, 3, 10, 0, 0, tzinfo=timezone.utc)
    incident = Incident(
        title="API 503 spike",
        service="api",
        namespace="production",
        created_at=onset,
    )
    evidence = [
        Evidence(
            id="ev_1",
            source="prometheus",
            kind=EvidenceKind.METRIC,
            service="api",
            summary="error_rate_5xx = 0.35",
            anomalous=True,
        ),
        Evidence(
            id="ev_2",
            source="github",
            kind=EvidenceKind.DEPLOYMENT,
            service="api",
            summary="Hotfix deployed 6 minutes AFTER incident onset",
            anomalous=True,
            raw={
                "commit_sha": "post999",
                "deployment_id": "dep_api_post",
                "affected_services": ["api"],
                "commit_created_at": (onset + timedelta(minutes=3)).isoformat(),
                "deployed_at": (onset + timedelta(minutes=6)).isoformat(),
            },
        ),
    ]
    report = correlate_changes(incident, evidence)
    assert report.suspected_change_id is None
    assert "dep_api_post" in report.post_onset_deployments
    assert report.changes[0].temporal_relation == "post_onset"
    assert report.changes[0].classification == "post_onset_unrelated"
    assert evidence[1].anomalous is False


def test_git_commit_timestamp_without_deployment_not_treated_as_deployed():
    onset = datetime(2026, 12, 3, 10, 0, 0, tzinfo=timezone.utc)
    incident = Incident(title="API latency spike", service="api", created_at=onset)
    evidence = [
        Evidence(
            id="ev_1",
            source="github",
            kind=EvidenceKind.DEPLOYMENT,
            service="api",
            summary="Commit abc1234 merged to branch without deployment",
            anomalous=True,
            raw={
                "commit_sha": "abc1234",
                "affected_services": ["api"],
                "commit_created_at": (onset - timedelta(minutes=4)).isoformat(),
                "deployed_at": None,
            },
        )
    ]
    report = correlate_changes(incident, evidence)
    assert report.suspected_change_id is None
    assert "abc1234" in report.unconfirmed_commits
    assert report.changes[0].classification == "commit_not_deployed"
    assert evidence[0].anomalous is False


def test_service_dependency_correlates_downstream_deployment_and_trace_edges():
    onset = datetime(2026, 12, 3, 10, 0, 0, tzinfo=timezone.utc)
    incident = Incident(title="API p99 latency spike", service="api", created_at=onset)
    evidence = [
        Evidence(
            id="ev_1",
            source="jaeger",
            kind=EvidenceKind.TRACE,
            service="api",
            summary="Trace failed across api -> checkout -> payments",
            anomalous=True,
            raw={
                "spans": [
                    {
                        "trace_id": "tr_1",
                        "span_id": "s1",
                        "parent_span_id": None,
                        "service_name": "api",
                        "operation_name": "GET /order",
                        "duration_ms": 5000.0,
                        "error": True,
                    },
                    {
                        "trace_id": "tr_1",
                        "span_id": "s2",
                        "parent_span_id": "s1",
                        "service_name": "payments",
                        "operation_name": "POST /charge",
                        "duration_ms": 4900.0,
                        "error": True,
                        "db_latency_ms": 4800.0,
                    },
                ]
            },
        ),
        Evidence(
            id="ev_2",
            source="github",
            kind=EvidenceKind.DEPLOYMENT,
            service="payments",
            summary="Deployment to payments reduced pool",
            anomalous=True,
            raw={
                "commit_sha": "pay555",
                "deployment_id": "dep_payments_55",
                "affected_services": ["payments"],
                "config_changes": ["payments/config.py: +SQLALCHEMY_POOL_SIZE = 3"],
                "commit_created_at": (onset - timedelta(minutes=15)).isoformat(),
                "deployed_at": (onset - timedelta(minutes=9)).isoformat(),
            },
        ),
    ]
    report = correlate_changes(incident, evidence)
    assert report.suspected_change_id == "dep_payments_55"
    assert report.changes[0].service_relation == "dependency"
    assert report.changes[0].classification == "likely_culprit"
    assert ("api", "payments") in report.dependency_edges

    graph = ServiceDependencyGraph()
    assert graph.classify_relation("api", ["payments"]) == "dependency"
    assert graph.classify_relation("payments", ["frontend"]) == "unrelated"


def test_github_collector_extracts_diffs_config_changes_and_deployments(monkeypatch):
    import httpx

    onset = datetime(2026, 12, 3, 10, 0, 0, tzinfo=timezone.utc)
    inc = Incident(title="Checkout slow", service="checkout", created_at=onset)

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
            if url.endswith("/commits"):
                return _FakeResp(
                    [
                        {
                            "sha": "deadbeef1234",
                            "commit": {
                                "message": "checkout: reduce pool size",
                                "author": {"date": (onset - timedelta(minutes=14)).isoformat()},
                            },
                        }
                    ]
                )
            if url.endswith("/deployments"):
                return _FakeResp(
                    [
                        {
                            "id": 77,
                            "sha": "deadbeef1234",
                            "environment": "production",
                            "created_at": (onset - timedelta(minutes=6)).isoformat(),
                            "payload": {"service": "checkout"},
                        }
                    ]
                )
            if url.endswith("/deployments/77/statuses"):
                return _FakeResp(
                    [{"state": "success", "created_at": (onset - timedelta(minutes=5)).isoformat()}]
                )
            if url.endswith("/commits/deadbeef1234/pulls"):
                return _FakeResp(
                    [{"number": 88, "merged_at": (onset - timedelta(minutes=9)).isoformat()}]
                )
            if url.endswith("/commits/deadbeef1234"):
                return _FakeResp(
                    {
                        "sha": "deadbeef1234",
                        "files": [
                            {
                                "filename": "services/checkout/db.py",
                                "patch": "-SQLALCHEMY_POOL_SIZE=20\n+SQLALCHEMY_POOL_SIZE=4",
                            }
                        ],
                    }
                )
            return _FakeResp({})

    monkeypatch.setattr(httpx, "Client", _FakeClient)
    live_settings = Settings(mock_mode=False, github_token="tok", github_repo="org/app")
    items, outcome = GitHubCollector(live_settings).collect_with_status(inc)
    assert outcome.status == CollectorStatus.LIVE
    assert len(items) == 1
    raw = items[0].raw
    assert raw["deployment_id"] == "gh_dep_77"
    assert raw["pr"] == 88
    assert raw["changed_files"] == ["services/checkout/db.py"]
    assert "SQLALCHEMY_POOL_SIZE=4" in (raw["code_diff"] or "")
    assert raw["config_changes"]
    assert raw["commit_created_at"] != raw["deployed_at"]


def test_kubernetes_collector_captures_rollout_history(monkeypatch):
    import kubernetes

    onset = datetime(2026, 12, 3, 10, 0, 0, tzinfo=timezone.utc)
    inc = Incident(title="OOMKilled", service="checkout", namespace="production", created_at=onset)

    dep = SimpleNamespace(
        metadata=SimpleNamespace(
            name="checkout",
            labels={"app": "checkout"},
            annotations={
                "deployment.kubernetes.io/revision": "12",
                "kubernetes.io/change-cause": "bump cache to 512Mi",
            },
        )
    )
    rs_new = SimpleNamespace(
        metadata=SimpleNamespace(
            name="checkout-rev12",
            creation_timestamp=onset - timedelta(minutes=7),
            annotations={"deployment.kubernetes.io/revision": "12"},
        ),
        spec=SimpleNamespace(
            template=SimpleNamespace(
                spec=SimpleNamespace(
                    containers=[
                        SimpleNamespace(
                            name="checkout",
                            image="ghcr.io/aegis/checkout:v2.1.0",
                            resources=SimpleNamespace(limits={"memory": "256Mi"}),
                        )
                    ]
                )
            )
        ),
    )
    rs_old = SimpleNamespace(
        metadata=SimpleNamespace(
            name="checkout-rev11",
            creation_timestamp=onset - timedelta(days=2),
            annotations={"deployment.kubernetes.io/revision": "11"},
        ),
        spec=SimpleNamespace(
            template=SimpleNamespace(
                spec=SimpleNamespace(
                    containers=[
                        SimpleNamespace(
                            name="checkout",
                            image="ghcr.io/aegis/checkout:v2.0.9",
                            resources=SimpleNamespace(limits={"memory": "512Mi"}),
                        )
                    ]
                )
            )
        ),
    )

    class _FakeCoreV1:
        def list_namespaced_pod(self, namespace, **kwargs):
            return SimpleNamespace(items=[])

        def list_namespaced_event(self, namespace, **kwargs):
            return SimpleNamespace(items=[])

    class _FakeAppsV1:
        def list_namespaced_deployment(self, namespace, **kwargs):
            return SimpleNamespace(items=[dep])

        def list_namespaced_replica_set(self, namespace, **kwargs):
            return SimpleNamespace(items=[rs_old, rs_new])

    monkeypatch.setattr(kubernetes.config, "load_kube_config", lambda **kw: None)
    monkeypatch.setattr(kubernetes.client, "CoreV1Api", _FakeCoreV1)
    monkeypatch.setattr(kubernetes.client, "AppsV1Api", _FakeAppsV1)

    live_settings = Settings(mock_mode=False, kubeconfig="/tmp/fake-kc")
    items, outcome = KubernetesCollector(live_settings).collect_with_status(inc)
    assert outcome.status == CollectorStatus.LIVE
    rollouts = [e for e in items if e.kind == EvidenceKind.DEPLOYMENT]
    assert len(rollouts) == 1
    assert rollouts[0].raw["rollout_revision"] == "12"
    assert rollouts[0].raw["rollout_history_count"] == 2
    assert any("image updated" in c for c in rollouts[0].raw["config_changes"])
    assert any("limits(checkout)" in c for c in rollouts[0].raw["config_changes"])


def test_jaeger_trace_collector_live_and_never_fabricates_when_unavailable(monkeypatch):
    import httpx

    inc = Incident(title="Slow DB", service="checkout")

    # Unconfigured -> explicit UNCONFIGURED, zero fabricated spans
    unconf = Settings(mock_mode=False, jaeger_url=None)
    items, outcome = JaegerTraceCollector(unconf).collect_with_status(inc)
    assert outcome.status == CollectorStatus.UNCONFIGURED
    assert items == []

    # Empty backend -> explicit 0 traces finding, no fabrication
    class _EmptyResp:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"data": []}

    class _EmptyClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, params=None):
            return _EmptyResp()

    monkeypatch.setattr(httpx, "Client", _EmptyClient)
    live = Settings(mock_mode=False, jaeger_url="http://localhost:16686")
    items, outcome = JaegerTraceCollector(live).collect_with_status(inc)
    assert outcome.status == CollectorStatus.LIVE
    assert len(items) == 1
    assert items[0].anomalous is False
    assert "0 traces" in items[0].summary


def test_end_to_end_investigation_excludes_innocent_deploy_in_mock_pipeline(
    monkeypatch, sample_incident
):
    from incident_agent.collectors import build_collectors as real_build

    onset = sample_incident.created_at

    def _custom_collectors(settings):
        cols = real_build(settings)
        for c in cols:
            if c.name == "github":
                monkeypatch.setattr(
                    c,
                    "_mock",
                    lambda inc: [
                        Evidence(
                            source="github",
                            kind=EvidenceKind.DEPLOYMENT,
                            service="frontend",
                            summary="Frontend CSS change deployed 4m ago",
                            anomalous=True,
                            raw={
                                "commit_sha": "fe001",
                                "deployment_id": "dep_fe_001",
                                "affected_services": ["frontend"],
                                "deployed_at": (onset - timedelta(minutes=4)).isoformat(),
                            },
                        )
                    ],
                )
        return cols

    monkeypatch.setattr("incident_agent.agent.graph.build_collectors", _custom_collectors)
    settings = Settings(mock_mode=True, llm_provider="mock")
    report = run_investigation(sample_incident, settings, use_langgraph=True)

    assert report.trace_summary is not None
    assert report.trace_summary.max_db_latency_ms > 0
    assert report.change_attribution is not None
    assert "dep_fe_001" in report.change_attribution.innocent_deployments
    assert report.change_attribution.suspected_change_id is None
    # Should NOT blame frontend deploy with ROLLBACK
    assert report.root_cause.recommended_action != RemediationType.ROLLBACK


def test_configured_service_dependencies_json_and_topology_file(tmp_path):
    from incident_agent.agent.correlation import load_configured_service_dependencies

    topo = tmp_path / "topology.json"
    topo.write_text('{"billing": ["fraud-check"], "fraud-check": ["ledger-db"]}', encoding="utf-8")

    edges = load_configured_service_dependencies(
        service_dependencies_json='[["api", "billing"]]',
        topology_file=str(topo),
    )
    assert ("api", "billing") in edges
    assert ("billing", "fraud-check") in edges
    assert ("fraud-check", "ledger-db") in edges

    onset = datetime(2026, 12, 3, 10, 0, 0, tzinfo=timezone.utc)
    incident = Incident(title="API billing outage", service="api", created_at=onset)
    ev = [
        Evidence(
            id="ev_1",
            source="github",
            kind=EvidenceKind.DEPLOYMENT,
            service="ledger-db",
            summary="Ledger DB schema change",
            anomalous=True,
            raw={
                "commit_sha": "ldg123",
                "deployment_id": "dep_ledger_1",
                "affected_services": ["ledger-db"],
                "deployed_at": (onset - timedelta(minutes=6)).isoformat(),
            },
        )
    ]
    attribution = correlate_changes(incident, ev, extra_edges=edges)
    assert attribution.suspected_change_id == "dep_ledger_1"
    assert attribution.changes[0].service_relation == "dependency"


def test_kubernetes_service_metadata_infers_dependency_edges():
    from types import SimpleNamespace

    from incident_agent.collectors.kubernetes import _infer_edges_from_container_spec

    containers = [
        SimpleNamespace(
            env=[
                SimpleNamespace(name="PAYMENT_SERVICE_URL", value="http://payments:8080/api"),
                SimpleNamespace(name="DATABASE_URL", value="postgresql://postgres:5432/app"),
            ]
        )
    ]
    edges = _infer_edges_from_container_spec(
        "checkout",
        containers,
        {"aegis.io/depends-on": "fraud-engine"},
        {"payments", "postgres", "fraud-engine"},
    )
    assert ("checkout", "fraud-engine") in edges
    assert ("checkout", "payments") in edges
    assert ("checkout", "postgres") in edges

    onset = datetime(2026, 12, 3, 10, 0, 0, tzinfo=timezone.utc)
    k8s_ev = Evidence(
        id="ev_k8s",
        source="kubernetes",
        kind=EvidenceKind.K8S_EVENT,
        service="checkout",
        summary="Pods Running",
        raw={"dependency_edges": [list(e) for e in edges]},
    )
    dep_ev = Evidence(
        id="ev_dep",
        source="github",
        kind=EvidenceKind.DEPLOYMENT,
        service="fraud-engine",
        summary="Deploy fraud-engine timeout config",
        anomalous=True,
        raw={
            "commit_sha": "frd1",
            "deployment_id": "dep_fraud_1",
            "affected_services": ["fraud-engine"],
            "deployed_at": (onset - timedelta(minutes=5)).isoformat(),
        },
    )
    inc = Incident(title="Checkout slow", service="checkout", created_at=onset)
    attr = correlate_changes(inc, [k8s_ev, dep_ev])
    assert attr.suspected_change_id == "dep_fraud_1"
    assert ("checkout", "fraud-engine") in attr.dependency_edges


def test_upstream_downstream_and_indirect_multi_hop_dependencies():
    graph = ServiceDependencyGraph(
        edges=[
            ("edge-web", "orders-gw"),
            ("orders-gw", "order-core"),
            ("order-core", "pricing-svc"),
            ("pricing-svc", "vault-db"),
        ]
    )
    assert graph.dependency_distance("edge-web", "vault-db") == 4
    assert "edge-web" in graph.upstream_services("order-core")
    assert "vault-db" in graph.downstream_services("order-core")

    onset = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc)
    inc = Incident(title="Order core DB timeout", service="order-core", created_at=onset)
    ev = [
        # 1) 2-hop indirect downstream dependency (order-core -> pricing-svc -> vault-db)
        Evidence(
            id="ev_leaf",
            source="github",
            kind=EvidenceKind.DEPLOYMENT,
            service="vault-db",
            summary="Vault DB connection parameter update",
            anomalous=True,
            raw={
                "commit_sha": "vdb1",
                "deployment_id": "dep_vault_indirect",
                "affected_services": ["vault-db"],
                "deployed_at": (onset - timedelta(minutes=7)).isoformat(),
            },
        ),
        # 2) Upstream caller very close in time (-1m) must NOT infer causality from proximity alone
        Evidence(
            id="ev_up",
            source="github",
            kind=EvidenceKind.DEPLOYMENT,
            service="edge-web",
            summary="Edge-web UI copy update",
            anomalous=True,
            raw={
                "commit_sha": "ew2",
                "deployment_id": "dep_edge_upstream",
                "affected_services": ["edge-web"],
                "deployed_at": (onset - timedelta(minutes=1)).isoformat(),
            },
        ),
        # 3) Completely unrelated service deployed 2m before onset
        Evidence(
            id="ev_unrel",
            source="github",
            kind=EvidenceKind.DEPLOYMENT,
            service="analytics-cron",
            summary="Analytics batch job tweak",
            anomalous=True,
            raw={
                "commit_sha": "ac3",
                "deployment_id": "dep_analytics_unrelated",
                "affected_services": ["analytics-cron"],
                "deployed_at": (onset - timedelta(minutes=2)).isoformat(),
            },
        ),
    ]
    report = correlate_changes(inc, ev, extra_edges=graph.edges)
    assert report.suspected_change_id == "dep_vault_indirect"
    assert "dep_edge_upstream" in report.innocent_deployments
    assert "dep_analytics_unrelated" in report.innocent_deployments
    assert "edge-web" in report.upstream_services
    assert "vault-db" in report.downstream_services

    by_id = {c.change_id: c for c in report.changes}
    assert by_id["dep_vault_indirect"].dependency_direction == "downstream"
    assert "2-hop indirect downstream dependency" in by_id["dep_vault_indirect"].explanation
    assert by_id["dep_edge_upstream"].dependency_direction == "upstream"
    assert by_id["dep_analytics_unrelated"].dependency_direction == "unrelated"
