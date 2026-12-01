"""Tests for the report store (in-memory + optional Redis backfill)."""

from __future__ import annotations

from incident_agent.models import Incident, RootCause
from incident_agent.store import ReportStore


def _make_report():
    from incident_agent.models import Report

    return Report(
        incident=Incident(title="latency spike"),
        root_cause=RootCause(summary="test"),
    )


def test_save_and_get_roundtrip(settings):
    store = ReportStore(settings)
    report = _make_report()
    store.save(report)
    fetched = store.get(report.id)
    assert fetched is not None
    assert fetched.id == report.id


def test_get_missing_returns_none(settings):
    store = ReportStore(settings)
    assert store.get("does-not-exist") is None


def test_list_ids_reflects_saved_reports(settings):
    store = ReportStore(settings)
    report = _make_report()
    store.save(report)
    assert report.id in store.list_ids()


class _FakeRedis:
    """Minimal in-memory stand-in for the redis client used by ReportStore."""

    def __init__(self):
        self._data: dict[str, str] = {}

    def ping(self):
        return True

    def set(self, key: str, value: str):
        self._data[key] = value

    def get(self, key: str):
        return self._data.get(key)


def test_get_backfills_memory_cache_after_redis_hit(settings):
    # Regression: a Redis hit should populate the in-memory cache so
    # subsequent lookups don't need to round-trip to Redis again.
    store = ReportStore(settings)
    fake_redis = _FakeRedis()
    store._redis = fake_redis

    report = _make_report()
    store.save(report)
    assert store._key(report.id) in fake_redis._data

    # Simulate a fresh process: clear the in-memory cache but keep "Redis".
    store._mem.clear()
    assert report.id not in store._mem

    fetched = store.get(report.id)
    assert fetched is not None
    assert fetched.id == report.id
    # Now backfilled into memory.
    assert report.id in store._mem


def test_sql_database_persistence_across_store_restarts(tmp_path):
    from incident_agent.config import Settings

    db_url = f"sqlite:///{tmp_path / 'incidents.db'}"
    cfg = Settings(mock_mode=True, llm_provider="mock", database_url=db_url)

    store1 = ReportStore(cfg)
    assert store1.backend_name() == "sql"
    r1 = _make_report()
    r2 = _make_report()
    store1.save(r1)
    store1.save(r2)

    # Update approval on r1
    r1.approved = True
    store1.save(r1)

    # Simulate fresh process with a new ReportStore pointing to the same DB
    store2 = ReportStore(cfg)
    assert store2._mem == {}
    fetched = store2.get(r1.id)
    assert fetched is not None
    assert fetched.approved is True

    items, total = store2.list_reports(limit=10, offset=0)
    assert total == 2
    assert {item.id for item in items} == {r1.id, r2.id}
    assert set(store2.list_ids()) == {r1.id, r2.id}


class _IndexedFakeRedis(_FakeRedis):
    def __init__(self):
        super().__init__()
        self._zset: dict[str, float] = {}

    def zadd(self, key: str, mapping: dict[str, float]):
        self._zset.update(mapping)

    def zcard(self, key: str) -> int:
        return len(self._zset)

    def zrevrange(self, key: str, start: int, end: int) -> list[str]:
        ordered = sorted(self._zset.items(), key=lambda kv: kv[1], reverse=True)
        stop = None if end < 0 else end + 1
        return [k for k, _ in ordered[start:stop]]


def test_redis_list_reports_survives_memory_clear(settings):
    store = ReportStore(settings)
    store._redis = _IndexedFakeRedis()

    r1 = _make_report()
    r2 = _make_report()
    store.save(r1)
    store.save(r2)
    store._mem.clear()

    items, total = store.list_reports(limit=10, offset=0)
    assert total == 2
    assert {item.id for item in items} == {r1.id, r2.id}
