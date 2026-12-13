"""Report store with in-memory, Redis, and SQLAlchemy persistence.

Defaults to an in-memory dict so the app runs with zero infrastructure.
When ``DATABASE_URL`` (SQLite/PostgreSQL) or ``REDIS_URL`` is configured,
reports and pagination listings persist across process restarts.
"""

from __future__ import annotations

from contextlib import contextmanager
from threading import Lock
from typing import Optional

from .config import Settings, get_settings
from .models import Report


class ReportStoreUnavailable(RuntimeError):
    """The configured authoritative report store could not serve the request."""


class ReportStore:
    _REDIS_INDEX_KEY = "incident_reports:index"

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self._mem: dict[str, Report] = {}
        self._lock = Lock()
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
                    self.settings.redis_url, decode_responses=True,
                    socket_connect_timeout=2, socket_timeout=2,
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
                from sqlalchemy import Column, MetaData, String, Table, Text, create_engine
                from sqlalchemy.engine import make_url

                url = make_url(self.settings.database_url)
                connect_args = {"connect_timeout": 3} if url.get_backend_name() == "postgresql" else {}
                engine = create_engine(url, pool_pre_ping=True, connect_args=connect_args)
                metadata = MetaData()
                table = Table(
                    "incident_reports",
                    metadata,
                    Column("id", String(64), primary_key=True),
                    Column("generated_at", String(64), nullable=False, index=True),
                    Column("payload", Text, nullable=False),
                )
                metadata.create_all(engine)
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

        try:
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

    def save(self, report: Report) -> None:
        payload = report.model_dump_json()

        if self.settings.database_url:
            from sqlalchemy import select

            with self._database(write=True) as conn:
                exists = conn.execute(
                    select(self._table.c.id).where(self._table.c.id == report.id)
                ).first()
                if exists is not None:
                    conn.execute(
                        self._table.update()
                        .where(self._table.c.id == report.id)
                        .values(
                            generated_at=report.generated_at.isoformat(),
                            payload=payload,
                        )
                    )
                else:
                    conn.execute(
                        self._table.insert().values(
                            id=report.id,
                            generated_at=report.generated_at.isoformat(),
                            payload=payload,
                        )
                    )

        if self._redis is not None:
            try:
                if self.settings.database_url:
                    with self._redis.pipeline() as pipeline:
                        pipeline.set(self._key(report.id), payload)
                        pipeline.zadd(self._REDIS_INDEX_KEY, {report.id: report.generated_at.timestamp()})
                        pipeline.execute()
                    self.storage_error = None
                else:
                    self._redis.set(self._key(report.id), payload)
                    if hasattr(self._redis, "zadd"):
                        self._redis.zadd(self._REDIS_INDEX_KEY, {report.id: report.generated_at.timestamp()})
            except self._redis_error as exc:
                if not self.settings.database_url:
                    raise ReportStoreUnavailable("Report cache unavailable.") from exc
                self.storage_error = "Redis report mirror unavailable."

        if not self.settings.database_url:
            with self._lock:
                self._mem[report.id] = report

    def get(self, report_id: str) -> Optional[Report]:
        if self.settings.database_url:
            from sqlalchemy import select

            with self._database() as conn:
                row = conn.execute(
                    select(self._table.c.payload).where(self._table.c.id == report_id)
                ).first()
            return Report.model_validate_json(row[0]) if row is not None else None

        with self._lock:
            if report_id in self._mem:
                return self._mem[report_id]

        if self._redis is not None:
            data = self._redis.get(self._key(report_id))
            if data:
                report = Report.model_validate_json(data)
                with self._lock:
                    self._mem[report_id] = report
                return report
        return None

    def list_ids(self) -> list[str]:
        if self.settings.database_url:
            from sqlalchemy import desc, select

            with self._database() as conn:
                rows = conn.execute(
                    select(self._table.c.id).order_by(desc(self._table.c.generated_at))
                ).all()
            return [r[0] for r in rows]

        if self._redis is not None and hasattr(self._redis, "zrevrange"):
            return list(self._redis.zrevrange(self._REDIS_INDEX_KEY, 0, -1))

        with self._lock:
            return list(self._mem.keys())

    def list_reports(self, limit: int = 20, offset: int = 0) -> tuple[list[Report], int]:
        """Return a page of stored reports, newest first, plus the total count."""
        if self.settings.database_url:
            from sqlalchemy import desc, func, select

            with self._database() as conn:
                total = int(
                    conn.execute(select(func.count()).select_from(self._table)).scalar_one()
                )
                rows = conn.execute(
                    select(self._table.c.payload)
                    .order_by(desc(self._table.c.generated_at))
                    .limit(limit)
                    .offset(offset)
                ).all()
            page = [Report.model_validate_json(r[0]) for r in rows]
            return page, total

        if self._redis is not None and hasattr(self._redis, "zrevrange"):
            total = int(self._redis.zcard(self._REDIS_INDEX_KEY))
            ids = list(self._redis.zrevrange(self._REDIS_INDEX_KEY, offset, offset + limit - 1))
            page = [r for rid in ids if (r := self.get(rid)) is not None]
            return page, total

        with self._lock:
            reports = list(self._mem.values())
        reports.sort(key=lambda r: r.generated_at, reverse=True)
        total = len(reports)
        page = reports[offset : offset + limit]
        return page, total


_store: Optional[ReportStore] = None


def get_store() -> ReportStore:
    global _store
    if _store is None:
        _store = ReportStore()
    return _store
