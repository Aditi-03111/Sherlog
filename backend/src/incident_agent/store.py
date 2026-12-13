"""Report store with in-memory, Redis, and SQLAlchemy persistence.

Defaults to an in-memory dict so the app runs with zero infrastructure.
When ``DATABASE_URL`` (SQLite/PostgreSQL) or ``REDIS_URL`` is configured,
reports, idempotency keys, summaries, and pagination listings persist across
process restarts and multiple horizontal API/worker replicas.
"""

from __future__ import annotations

import hashlib
import random
import time
from contextlib import contextmanager
from datetime import datetime
from threading import Lock
from typing import Any, Optional
from uuid import uuid4

from .config import Settings, get_settings
from .models import RemediationType, Report, ReportSummary, Severity

_RELEASE_LOCK_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
end
return 0
"""


class ReportStoreUnavailable(RuntimeError):
    """The configured authoritative report store could not serve the request."""


class ReportConcurrencyError(RuntimeError):
    """Raised on optimistic version conflicts or duplicate idempotency races."""


class ReportStore:
    _REDIS_INDEX_KEY = "incident_reports:index"
    _REDIS_IDEMPOTENCY_PREFIX = "aegis:idem:report:"
    _REDIS_LOCK_PREFIX = "aegis:lock:"

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self._mem: dict[str, Report] = {}
        self._idempotency_mem: dict[str, str] = {}
        self._lock = Lock()
        self._sqlite_write_lock = Lock()
        self._stripe_locks = tuple(Lock() for _ in range(64))
        self._redis = None
        self._redis_error = OSError
        self._engine = None
        self._table = None
        self.storage_error: Optional[str] = None
        self._database_error = False

        if self.settings.database_url:
            try:
                self._initialize_database()
            except ReportStoreUnavailable:
                pass

        if self.settings.redis_url:
            try:
                import redis  # lazy

                self._redis_error = redis.exceptions.RedisError
                self._redis = redis.Redis.from_url(
                    self.settings.redis_url,
                    decode_responses=True,
                    socket_connect_timeout=2,
                    socket_timeout=2,
                    health_check_interval=30,
                )
                self._redis.ping()
            except Exception:  # noqa: BLE001 - fall back to memory/db
                if self.storage_error is None:
                    self.storage_error = "Redis initialization failed."
                self._redis = None

    def _initialize_database(self) -> None:
        with self._lock:
            if self._engine is not None:
                return
            engine = None
            try:
                from sqlalchemy import (
                    Boolean,
                    Column,
                    Float,
                    Index,
                    Integer,
                    MetaData,
                    String,
                    Table,
                    Text,
                    create_engine,
                    event,
                    inspect,
                    text,
                )
                from sqlalchemy.engine import make_url

                url = make_url(self.settings.database_url)
                backend = url.get_backend_name()
                engine_kwargs: dict[str, Any] = {"pool_pre_ping": True}
                if backend == "postgresql":
                    engine_kwargs.update(
                        {
                            "connect_args": {"connect_timeout": 3},
                            "pool_size": max(1, int(self.settings.db_pool_size)),
                            "max_overflow": max(0, int(self.settings.db_max_overflow)),
                            "pool_timeout": max(1.0, float(self.settings.db_pool_timeout_seconds)),
                            "pool_recycle": max(30, int(self.settings.db_pool_recycle_seconds)),
                        }
                    )
                elif backend == "sqlite":
                    engine_kwargs["connect_args"] = {
                        "check_same_thread": False,
                        "timeout": 15.0,
                    }

                engine = create_engine(url, **engine_kwargs)
                if backend == "sqlite" and url.database and url.database != ":memory:":
                    @event.listens_for(engine, "connect")
                    def _configure_sqlite(dbapi_conn, _connection_record):
                        cursor = dbapi_conn.cursor()
                        cursor.execute("PRAGMA journal_mode=WAL")
                        cursor.execute("PRAGMA synchronous=NORMAL")
                        cursor.close()

                metadata = MetaData()
                table = Table(
                    "incident_reports",
                    metadata,
                    Column("id", String(64), primary_key=True),
                    Column("generated_at", String(64), nullable=False, index=True),
                    Column("service", String(253), nullable=True, index=True),
                    Column("severity", String(32), nullable=True, index=True),
                    Column("incident_title", String(256), nullable=True),
                    Column("confidence", Float, nullable=True),
                    Column("recommended_action", String(64), nullable=True),
                    Column("root_cause_summary", String(512), nullable=True),
                    Column(
                        "approved",
                        Boolean,
                        nullable=False,
                        default=False,
                        server_default=text("false" if backend == "postgresql" else "0"),
                    ),
                    Column("idempotency_key", String(128), nullable=True),
                    Column(
                        "version",
                        Integer,
                        nullable=False,
                        default=1,
                        server_default=text("1"),
                    ),
                    Column("payload", Text, nullable=False),
                    Index("ix_incident_reports_service_generated_at", "service", "generated_at"),
                    Index("ix_incident_reports_severity_generated_at", "severity", "generated_at"),
                    Index("ix_incident_reports_approved_generated_at", "approved", "generated_at"),
                    Index("ix_incident_reports_idempotency_key", "idempotency_key", unique=True),
                )
                with engine.begin() as ddl_conn:
                    if backend == "postgresql":
                        ddl_conn.execute(text("SELECT pg_advisory_xact_lock(94827101)"))
                    metadata.create_all(ddl_conn)

                    existing_cols = {
                        col["name"] for col in inspect(ddl_conn).get_columns("incident_reports")
                    }
                    missing_alters: list[str] = []
                    bool_default = "FALSE" if backend == "postgresql" else "0"
                    col_defs = {
                        "service": "VARCHAR(253)",
                        "severity": "VARCHAR(32)",
                        "incident_title": "VARCHAR(256)",
                        "confidence": "FLOAT",
                        "recommended_action": "VARCHAR(64)",
                        "root_cause_summary": "VARCHAR(512)",
                        "approved": f"BOOLEAN NOT NULL DEFAULT {bool_default}",
                        "idempotency_key": "VARCHAR(128)",
                        "version": "INTEGER NOT NULL DEFAULT 1",
                    }
                    for cname, ctype in col_defs.items():
                        if cname not in existing_cols:
                            missing_alters.append(
                                f"ALTER TABLE incident_reports ADD COLUMN {cname} {ctype}"
                            )
                    if missing_alters:
                        for ddl in missing_alters:
                            ddl_conn.execute(text(ddl))
                        ddl_conn.execute(
                            text(
                                "CREATE INDEX IF NOT EXISTS ix_incident_reports_service "
                                "ON incident_reports (service)"
                            )
                        )
                        ddl_conn.execute(
                            text(
                                "CREATE INDEX IF NOT EXISTS ix_incident_reports_severity "
                                "ON incident_reports (severity)"
                            )
                        )
                        ddl_conn.execute(
                            text(
                                "CREATE INDEX IF NOT EXISTS ix_incident_reports_service_generated_at "
                                "ON incident_reports (service, generated_at)"
                            )
                        )
                        ddl_conn.execute(
                            text(
                                "CREATE UNIQUE INDEX IF NOT EXISTS ix_incident_reports_idempotency_key "
                                "ON incident_reports (idempotency_key)"
                            )
                        )
                        # Backfill indexed metadata columns for legacy rows migrated from old schema.
                        legacy_rows = ddl_conn.execute(
                            text(
                                "SELECT id, payload FROM incident_reports WHERE incident_title IS NULL"
                            )
                        ).all()
                        for rid, raw_payload in legacy_rows:
                            try:
                                parsed = Report.model_validate_json(raw_payload)
                            except Exception:  # noqa: BLE001
                                continue
                            ddl_conn.execute(
                                table.update()
                                .where(table.c.id == rid)
                                .values(
                                    service=parsed.incident.service,
                                    severity=parsed.incident.severity.value,
                                    incident_title=(parsed.incident.title or "")[:256],
                                    confidence=float(parsed.root_cause.confidence),
                                    recommended_action=parsed.root_cause.recommended_action.value,
                                    root_cause_summary=(parsed.root_cause.summary or "")[:512],
                                    approved=bool(parsed.approved),
                                    idempotency_key=parsed.idempotency_key,
                                    version=max(1, int(getattr(parsed, "version", 1) or 1)),
                                )
                            )
            except Exception as exc:  # startup errors include missing optional drivers
                if engine is not None:
                    engine.dispose()
                self._database_error = True
                raise ReportStoreUnavailable("Report database unavailable.") from exc
            self._engine = engine
            self._table = table
            self._database_error = False

    @contextmanager
    def _database(self, *, write: bool = False):
        self._initialize_database()
        from sqlalchemy.exc import SQLAlchemyError

        use_sqlite_lock = (
            write
            and self._engine is not None
            and self._engine.dialect.name == "sqlite"
        )
        try:
            if use_sqlite_lock:
                with self._sqlite_write_lock:
                    with self._engine.begin() as connection:
                        yield connection
            else:
                with (self._engine.begin() if write else self._engine.connect()) as connection:
                    yield connection
        except SQLAlchemyError as exc:
            self._database_error = True
            raise ReportStoreUnavailable("Report database unavailable.") from exc
        self._database_error = False

    def check_database(self) -> None:
        if self.settings.database_url:
            with self._database() as connection:
                connection.execute(self._table.select().limit(1)).first()

    def pool_metrics(self) -> dict[str, Any]:
        """Return SQLAlchemy connection pool diagnostics when backed by SQL."""
        if self._engine is None:
            return {"enabled": False}
        pool = self._engine.pool
        data: dict[str, Any] = {
            "enabled": True,
            "dialect": self._engine.dialect.name,
            "pool_class": type(pool).__name__,
        }
        for attr, key in (
            ("size", "pool_size"),
            ("checkedin", "checked_in"),
            ("checkedout", "checked_out"),
            ("overflow", "overflow"),
        ):
            fn = getattr(pool, attr, None)
            if callable(fn):
                try:
                    data[key] = fn()
                except Exception:  # noqa: BLE001
                    pass
        return data

    def health_error(self) -> str | None:
        return "Report database unavailable." if self._database_error else self.storage_error

    def backend_name(self) -> str:
        if self.settings.database_url:
            return "sql"
        if self._redis is not None:
            return "redis"
        return "memory"

    def _key(self, report_id: str) -> str:
        return f"incident_report:{report_id}"

    @classmethod
    def _idempotency_redis_key(cls, idempotency_key: str) -> str:
        digest = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:32]
        return f"{cls._REDIS_IDEMPOTENCY_PREFIX}{digest}"

    @contextmanager
    def acquire_lock(
        self,
        name: str,
        *,
        ttl_seconds: float | None = None,
        wait_timeout_seconds: float = 15.0,
    ):
        """Acquire an in-process stripe lock + optional Redis distributed lock."""
        proc_lock = self._stripe_locks[hash(name) % len(self._stripe_locks)]
        deadline = time.monotonic() + max(0.1, float(wait_timeout_seconds))
        acquired_proc = proc_lock.acquire(timeout=max(0.1, float(wait_timeout_seconds)))
        if not acquired_proc:
            raise ReportConcurrencyError(f"Timed out waiting for local lock '{name}'.")

        redis_lock_key = None
        redis_token = uuid4().hex
        try:
            ttl = max(1, int(round(ttl_seconds or self.settings.report_lock_ttl_seconds)))
            if self._redis is not None and callable(getattr(self._redis, "eval", None)):
                digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:24]
                redis_lock_key = f"{self._REDIS_LOCK_PREFIX}{digest}"
                acquired_redis = False
                delay = 0.015
                while True:
                    try:
                        if self._redis.set(redis_lock_key, redis_token, nx=True, ex=ttl):
                            acquired_redis = True
                            break
                    except self._redis_error:
                        # Degrade to local lock only if SQL fallback handles optimistic concurrency.
                        redis_lock_key = None
                        break
                    if time.monotonic() >= deadline:
                        raise ReportConcurrencyError(
                            f"Timed out waiting for distributed lock '{name}'."
                        )
                    time.sleep(delay + random.uniform(0.0, 0.01))
                    delay = min(0.12, delay * 1.5)
                if not acquired_redis and redis_lock_key is not None:
                    raise ReportConcurrencyError(
                        f"Failed to acquire distributed lock '{name}'."
                    )
            yield
        finally:
            if redis_lock_key is not None and self._redis is not None:
                try:
                    self._redis.eval(_RELEASE_LOCK_LUA, 1, redis_lock_key, redis_token)
                except self._redis_error:
                    pass
            proc_lock.release()

    def save(self, report: Report, *, expected_version: int | None = None) -> None:
        prev_version = report.version
        summary_text = (report.root_cause.summary or "")[:512]
        title_text = (report.incident.title or "")[:256]

        if self.settings.database_url:
            from sqlalchemy import select
            from sqlalchemy.exc import IntegrityError

            try:
                with self._database(write=True) as conn:
                    existing = conn.execute(
                        select(self._table.c.id, self._table.c.version).where(
                            self._table.c.id == report.id
                        )
                    ).first()
                    if existing is not None:
                        current_version = int(existing[1] or 1)
                        if expected_version is not None and current_version != expected_version:
                            raise ReportConcurrencyError(
                                f"Report '{report.id}' version conflict: "
                                f"expected v{expected_version}, found v{current_version}."
                            )
                        report.version = current_version + 1
                        payload = report.model_dump_json()
                        result = conn.execute(
                            self._table.update()
                            .where(
                                self._table.c.id == report.id,
                                self._table.c.version == current_version,
                            )
                            .values(
                                generated_at=report.generated_at.isoformat(),
                                service=report.incident.service,
                                severity=report.incident.severity.value,
                                incident_title=title_text,
                                confidence=float(report.root_cause.confidence),
                                recommended_action=report.root_cause.recommended_action.value,
                                root_cause_summary=summary_text,
                                approved=bool(report.approved),
                                idempotency_key=report.idempotency_key,
                                version=report.version,
                                payload=payload,
                            )
                        )
                        if result.rowcount == 0:
                            raise ReportConcurrencyError(
                                f"Concurrent update modified report '{report.id}'."
                            )
                    else:
                        report.version = max(1, int(report.version or 1))
                        payload = report.model_dump_json()
                        conn.execute(
                            self._table.insert().values(
                                id=report.id,
                                generated_at=report.generated_at.isoformat(),
                                service=report.incident.service,
                                severity=report.incident.severity.value,
                                incident_title=title_text,
                                confidence=float(report.root_cause.confidence),
                                recommended_action=report.root_cause.recommended_action.value,
                                root_cause_summary=summary_text,
                                approved=bool(report.approved),
                                idempotency_key=report.idempotency_key,
                                version=report.version,
                                payload=payload,
                            )
                        )
            except ReportConcurrencyError:
                report.version = prev_version
                raise
            except ReportStoreUnavailable as exc:
                cause = getattr(exc, "__cause__", None)
                report.version = prev_version
                if isinstance(cause, IntegrityError):
                    raise ReportConcurrencyError(
                        f"Duplicate report or idempotency key for '{report.id}'."
                    ) from exc
                raise
        else:
            if not self.settings.redis_url and report.version >= 1:
                report.version = max(1, int(report.version))
            payload = report.model_dump_json()

        if self._redis is not None:
            try:
                if self.settings.database_url:
                    with self._redis.pipeline() as pipeline:
                        pipeline.set(self._key(report.id), payload)
                        pipeline.zadd(
                            self._REDIS_INDEX_KEY,
                            {report.id: report.generated_at.timestamp()},
                        )
                        if report.idempotency_key:
                            pipeline.set(
                                self._idempotency_redis_key(report.idempotency_key),
                                report.id,
                            )
                        pipeline.execute()
                    self.storage_error = None
                else:
                    self._redis.set(self._key(report.id), payload)
                    if hasattr(self._redis, "zadd"):
                        self._redis.zadd(
                            self._REDIS_INDEX_KEY,
                            {report.id: report.generated_at.timestamp()},
                        )
                    if report.idempotency_key:
                        self._redis.set(
                            self._idempotency_redis_key(report.idempotency_key),
                            report.id,
                        )
            except self._redis_error as exc:
                if not self.settings.database_url:
                    raise ReportStoreUnavailable("Report cache unavailable.") from exc
                self.storage_error = "Redis report mirror unavailable."

        if not self.settings.database_url:
            with self._lock:
                self._mem[report.id] = report
                if report.idempotency_key:
                    self._idempotency_mem[report.idempotency_key] = report.id

    def get(self, report_id: str) -> Optional[Report]:
        if self.settings.database_url:
            from sqlalchemy import select

            with self._database() as conn:
                row = conn.execute(
                    select(self._table.c.payload).where(self._table.c.id == report_id)
                ).first()
            return Report.model_validate_json(row[0]) if row is not None else None

        # When shared REDIS_URL is active, always read Redis rather than stale local _mem
        # so multiple API replicas remain consistent. Keep _mem backfill when _redis is
        # only an injected unit-test stub (redis_url unset).
        if not self.settings.redis_url:
            with self._lock:
                if report_id in self._mem:
                    return self._mem[report_id]

        if self._redis is not None:
            try:
                data = self._redis.get(self._key(report_id))
            except self._redis_error as exc:
                raise ReportStoreUnavailable("Report cache unavailable.") from exc
            if data:
                report = Report.model_validate_json(data)
                if not self.settings.redis_url:
                    with self._lock:
                        self._mem[report_id] = report
                return report
        return None

    def get_by_idempotency_key(self, idempotency_key: str) -> Optional[Report]:
        """Look up an existing report created for ``idempotency_key``."""
        key = idempotency_key.strip()
        if not key:
            return None

        if self.settings.database_url:
            from sqlalchemy import select

            with self._database() as conn:
                row = conn.execute(
                    select(self._table.c.payload).where(
                        self._table.c.idempotency_key == key
                    )
                ).first()
            return Report.model_validate_json(row[0]) if row is not None else None

        if not self.settings.redis_url:
            with self._lock:
                rid = self._idempotency_mem.get(key)
                if rid and rid in self._mem:
                    return self._mem[rid]

        if self._redis is not None:
            try:
                rid = self._redis.get(self._idempotency_redis_key(key))
            except self._redis_error as exc:
                raise ReportStoreUnavailable("Report cache unavailable.") from exc
            if rid:
                return self.get(rid)
        return None

    def list_ids(self) -> list[str]:
        if self.settings.database_url:
            from sqlalchemy import select

            with self._database() as conn:
                rows = conn.execute(
                    select(self._table.c.id).order_by(self._table.c.generated_at.desc())
                ).all()
            return [row[0] for row in rows]

        if self._redis is not None and hasattr(self._redis, "zrevrange"):
            try:
                ids = list(self._redis.zrevrange(self._REDIS_INDEX_KEY, 0, -1))
            except self._redis_error as exc:
                raise ReportStoreUnavailable("Report cache unavailable.") from exc
            if ids:
                return ids

        with self._lock:
            return [
                r.id
                for r in sorted(
                    self._mem.values(),
                    key=lambda r: r.generated_at,
                    reverse=True,
                )
            ]

    def list_reports(
        self,
        limit: int = 20,
        offset: int = 0,
        *,
        service: Optional[str] = None,
        severity: Optional[str] = None,
        approved: Optional[bool] = None,
    ) -> tuple[list[Report], int]:
        """Return ``(page, total_count)`` sorted newest-first."""
        if self.settings.database_url:
            from sqlalchemy import func, select

            filters = []
            if service:
                filters.append(self._table.c.service == service)
            if severity:
                filters.append(self._table.c.severity == severity)
            if approved is not None:
                filters.append(self._table.c.approved == approved)

            with self._database() as conn:
                count_stmt = select(func.count()).select_from(self._table)
                data_stmt = select(self._table.c.payload)
                if filters:
                    count_stmt = count_stmt.where(*filters)
                    data_stmt = data_stmt.where(*filters)
                total = conn.execute(count_stmt).scalar_one()
                rows = conn.execute(
                    data_stmt.order_by(self._table.c.generated_at.desc())
                    .offset(offset)
                    .limit(limit)
                ).all()
            return [Report.model_validate_json(row[0]) for row in rows], int(total)

        if self._redis is not None and hasattr(self._redis, "zrevrange"):
            try:
                all_ids = list(self._redis.zrevrange(self._REDIS_INDEX_KEY, 0, -1))
            except self._redis_error as exc:
                raise ReportStoreUnavailable("Report cache unavailable.") from exc
            if all_ids and (service or severity or approved is not None):
                filtered: list[Report] = []
                for rid in all_ids:
                    r = self.get(rid)
                    if r is None:
                        continue
                    if service and r.incident.service != service:
                        continue
                    if severity and r.incident.severity.value != severity:
                        continue
                    if approved is not None and r.approved != approved:
                        continue
                    filtered.append(r)
                return filtered[offset : offset + limit], len(filtered)
            if all_ids:
                total = (
                    int(self._redis.zcard(self._REDIS_INDEX_KEY))
                    if hasattr(self._redis, "zcard")
                    else len(all_ids)
                )
                stop = offset + limit - 1
                page_ids = list(self._redis.zrevrange(self._REDIS_INDEX_KEY, offset, stop))
                reports = [r for rid in page_ids if (r := self.get(rid)) is not None]
                return reports, total

        with self._lock:
            ordered = sorted(
                self._mem.values(),
                key=lambda r: r.generated_at,
                reverse=True,
            )
            if service:
                ordered = [r for r in ordered if r.incident.service == service]
            if severity:
                ordered = [r for r in ordered if r.incident.severity.value == severity]
            if approved is not None:
                ordered = [r for r in ordered if r.approved == approved]
            return ordered[offset : offset + limit], len(ordered)

    def list_report_summaries(
        self,
        limit: int = 20,
        offset: int = 0,
        *,
        service: Optional[str] = None,
        severity: Optional[str] = None,
        approved: Optional[bool] = None,
    ) -> tuple[list[ReportSummary], int]:
        """Return lightweight ``ReportSummary`` rows without parsing full payloads in SQL."""
        if self.settings.database_url:
            from sqlalchemy import func, select

            filters = []
            if service:
                filters.append(self._table.c.service == service)
            if severity:
                filters.append(self._table.c.severity == severity)
            if approved is not None:
                filters.append(self._table.c.approved == approved)

            cols = (
                self._table.c.id,
                self._table.c.incident_title,
                self._table.c.service,
                self._table.c.severity,
                self._table.c.generated_at,
                self._table.c.confidence,
                self._table.c.recommended_action,
                self._table.c.approved,
            )
            with self._database() as conn:
                count_stmt = select(func.count()).select_from(self._table)
                data_stmt = select(*cols)
                if filters:
                    count_stmt = count_stmt.where(*filters)
                    data_stmt = data_stmt.where(*filters)
                total = conn.execute(count_stmt).scalar_one()
                rows = conn.execute(
                    data_stmt.order_by(self._table.c.generated_at.desc())
                    .offset(offset)
                    .limit(limit)
                ).all()

            summaries: list[ReportSummary] = []
            for row in rows:
                if row.incident_title is None:
                    full = self.get(row.id)
                    if full is not None:
                        summaries.append(ReportSummary.from_report(full))
                    continue
                summaries.append(
                    ReportSummary(
                        id=row.id,
                        incident_title=row.incident_title,
                        service=row.service,
                        severity=Severity(row.severity or "high"),
                        generated_at=datetime.fromisoformat(row.generated_at),
                        confidence=float(row.confidence or 0.0),
                        recommended_action=RemediationType(row.recommended_action or "investigate"),
                        approved=bool(row.approved),
                    )
                )
            return summaries, int(total)

        reports, total = self.list_reports(
            limit=limit,
            offset=offset,
            service=service,
            severity=severity,
            approved=approved,
        )
        return [ReportSummary.from_report(r) for r in reports], total

    def find_memory_candidates(
        self,
        *,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Fetch lightweight columns needed for past-incident similarity matching."""
        if self.settings.database_url:
            from sqlalchemy import select

            cols = (
                self._table.c.id,
                self._table.c.incident_title,
                self._table.c.service,
                self._table.c.severity,
                self._table.c.generated_at,
                self._table.c.recommended_action,
                self._table.c.root_cause_summary,
            )
            with self._database() as conn:
                rows = conn.execute(
                    select(*cols).order_by(self._table.c.generated_at.desc()).limit(limit)
                ).all()

            candidates: list[dict[str, Any]] = []
            for row in rows:
                if row.incident_title is None:
                    full = self.get(row.id)
                    if full is not None:
                        candidates.append(
                            {
                                "id": full.id,
                                "incident_title": full.incident.title,
                                "service": full.incident.service,
                                "severity": full.incident.severity,
                                "generated_at": full.generated_at,
                                "recommended_action": full.root_cause.recommended_action,
                                "root_cause_summary": full.root_cause.summary,
                            }
                        )
                    continue
                candidates.append(
                    {
                        "id": row.id,
                        "incident_title": row.incident_title,
                        "service": row.service,
                        "severity": Severity(row.severity or "high"),
                        "generated_at": datetime.fromisoformat(row.generated_at),
                        "recommended_action": RemediationType(row.recommended_action or "investigate"),
                        "root_cause_summary": row.root_cause_summary or "",
                    }
                )
            return candidates

        reports, _ = self.list_reports(limit=limit, offset=0)
        return [
            {
                "id": r.id,
                "incident_title": r.incident.title,
                "service": r.incident.service,
                "severity": r.incident.severity,
                "generated_at": r.generated_at,
                "recommended_action": r.root_cause.recommended_action,
                "root_cause_summary": r.root_cause.summary,
            }
            for r in reports
        ]


_store: Optional[ReportStore] = None
_store_lock = Lock()


def get_store() -> ReportStore:
    global _store
    if _store is None:
        with _store_lock:
            if _store is None:
                _store = ReportStore()
    return _store


def reset_store() -> None:
    """Reset the cached store singleton (used in isolated tests)."""
    global _store
    with _store_lock:
        _store = None
