"""Standalone background worker processing queued AEGIS jobs.

Run directly with:
    python -m incident_agent.worker
    aegis --worker
"""

from __future__ import annotations

import argparse
import logging
import signal
import socket
import time
from datetime import datetime, timezone
from threading import Event
from typing import Optional
from uuid import uuid4

from .agent import run_investigation
from .config import Settings, get_settings
from .jobs import JobStore, get_job_store
from .models import (
    Incident,
    InvestigateRequest,
    InvestigationJob,
    JobStatus,
    JobType,
    ValidateReportRequest,
)
from .remediate import build_or_refresh_remediation_plan
from .security import collect_runtime_secrets, emit_audit_event, redact_secrets, redact_value
from .store import ReportStore, get_store
from .validate import run_fix_validation

logger = logging.getLogger("incident_agent.worker")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def default_worker_id() -> str:
    return f"worker-{socket.gethostname()}-{uuid4().hex[:6]}"


def process_job(
    job_id: str,
    *,
    worker_id: str | None = None,
    settings: Settings | None = None,
    report_store: ReportStore | None = None,
    job_store: JobStore | None = None,
) -> Optional[InvestigationJob]:
    """Claim and execute a single queued job safely with distributed lock protection."""
    cfg = settings or get_settings()
    rstore = report_store or get_store()
    jstore = job_store or get_job_store()
    wid = worker_id or default_worker_id()

    job = jstore.get_job(job_id)
    if job is None:
        return None

    if not jstore.acquire_execution_lock(job_id, wid):
        logger.debug("Skipping job %s: locked by another worker", job_id)
        return jstore.get_job(job_id)

    try:
        # Re-read fresh state under the lock to prevent duplicate execution.
        fresh = jstore.get_job(job_id)
        if fresh is not None:
            job = fresh
        if job.status == JobStatus.COMPLETED:
            return job

        job.status = JobStatus.RUNNING
        job.attempt += 1
        job.worker_id = wid
        job.started_at = _utcnow()
        job.error = None
        jstore.save_job(job)

        if job.job_type == JobType.INVESTIGATION:
            existing_report = (
                rstore.get_by_idempotency_key(job.idempotency_key)
                if job.idempotency_key
                else None
            )
            if existing_report is not None:
                job.report_id = existing_report.id
                job.status = JobStatus.COMPLETED
                job.completed_at = _utcnow()
                jstore.save_job(job)
                return job

            req = InvestigateRequest.model_validate(job.request_payload or {})
            secrets = collect_runtime_secrets(cfg)
            incident_data = redact_value(req.model_dump(), secrets)
            incident_data.pop("idempotency_key", None)
            incident = Incident.model_validate(incident_data)
            if req.incident_timestamp is not None:
                incident.created_at = req.incident_timestamp

            report = run_investigation(incident, settings=cfg)
            report.idempotency_key = job.idempotency_key
            rstore.save(report)

            job.report_id = report.id
            job.target_report_id = report.id
            job.status = JobStatus.COMPLETED
            job.completed_at = _utcnow()
            jstore.save_job(job)
            emit_audit_event(
                "job.investigation.completed",
                target=job.job_id,
                details={"report_id": report.id, "worker_id": wid},
                settings=cfg,
            )
            return job

        if job.job_type == JobType.VALIDATION:
            target_id = job.target_report_id or job.report_id
            if not target_id:
                raise ValueError("Validation job missing target_report_id.")

            with rstore.acquire_lock(f"report:{target_id}"):
                report = rstore.get(target_id)
                if report is None:
                    raise ValueError(f"Target report '{target_id}' not found.")
                expected_version = report.version
                val_req = (
                    ValidateReportRequest.model_validate(job.request_payload)
                    if job.request_payload
                    else None
                )
                validation = run_fix_validation(report, req=val_req, settings=cfg)
                if report.validation_report:
                    report.validation_history = [
                        *report.validation_history[-9:], report.validation_report
                    ]
                report.validation_report = validation
                if report.remediation_plan is not None:
                    build_or_refresh_remediation_plan(report)
                report.timeline.append(
                    f"→ validate ({validation.status}): {validation.passed_count} passed, "
                    f"{validation.failed_count} failed, {validation.incomplete_count} incomplete"
                )
                rstore.save(report, expected_version=expected_version)

            job.report_id = report.id
            job.status = JobStatus.COMPLETED
            job.completed_at = _utcnow()
            jstore.save_job(job)
            emit_audit_event(
                "job.validation.completed",
                target=job.job_id,
                details={
                    "report_id": report.id,
                    "validation_id": validation.validation_id,
                    "status": validation.status,
                    "worker_id": wid,
                },
                settings=cfg,
            )
            return job

        raise ValueError(f"Unsupported job type '{job.job_type}'.")

    except Exception as exc:  # noqa: BLE001 - worker records failure and stays healthy
        secrets = collect_runtime_secrets(cfg)
        safe_err = redact_secrets(f"{type(exc).__name__}: {exc}", secrets)[:1000]
        logger.exception("Job %s failed on %s", job_id, wid)
        job.status = JobStatus.FAILED
        job.error = safe_err
        job.completed_at = _utcnow()
        try:
            jstore.save_job(job)
        except Exception:  # noqa: BLE001
            pass
        emit_audit_event(
            "job.failed",
            target=job_id,
            details={"worker_id": wid, "error": safe_err},
            settings=cfg,
        )
        return job
    finally:
        jstore.release_execution_lock(job_id, wid)


def run_worker_once(
    *,
    worker_id: str | None = None,
    settings: Settings | None = None,
    report_store: ReportStore | None = None,
    job_store: JobStore | None = None,
    timeout_seconds: float = 0.0,
) -> Optional[InvestigationJob]:
    """Dequeue and process a single queued job (useful for synchronous tests/CLI batching)."""
    cfg = settings or get_settings()
    rstore = report_store or get_store()
    jstore = job_store or get_job_store()
    wid = worker_id or default_worker_id()

    job = jstore.dequeue_job(timeout_seconds=timeout_seconds)
    if job is None:
        return None
    return process_job(
        job.job_id,
        worker_id=wid,
        settings=cfg,
        report_store=rstore,
        job_store=jstore,
    )


def run_worker_loop(
    *,
    worker_id: str | None = None,
    settings: Settings | None = None,
    stop_event: Event | None = None,
    max_jobs: int | None = None,
) -> int:
    """Continuously consume background jobs until stopped or ``max_jobs`` reached."""
    cfg = settings or get_settings()
    rstore = get_store()
    jstore = get_job_store()
    wid = worker_id or default_worker_id()
    stopper = stop_event or Event()
    processed = 0

    logger.info(
        "AEGIS worker %s started (storage=%s, redis=%s)",
        wid,
        rstore.backend_name(),
        bool(cfg.redis_url),
    )
    while not stopper.is_set():
        if max_jobs is not None and processed >= max_jobs:
            break
        try:
            job = jstore.dequeue_job(timeout_seconds=float(cfg.job_poll_timeout_seconds))
            if job is None:
                continue
            process_job(
                job.job_id,
                worker_id=wid,
                settings=cfg,
                report_store=rstore,
                job_store=jstore,
            )
            processed += 1
        except Exception as exc:  # noqa: BLE001 - keep worker resilient across transient glitches
            logger.warning("Worker %s poll error: %s", wid, exc)
            time.sleep(0.5)
    logger.info("AEGIS worker %s stopped after processing %d job(s)", wid, processed)
    return processed


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=get_settings().log_level,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    parser = argparse.ArgumentParser(prog="incident_agent.worker")
    parser.add_argument("--worker-id", default=None, help="Explicit worker identity")
    parser.add_argument("--once", action="store_true", help="Process one queued job and exit")
    args = parser.parse_args(argv)

    stop_event = Event()

    def _handle_signal(_signum, _frame):
        stop_event.set()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_signal)
            except ValueError:
                pass

    if args.once:
        run_worker_once(worker_id=args.worker_id)
        return 0

    run_worker_loop(worker_id=args.worker_id, stop_event=stop_event)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
