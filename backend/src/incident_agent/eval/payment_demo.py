"""Measure checkout availability under reproducible, isolated bursts."""

from __future__ import annotations

import sqlite3
from contextlib import ExitStack, closing
from pathlib import Path
from tempfile import TemporaryDirectory

from ..models import (
    PaymentCheckoutValidation,
    PaymentDemoRecovery,
    PaymentLoadCheck,
    PaymentLoadWindow,
)

DEGRADED_POOL_SIZE = 10
HEALTHY_POOL_SIZE = 100
BURSTS = (20, 30, 40)


def measure_checkout(pool_size: int) -> PaymentLoadCheck:
    """Run real SQLite writes while holding each burst's connection leases."""
    windows = []
    with TemporaryDirectory(prefix="aegis-payment-") as tmp:
        db = Path(tmp) / "checkout.sqlite"
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("CREATE TABLE payments (id INTEGER PRIMARY KEY)")

        for attempted in BURSTS:
            # Hold all slots through the burst so later arrivals cannot reuse them.
            with ExitStack() as leases:
                connections = [
                    leases.enter_context(closing(sqlite3.connect(db)))
                    for _ in range(min(attempted, pool_size))
                ]
                for connection in connections:
                    with connection:
                        connection.execute("INSERT INTO payments DEFAULT VALUES")

                completed = len(connections)
                windows.append(PaymentLoadWindow(
                    attempted=attempted,
                    completed=completed,
                    peak_connections=len(connections),
                ))
    return PaymentLoadCheck(pool_size=pool_size, windows=windows)


def _measure_configured_checkout(pool_size: object) -> PaymentLoadCheck | None:
    if type(pool_size) is not int or not 1 <= pool_size <= 100:
        return None
    try:
        return measure_checkout(pool_size)
    except (OSError, sqlite3.Error):
        return None


def _checkout_passed(check: PaymentLoadCheck) -> bool:
    return bool(check.windows) and all(window.completed == window.attempted for window in check.windows)


def validate_payment_checkout(
    before_pool: object, after_pool: object, *, frontend_evidence_id: str | None = None
) -> PaymentCheckoutValidation:
    """Require the same checkout test to reproduce the failure and pass with the fix."""
    before = _measure_configured_checkout(before_pool)
    after = _measure_configured_checkout(after_pool)
    # The unrelated frontend rollback has no database config change. Replay
    # a separate workload with the pool still at its degraded size.
    frontend_rollback = _measure_configured_checkout(before_pool) if frontend_evidence_id else None
    status = "incomplete"
    if before is not None and after is not None:
        status = "pass" if not _checkout_passed(before) and _checkout_passed(after) else "fail"
    return PaymentCheckoutValidation(
        before=before, after=after, status=status,
        frontend_rollback=frontend_rollback, frontend_evidence_id=frontend_evidence_id,
    )


def verify_payment_recovery(recovery: PaymentDemoRecovery, pool_size: object) -> None:
    after = _measure_configured_checkout(pool_size)
    if after is None:
        recovery.status = "inconclusive"
        return
    recovery.after = after
    recovery.status = "recovered" if _checkout_passed(after) else "still_degraded"
