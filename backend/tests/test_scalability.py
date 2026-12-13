"""Scalability, concurrency, worker-queue, DB optimization, and horizontal-state tests."""

from __future__ import annotations

import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from types import SimpleNamespace

from fastapi.testclient import TestClient

from incident_agent.agent import run_investigation
from incident_agent.collectors import kubernetes
from incident_agent.config import Settings
from incident_agent.jobs import JobStore, reset_job_store
from incident_agent.main import create_app
from incident_agent.models import (
    CollectorOutcome,
    CollectorStatus,
    Evidence,
    EvidenceKind,
    Incident,
    JobStatus,
    Report,
    RootCause,
    Severity,
)
from incident_agent.remediate import IsolatedDemoTarget
from incident_agent.store import (
    ReportConcurrencyError,
    ReportStore,
    get_store,
    reset_store,
)
from incident_agent.worker import process_job, run_worker_loop, run_worker_once


class _FakeDistributedRedis:
    """Thread-safe in-memory Redis stand-in supporting SET NX EX, Lua unlock, ZSET, and Queue lists."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._kv: dict[str, str] = {}
        self._zsets: dict[str, dict[str, float]] = {}
        self._lists: dict[str, list[str]] = {}

    def ping(self) -> bool:
        return True

    def pipeline(self):
        return _FakePipeline(self)

    def set(self, key: str, value: str, nx: bool = False, ex: int | None = None) -> bool:
        del ex
        with self._lock:
            if nx and key in self._kv:
                return False
            self._kv[key] = value
            return True

    def get(self, key: str):
        with self._lock:
            return self._kv.get(key)

    def eval(self, script: str, numkeys: int, *args):
        del script, numkeys
        key, expected = args[0], args[1]
        with self._lock:
            if self._kv.get(key) == expected:
                del self._kv[key]
                return 1
            return 0

    def zadd(self, key: str, mapping: dict[str, float]):
        with self._lock:
            z = self._zsets.setdefault(key, {})
            z.update(mapping)

    def zcard(self, key: str) -> int:
        with self._lock:
            return len(self._zsets.get(key, {}))

    def zrevrange(self, key: str, start: int, end: int) -> list[str]:
        with self._lock:
            ordered = sorted(
                self._zsets.get(key, {}).items(),
                key=lambda kv: kv[1],
                reverse=True,
            )
            stop = None if end < 0 else end + 1
            return [k for k, _ in ordered[start:stop]]

    def lpush(self, key: str, value: str):
        with self._lock:
            lst = self._lists.setdefault(key, [])
            lst.insert(0, value)
            return len(lst)

    def rpop(self, key: str):
        with self._lock:
            lst = self._lists.get(key, [])
            return lst.pop() if lst else None

    def brpop(self, key: str, timeout: int = 1):
        del timeout
        val = self.rpop(key)
        return (key, val) if val is not None else None


class _FakePipeline:
    def __init__(self, parent: _FakeDistributedRedis) -> None:
        self._parent = parent
        self._ops: list[tuple[str, tuple, dict]] = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def set(self, *args, **kwargs):
        self._ops.append(("set", args, kwargs))

    def zadd(self, *args, **kwargs):
        self._ops.append(("zadd", args, kwargs))

    def execute(self):
        for method, args, kwargs in self._ops:
            getattr(self._parent, method)(*args, **kwargs)


def _wire_isolated_api(monkeypatch, tmp_path):
    db_url = f"sqlite:///{tmp_path / 'scale.db'}"
    cfg = Settings(mock_mode=True, llm_provider="mock", database_url=db_url)
    reset_store()
    reset_job_store()
    monkeypatch.setattr("incident_agent.config.get_settings", lambda: cfg)
    monkeypatch.setattr("incident_agent.api.get_settings", lambda: cfg)
    monkeypatch.setattr("incident_agent.main.get_settings", lambda: cfg)
    monkeypatch.setattr("incident_agent.store.get_settings", lambda: cfg)
    monkeypatch.setattr("incident_agent.jobs.get_settings", lambda: cfg)
    monkeypatch.setattr("incident_agent.worker.get_settings", lambda: cfg)
    store = ReportStore(cfg)
    jstore = JobStore(cfg)
    monkeypatch.setattr("incident_agent.store._store", store)
    monkeypatch.setattr("incident_agent.jobs._job_store", jstore)
    return cfg, store, jstore, TestClient(create_app())


def test_concurrent_incident_submissions_are_isolated(tmp_path, monkeypatch):
    _cfg, _store, _jstore, client = _wire_isolated_api(monkeypatch, tmp_path)

    def _submit(i: int):
        svc = ["api", "payments", "checkout", "auth"][i % 4]
        resp = client.post(
            "/investigate",
            json={
                "title": f"Concurrent fault #{i} on {svc}",
                "service": svc,
                "severity": "high",
            },
        )
        assert resp.status_code == 200, resp.text
        return resp.json()

    with ThreadPoolExecutor(max_workers=8) as pool:
        reports = list(pool.map(_submit, range(16)))

    report_ids = {r["id"] for r in reports}
    incident_ids = {r["incident"]["id"] for r in reports}
    assert len(report_ids) == 16
    assert len(incident_ids) == 16

    for rep in reports:
        inc_id = rep["incident"]["id"]
        assert rep["evidence"]
        assert all(ev["incident_id"] == inc_id for ev in rep["evidence"])

    listed = client.get("/reports?limit=50&offset=0")
    assert listed.status_code == 200
    assert listed.json()["total"] == 16


def test_simultaneous_duplicate_idempotency_key_returns_single_report(tmp_path, monkeypatch):
    _cfg, _store, _jstore, client = _wire_isolated_api(monkeypatch, tmp_path)

    def _submit(_i: int):
        return client.post(
            "/investigate",
            headers={"Idempotency-Key": "dedup-incident-001"},
            json={"title": "Duplicate checkout webhook alert", "service": "checkout"},
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        responses = list(pool.map(_submit, range(6)))

    assert all(r.status_code == 200 for r in responses)
    ids = {r.json()["id"] for r in responses}
    assert len(ids) == 1
    assert any(r.headers.get("X-Idempotency-Replay") == "true" for r in responses)

    listed = client.get("/reports?limit=20&offset=0").json()
    assert listed["total"] == 1


def test_legacy_sqlite_migration_indexes_and_summary_filters(tmp_path):
    db_file = tmp_path / "legacy.db"
    legacy_report = Report(
        incident=Incident(title="Legacy pool error", service="payments", severity=Severity.CRITICAL),
        root_cause=RootCause(summary="pool exhaustion", confidence=0.9),
    )
    conn = sqlite3.connect(db_file)
    conn.execute(
        "CREATE TABLE incident_reports (id VARCHAR(64) PRIMARY KEY, generated_at VARCHAR(64) NOT NULL, payload TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO incident_reports (id, generated_at, payload) VALUES (?, ?, ?)",
        (legacy_report.id, legacy_report.generated_at.isoformat(), legacy_report.model_dump_json()),
    )
    conn.commit()
    conn.close()

    cfg = Settings(mock_mode=True, llm_provider="mock", database_url=f"sqlite:///{db_file}")
    store = ReportStore(cfg)

    new_report = Report(
        incident=Incident(title="New auth failure", service="auth", severity=Severity.LOW),
        root_cause=RootCause(summary="token expiry", confidence=0.8),
        approved=True,
    )
    store.save(new_report)

    payments_summaries, p_total = store.list_report_summaries(service="payments")
    assert p_total == 1
    assert payments_summaries[0].id == legacy_report.id

    auth_summaries, a_total = store.list_report_summaries(service="auth", approved=True)
    assert a_total == 1
    assert auth_summaries[0].id == new_report.id
    assert store.pool_metrics()["enabled"] is True


def test_optimistic_versioning_and_multi_replica_redis_statelessness(tmp_path):
    cfg_sql = Settings(mock_mode=True, llm_provider="mock", database_url=f"sqlite:///{tmp_path / 'opt.db'}")
    replica_a = ReportStore(cfg_sql)
    replica_b = ReportStore(cfg_sql)

    report = Report(
        incident=Incident(title="Race test", service="api"),
        root_cause=RootCause(summary="race"),
    )
    replica_a.save(report)

    copy_a = replica_a.get(report.id)
    copy_b = replica_b.get(report.id)
    assert copy_a is not None and copy_b is not None
    assert copy_a.version == 1

    copy_a.approved = True
    replica_a.save(copy_a, expected_version=1)
    assert copy_a.version == 2

    copy_b.incident_summary = "stale write"
    try:
        replica_b.save(copy_b, expected_version=1)
        raise AssertionError("Expected ReportConcurrencyError on stale version")
    except ReportConcurrencyError:
        pass

    # Multi-replica shared Redis cache never returns stale local _mem when redis_url is set.
    shared_redis = _FakeDistributedRedis()
    redis_cfg = Settings(mock_mode=True, llm_provider="mock", redis_url="redis://shared:6379/0")
    api_1 = ReportStore(redis_cfg)
    api_2 = ReportStore(redis_cfg)
    api_1._redis = shared_redis
    api_2._redis = shared_redis

    shared_report = Report(incident=Incident(title="Redis shared report"), root_cause=RootCause(summary="s"))
    api_1.save(shared_report)
    assert api_2.get(shared_report.id).approved is False

    shared_report.approved = True
    api_1.save(shared_report)
    # Even if api_2 had read before, api_2 reads updated state from shared Redis rather than stale _mem.
    assert api_2.get(shared_report.id).approved is True


def test_shared_demo_target_across_replicas():
    shared_redis = _FakeDistributedRedis()
    target_1 = IsolatedDemoTarget(redis_client=shared_redis)
    target_2 = IsolatedDemoTarget(redis_client=shared_redis)

    target_1.apply_allowlisted_action("adjust_demo_db_pool", "payments", {"SQLALCHEMY_POOL_SIZE": 30})
    state_from_2 = target_2.get_service_state("payments")
    assert state_from_2["SQLALCHEMY_POOL_SIZE"] == 30
    assert state_from_2["healthy"] is True


def test_async_job_queue_worker_restart_dedup_and_failure_isolation(tmp_path, monkeypatch):
    cfg, store, jstore, client = _wire_isolated_api(monkeypatch, tmp_path)
    shared_redis = _FakeDistributedRedis()
    store._redis = shared_redis
    jstore._redis = shared_redis

    # 1. Queue async investigation rapidly + verify duplicate key deduplicates.
    resp1 = client.post(
        "/investigate/async",
        headers={"Idempotency-Key": "async-job-001"},
        json={"title": "Payment gateway timeout", "service": "payments", "severity": "critical"},
    )
    assert resp1.status_code == 202
    job_data = resp1.json()
    assert job_data["status"] == "queued"
    assert job_data["deduplicated"] is False

    resp2 = client.post(
        "/investigate/async",
        headers={"Idempotency-Key": "async-job-001"},
        json={"title": "Payment gateway timeout", "service": "payments", "severity": "critical"},
    )
    assert resp2.status_code == 202
    assert resp2.json()["job_id"] == job_data["job_id"]
    assert resp2.json()["deduplicated"] is True
    assert resp2.headers.get("X-Idempotency-Replay") == "true"

    # 2. Simulate API restart with fresh stores/client pointing at same SQLite + Redis.
    reset_store()
    reset_job_store()
    restarted_store = ReportStore(cfg)
    restarted_store._redis = shared_redis
    restarted_jstore = JobStore(cfg)
    restarted_jstore._redis = shared_redis
    monkeypatch.setattr("incident_agent.store._store", restarted_store)
    monkeypatch.setattr("incident_agent.jobs._job_store", restarted_jstore)
    restarted_client = TestClient(create_app())

    status_before = restarted_client.get(f"/jobs/{job_data['job_id']}")
    assert status_before.status_code == 200
    assert status_before.json()["status"] == "queued"

    # 3. Worker processes the queued job & duplicate worker invocation skips completed job.
    finished = run_worker_once(
        worker_id="worker-alpha",
        settings=cfg,
        report_store=restarted_store,
        job_store=restarted_jstore,
    )
    assert finished is not None
    assert finished.status == JobStatus.COMPLETED
    assert finished.worker_id == "worker-alpha"
    assert finished.attempt == 1
    assert finished.report_id is not None

    reprocessed = process_job(
        finished.job_id,
        worker_id="worker-beta",
        settings=cfg,
        report_store=restarted_store,
        job_store=restarted_jstore,
    )
    assert reprocessed.attempt == 1
    assert reprocessed.worker_id == "worker-alpha"

    report_resp = restarted_client.get(f"/reports/{finished.report_id}")
    assert report_resp.status_code == 200
    assert report_resp.json()["id"] == finished.report_id

    # 4. Lock contention prevents two active workers executing the same job simultaneously.
    assert restarted_jstore.acquire_execution_lock("manual-lock-job", "w-1") is True
    assert restarted_jstore.acquire_execution_lock("manual-lock-job", "w-2") is False
    restarted_jstore.release_execution_lock("manual-lock-job", "w-1")

    # 5. Enqueue async validation & verify worker validates the persisted report.
    val_async = restarted_client.post(
        f"/reports/{finished.report_id}/validate/async",
        json={"max_tests": 2, "include_playwright": False},
    )
    assert val_async.status_code == 202
    val_job = run_worker_once(
        worker_id="worker-alpha",
        settings=cfg,
        report_store=restarted_store,
        job_store=restarted_jstore,
    )
    assert val_job is not None and val_job.status == JobStatus.COMPLETED
    assert get_store().get(finished.report_id).validation_report is not None

    # 6. Failure isolation: a failing job transitions to FAILED and next job still runs!
    fail_job = restarted_client.post(
        "/investigate/async",
        json={"title": "boom", "service": "api"},
    ).json()
    ok_job = restarted_client.post(
        "/investigate/async",
        json={"title": "healthy followup", "service": "api"},
    ).json()

    real_run = run_investigation

    def _flaky_run(incident, settings=None):
        if incident.title == "boom":
            raise RuntimeError("simulated worker crash")
        return real_run(incident, settings=settings)

    monkeypatch.setattr("incident_agent.worker.run_investigation", _flaky_run)
    processed_count = run_worker_loop(worker_id="worker-resilient", settings=cfg, max_jobs=2)
    assert processed_count == 2

    failed_state = restarted_client.get(f"/jobs/{fail_job['job_id']}").json()
    ok_state = restarted_client.get(f"/jobs/{ok_job['job_id']}").json()
    assert failed_state["status"] == "failed"
    assert "simulated worker crash" in failed_state["error"]
    assert ok_state["status"] == "completed"


def test_parallel_collectors_and_isolated_k8s_client(monkeypatch):
    class _SlowCollector:
        def __init__(self, idx: int) -> None:
            self.name = f"col_{idx}"

        def available(self) -> bool:
            return True

        def collect_with_status(self, incident, lookback_minutes=15):
            del lookback_minutes
            time.sleep(0.12)

            return (
                [
                    Evidence(
                        incident_id=incident.id,
                        source=self.name,
                        kind=EvidenceKind.METRIC,
                        summary=f"finding from {self.name}",
                    )
                ],
                CollectorOutcome(source=self.name, status=CollectorStatus.LIVE, findings_count=1),
            )

    monkeypatch.setattr(
        "incident_agent.agent.graph.build_collectors",
        lambda _settings: [_SlowCollector(i) for i in range(6)],
    )
    cfg = Settings(mock_mode=False, llm_provider="mock", enable_parallel_collectors=True, collector_max_workers=6)
    t0 = time.perf_counter()
    report = run_investigation(Incident(title="Parallel collector latency test", service="api"), settings=cfg)
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.55  # 6 x 0.12s sequentially would exceed 0.72s
    assert [ev.source for ev in report.evidence[:6]] == [f"col_{i}" for i in range(6)]

    # Verify per-call K8s Configuration isolation when ApiClient accepts Configuration.
    configs_created = []

    class _Cfg:
        pass

    class _ApiClient:
        def __init__(self, configuration=None):
            self.configuration = configuration

    class _CoreV1:
        def __init__(self, api_client=None):
            configs_created.append(api_client.configuration if api_client else None)

        def list_namespaced_pod(self, namespace, **kwargs):
            return SimpleNamespace(items=[])

        def list_namespaced_service(self, namespace, **kwargs):
            return SimpleNamespace(items=[])

        def list_namespaced_event(self, namespace, **kwargs):
            return SimpleNamespace(items=[])

    class _AppsV1:
        def __init__(self, api_client=None):
            del api_client

        def list_namespaced_deployment(self, namespace, **kwargs):
            return SimpleNamespace(items=[])

        def list_namespaced_replica_set(self, namespace, **kwargs):
            return SimpleNamespace(items=[])

    import kubernetes as k8s_sdk

    monkeypatch.setattr(k8s_sdk.client, "Configuration", _Cfg)
    monkeypatch.setattr(k8s_sdk.client, "ApiClient", _ApiClient)
    monkeypatch.setattr(k8s_sdk.client, "CoreV1Api", _CoreV1)
    monkeypatch.setattr(k8s_sdk.client, "AppsV1Api", _AppsV1)
    monkeypatch.setattr(k8s_sdk.config, "load_kube_config", lambda **kw: None)

    live_cfg = Settings(mock_mode=False, kubeconfig="/tmp/fake")
    col = kubernetes.KubernetesCollector(live_cfg)
    col.collect_with_status(Incident(title="k8s test", service="api"))
    col.collect_with_status(Incident(title="k8s test 2", service="api"))
    assert len(configs_created) == 2
    assert configs_created[0] is not None and configs_created[1] is not None
    assert configs_created[0] is not configs_created[1]
