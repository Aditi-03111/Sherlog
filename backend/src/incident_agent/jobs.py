"""Asynchronous background job queue backed by Redis and SQL persistence.

Jobs track explicit lifecycle states (``queued``, ``running``, ``completed``,
``failed``) in Redis and/or SQL so job status survives API restarts and multiple
independent workers can consume queued investigations without duplicate execution.
"""

from __future__ import annotations

import hashlib
import time
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
from threading import Lock
from typing import Any, Optional

from .config import Settings, get_settings
from .models import (
    InvestigateRequest,
    InvestigationJob,
    JobStatus,
    JobType,
    ValidateReportRequest,
)
from .security import collect_runtime_secrets, redact_value

_RELEASE_LOCK_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
end
return 0
"""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class JobQueueUnavailable(RuntimeError):
    """Raised when the configured job store or Redis queue cannot be accessed."""


class JobStore:
    _REDIS_QUEUE_KEY = "aegis:jobs:queue"
    _REDIS_INDEX_KEY = "aegis:jobs:index"
    _REDIS_JOB_PREFIX = "aegis:job:"
    _REDIS_IDEM_PREFIX = "aegis:idem:job:"
    _REDIS_LOCK_PREFIX = "aegis:job:lock:"

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self._lock = Lock()
        self._sqlite_write_lock = Lock()
        self._mem: dict[str, InvestigationJob] = {}
        self._mem_queue: deque[str] = deque()
        self._mem_idempotency: dict[str, str] = {}
        self._active_local_locks: dict[str, str] = {}
        self._redis = None
        self._redis_error = OSError
        self._engine = None
        self._table = None

        if self.settings.database_url:
            try:
                self._initialize_database()
            except JobQueueUnavailable:
                pass

        if self.settings.redis_url:
            try:
                import redis  # lazy

                self._redis_error = redis.exceptions.RedisError
                self._redis = redis.Redis.from_url(
                    self.settings.redis_url,
                    decode_responses=True,
                    socket_connect_timeout=2,
                    socket_timeout=max(3, int(self.settings.job_poll_timeout_seconds) + 2),
                    health_check_interval=30,
                )
                self._redis.ping()
            except Exception:  # noqa: BLE001 - fallback to SQL/memory if Redis unreachable
                self._redis = None

    def _initialize_database(self) -> None:
        with self._lock:
            if self._engine is not None:
                return
            engine = None
            try:
                from sqlalchemy import (
                    Column,
                    Index,
                    Integer,
                    MetaData,
                    String,
                    Table,
                    Text,
                    create_engine,
                    event,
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
                            "pool_size": max(1, min(8, int(self.settings.db_pool_size))),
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
                    "incident_jobs",
                    metadata,
                    Column("id", String(64), primary_key=True),
                    Column("job_type", String(32), nullable=False),
                    Column("status", String(32), nullable=False, index=True),
                    Column("idempotency_key", String(128), nullable=True),
                    Column("target_report_id", String(64), nullable=True),
                    Column("report_id", String(64), nullable=True),
                    Column("worker_id", String(128), nullable=True),
                    Column("attempt", Integer, nullable=False, default=0),
                    Column("created_at", String(64), nullable=False, index=True),
                    Column("updated_at", String(64), nullable=False),
                    Column("payload", Text, nullable=False),
                    Index("ix_incident_jobs_status_created_at", "status", "created_at"),
                    Index("ix_incident_jobs_idempotency_key", "idempotency_key", unique=True),
                )
                with engine.begin() as ddl_conn:
                    if backend == "postgresql":
                        ddl_conn.execute(text("SELECT pg_advisory_xact_lock(94827102)"))
                    metadata.create_all(ddl_conn)
            except Exception as exc:
                if engine is not None:
                    engine.dispose()
                raise JobQueueUnavailable("Job database unavailable.") from exc
            self._engine = engine
            self._table = table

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
            raise JobQueueUnavailable("Job database unavailable.") from exc

    @classmethod
    def _job_key(cls, job_id: str) -> str:
        return f"{cls._REDIS_JOB_PREFIX}{job_id}"

    @classmethod
    def _idem_key(cls, idempotency_key: str) -> str:
        digest = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:32]
        return f"{cls._REDIS_IDEM_PREFIX}{digest}"

    @classmethod
    def _lock_key(cls, job_id: str) -> str:
        return f"{cls._REDIS_LOCK_PREFIX}{job_id}"

    def save_job(self, job: InvestigationJob) -> None:
        job.updated_at = _utcnow()
        payload = job.model_dump_json()

        if self.settings.database_url:
            from sqlalchemy import select

            with self._database(write=True) as conn:
                exists = conn.execute(
                    select(self._table.c.id).where(self._table.c.id == job.job_id)
                ).first()
                values = {
                    "job_type": job.job_type.value,
                    "status": job.status.value,
                    "idempotency_key": job.idempotency_key,
                    "target_report_id": job.target_report_id,
                    "report_id": job.report_id,
                    "worker_id": job.worker_id,
                    "attempt": int(job.attempt),
                    "created_at": job.created_at.isoformat(),
                    "updated_at": job.updated_at.isoformat(),
                    "payload": payload,
                }
                if exists is not None:
                    conn.execute(
                        self._table.update()
                        .where(self._table.c.id == job.job_id)
                        .values(**values)
                    )
                else:
                    conn.execute(self._table.insert().values(id=job.job_id, **values))

        if self._redis is not None:
            try:
                if hasattr(self._redis, "pipeline"):
                    with self._redis.pipeline() as pipeline:
                        pipeline.set(self._job_key(job.job_id), payload)
                        pipeline.zadd(
                            self._REDIS_INDEX_KEY,
                            {job.job_id: job.created_at.timestamp()},
                        )
                        if job.idempotency_key:
                            pipeline.set(self._idem_key(job.idempotency_key), job.job_id)
                        pipeline.execute()
                else:
                    self._redis.set(self._job_key(job.job_id), payload)
                    if hasattr(self._redis, "zadd"):
                        self._redis.zadd(
                            self._REDIS_INDEX_KEY,
                            {job.job_id: job.created_at.timestamp()},
                        )
                    if job.idempotency_key:
                        self._redis.set(self._idem_key(job.idempotency_key), job.job_id)
            except self._redis_error as exc:
                if not self.settings.database_url:
                    raise JobQueueUnavailable("Redis job store unavailable.") from exc

        if not self.settings.database_url and not self.settings.redis_url:
            with self._lock:
                self._mem[job.job_id] = job
                if job.idempotency_key:
                    self._mem_idempotency[job.idempotency_key] = job.job_id

    def get_job(self, job_id: str) -> Optional[InvestigationJob]:
        # Prefer Redis when active for lowest-latency live status; fall back to SQL for restarts.
        if self._redis is not None:
            try:
                raw = self._redis.get(self._job_key(job_id))
                if raw:
                    return InvestigationJob.model_validate_json(raw)
            except self._redis_error as exc:
                if not self.settings.database_url:
                    raise JobQueueUnavailable("Redis job store unavailable.") from exc

        if self.settings.database_url:
            from sqlalchemy import select

            with self._database() as conn:
                row = conn.execute(
                    select(self._table.c.payload).where(self._table.c.id == job_id)
                ).first()
            return InvestigationJob.model_validate_json(row[0]) if row is not None else None

        with self._lock:
            return self._mem.get(job_id)

    def get_by_idempotency_key(self, idempotency_key: str) -> Optional[InvestigationJob]:
        key = idempotency_key.strip()
        if not key:
            return None

        if self._redis is not None:
            try:
                job_id = self._redis.get(self._idem_key(key))
                if job_id:
                    found = self.get_job(job_id)
                    if found is not None:
                        return found
            except self._redis_error as exc:
                if not self.settings.database_url:
                    raise JobQueueUnavailable("Redis job store unavailable.") from exc

        if self.settings.database_url:
            from sqlalchemy import select

            with self._database() as conn:
                row = conn.execute(
                    select(self._table.c.payload).where(
                        self._table.c.idempotency_key == key
                    )
                ).first()
            return InvestigationJob.model_validate_json(row[0]) if row is not None else None

        with self._lock:
            job_id = self._mem_idempotency.get(key)
            return self._mem.get(job_id) if job_id else None

    def list_jobs(
        self,
        limit: int = 20,
        offset: int = 0,
        *,
        status: Optional[JobStatus] = None,
    ) -> tuple[list[InvestigationJob], int]:
        if self.settings.database_url:
            from sqlalchemy import func, select

            with self._database() as conn:
                count_stmt = select(func.count()).select_from(self._table)
                data_stmt = select(self._table.c.payload)
                if status is not None:
                    count_stmt = count_stmt.where(self._table.c.status == status.value)
                    data_stmt = data_stmt.where(self._table.c.status == status.value)
                total = conn.execute(count_stmt).scalar_one()
                rows = conn.execute(
                    data_stmt.order_by(self._table.c.created_at.desc())
                    .offset(offset)
                    .limit(limit)
                ).all()
            return [InvestigationJob.model_validate_json(row[0]) for row in rows], int(total)

        if self._redis is not None and hasattr(self._redis, "zrevrange"):
            try:
                all_ids = list(self._redis.zrevrange(self._REDIS_INDEX_KEY, 0, -1))
            except self._redis_error as exc:
                raise JobQueueUnavailable("Redis job index unavailable.") from exc
            jobs = [j for jid in all_ids if (j := self.get_job(jid)) is not None]
            if status is not None:
                jobs = [j for j in jobs if j.status == status]
            return jobs[offset : offset + limit], len(jobs)

        with self._lock:
            ordered = sorted(
                self._mem.values(),
                key=lambda j: j.created_at,
                reverse=True,
            )
            if status is not None:
                ordered = [j for j in ordered if j.status == status]
            return ordered[offset : offset + limit], len(ordered)

    def _push_to_queue(self, job_id: str) -> None:
        if self._redis is not None and hasattr(self._redis, "lpush"):
            try:
                self._redis.lpush(self._REDIS_QUEUE_KEY, job_id)
                return
            except self._redis_error as exc:
                if not self.settings.database_url:
                    raise JobQueueUnavailable("Redis job queue unavailable.") from exc

        if not self.settings.database_url and not self.settings.redis_url:
            with self._lock:
                self._mem_queue.append(job_id)

    def enqueue_investigation(
        self,
        req: InvestigateRequest,
        *,
        idempotency_key: Optional[str] = None,
    ) -> tuple[InvestigationJob, bool]:
        """Enqueue an asynchronous incident investigation job (idempotent when key supplied)."""
        effective_key = (idempotency_key or req.idempotency_key or "").strip() or None
        secrets = collect_runtime_secrets(self.settings)
        sanitized_payload = redact_value(req.model_dump(mode="json"), secrets)

        if effective_key:
            existing = self.get_by_idempotency_key(effective_key)
            if existing is not None and existing.status != JobStatus.FAILED:
                return existing, True
            if existing is not None and existing.status == JobStatus.FAILED:
                # Re-queue failed job cleanly on explicit retry while preserving job_id/attempts.
                existing.status = JobStatus.QUEUED
                existing.error = None
                existing.started_at = None
                existing.completed_at = None
                existing.request_payload = sanitized_payload
                self.save_job(existing)
                self._push_to_queue(existing.job_id)
                return existing, False

        job = InvestigationJob(
            job_type=JobType.INVESTIGATION,
            status=JobStatus.QUEUED,
            idempotency_key=effective_key,
            request_payload=sanitized_payload,
        )
        try:
            self.save_job(job)
        except JobQueueUnavailable:
            # Handle race on unique idempotency_key by returning winner.
            if effective_key:
                winner = self.get_by_idempotency_key(effective_key)
                if winner is not None:
                    return winner, True
            raise

        self._push_to_queue(job.job_id)
        return job, False

    def enqueue_validation(
        self,
        report_id: str,
        req: ValidateReportRequest | None = None,
        *,
        idempotency_key: Optional[str] = None,
    ) -> tuple[InvestigationJob, bool]:
        """Enqueue an asynchronous Aegis Validate run against an existing report."""
        effective_key = (idempotency_key or "").strip() or None
        if effective_key:
            existing = self.get_by_idempotency_key(effective_key)
            if existing is not None and existing.status != JobStatus.FAILED:
                return existing, True

        job = InvestigationJob(
            job_type=JobType.VALIDATION,
            status=JobStatus.QUEUED,
            idempotency_key=effective_key,
            target_report_id=report_id,
            report_id=report_id,
            request_payload=req.model_dump(mode="json") if req is not None else None,
        )
        self.save_job(job)
        self._push_to_queue(job.job_id)
        return job, False

    def dequeue_job(self, *, timeout_seconds: float = 2.0) -> Optional[InvestigationJob]:
        """Pop the next queued job ID from Redis (blocking when timeout >= 1s) or SQL/memory."""
        job_id: Optional[str] = None

        if self._redis is not None:
            try:
                if timeout_seconds >= 1 and hasattr(self._redis, "brpop"):
                    res = self._redis.brpop(
                        self._REDIS_QUEUE_KEY,
                        timeout=max(1, int(round(timeout_seconds))),
                    )
                    if res:
                        job_id = res[1]
                elif hasattr(self._redis, "rpop"):
                    job_id = self._redis.rpop(self._REDIS_QUEUE_KEY)
            except self._redis_error:
                job_id = None

        if job_id is not None:
            return self.get_job(job_id)

        # Fallback: recover queued jobs persisted in SQL (e.g., if Redis was unavailable
        # at enqueue time or in SQLite-only setups without Redis).
        if self.settings.database_url:
            from sqlalchemy import select

            with self._database() as conn:
                rows = conn.execute(
                    select(self._table.c.payload)
                    .where(self._table.c.status == JobStatus.QUEUED.value)
                    .order_by(self._table.c.created_at.asc())
                    .limit(1)
                ).all()
            if rows:
                return InvestigationJob.model_validate_json(rows[0][0])
            if self._redis is None and timeout_seconds > 0:
                time.sleep(min(0.2, timeout_seconds))
            return None

        if not self.settings.redis_url:
            with self._lock:
                if self._mem_queue:
                    job_id = self._mem_queue.popleft()
            if job_id is not None:
                return self.get_job(job_id)
            if timeout_seconds > 0:
                time.sleep(min(0.2, timeout_seconds))
        return None

    def acquire_execution_lock(self, job_id: str, worker_id: str) -> bool:
        """Prevent two worker instances from executing ``job_id`` concurrently."""
        with self._lock:
            if job_id in self._active_local_locks:
                return False
            self._active_local_locks[job_id] = worker_id

        if self._redis is not None and callable(getattr(self._redis, "eval", None)):
            ttl = max(30, int(self.settings.job_lock_ttl_seconds))
            try:
                acquired = bool(
                    self._redis.set(self._lock_key(job_id), worker_id, nx=True, ex=ttl)
                )
            except self._redis_error:
                acquired = True
            if not acquired:
                with self._lock:
                    self._active_local_locks.pop(job_id, None)
                return False
        return True

    def release_execution_lock(self, job_id: str, worker_id: str) -> None:
        if self._redis is not None and callable(getattr(self._redis, "eval", None)):
            try:
                self._redis.eval(_RELEASE_LOCK_LUA, 1, self._lock_key(job_id), worker_id)
            except self._redis_error:
                pass
        with self._lock:
            if self._active_local_locks.get(job_id) == worker_id:
                self._active_local_locks.pop(job_id, None)


_job_store: Optional[JobStore] = None
_job_store_lock = Lock()


def get_job_store() -> JobStore:
    global _job_store
    if _job_store is None:
        with _job_store_lock:
            if _job_store is None:
                _job_store = JobStore()
    return _job_store


def reset_job_store() -> None:
    """Reset cached JobStore singleton (used in isolated tests)."""
    global _job_store
    with _job_store_lock:
        _job_store = None
