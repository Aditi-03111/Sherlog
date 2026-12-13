"""Live connectivity and integration verification across telemetry, storage, and LLM backends."""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import asdict, dataclass, field
from typing import Any

from ..collectors import build_collectors
from ..config import Settings, get_settings
from ..llm import build_llm
from ..models import CollectorStatus, Evidence, EvidenceKind, Incident, Severity
from ..security import collect_runtime_secrets, redact_secrets
from ..store import ReportStore


@dataclass
class IntegrationCheckResult:
    name: str
    category: str
    configured: bool
    status: str  # verified_live | empty | unconfigured | error
    latency_ms: int = 0
    items_observed: int = 0
    detail: str | None = None
    error: str | None = None


@dataclass
class IntegrationVerificationSummary:
    checks: list[IntegrationCheckResult] = field(default_factory=list)
    verified_live_count: int = 0
    unconfigured_count: int = 0
    error_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def verify_integrations(
    settings: Settings | None = None,
    *,
    service: str = "checkout",
    namespace: str = "production",
    include_llm: bool = True,
) -> IntegrationVerificationSummary:
    """Verify configured live integrations cleanly without substituting mock data."""
    base = settings or get_settings()
    live_settings = base.model_copy(update={"mock_mode": False})
    secrets = collect_runtime_secrets(live_settings)
    checks: list[IntegrationCheckResult] = []

    probe_incident = Incident(
        title=f"Live integration verification for {service}",
        description="Read-only preflight probe of configured observability, deployment, storage, and LLM integrations.",
        severity=Severity.HIGH,
        service=service,
        namespace=namespace,
    )

    # 1. All 7 telemetry & deployment collectors
    for collector in build_collectors(live_settings):
        started = time.perf_counter()
        items, outcome = collector.collect_with_status(probe_incident)
        elapsed_ms = round((time.perf_counter() - started) * 1000)

        if outcome.status == CollectorStatus.LIVE:
            status = "verified_live"
        elif outcome.status == CollectorStatus.UNCONFIGURED:
            status = "unconfigured"
        else:
            status = "error"

        checks.append(
            IntegrationCheckResult(
                name=collector.name,
                category="telemetry",
                configured=outcome.status != CollectorStatus.UNCONFIGURED,
                status=status,
                latency_ms=elapsed_ms,
                items_observed=len(items),
                detail=items[0].summary[:120] if items else None,
                error=redact_secrets(outcome.error, secrets) if outcome.error else None,
            )
        )

    # 2. PostgreSQL / SQLAlchemy storage
    if live_settings.database_url:
        started = time.perf_counter()
        try:
            store = ReportStore(live_settings)
            store.check_database()
            checks.append(
                IntegrationCheckResult(
                    name="postgres",
                    category="storage",
                    configured=True,
                    status="verified_live",
                    latency_ms=round((time.perf_counter() - started) * 1000),
                    items_observed=1,
                    detail="SQLAlchemy database health query succeeded",
                )
            )
        except Exception as exc:  # noqa: BLE001
            checks.append(
                IntegrationCheckResult(
                    name="postgres",
                    category="storage",
                    configured=True,
                    status="error",
                    latency_ms=round((time.perf_counter() - started) * 1000),
                    error=redact_secrets(str(exc), secrets),
                )
            )
    else:
        checks.append(
            IntegrationCheckResult(
                name="postgres",
                category="storage",
                configured=False,
                status="unconfigured",
                detail="DATABASE_URL not set",
            )
        )

    # 3. Redis cache / index
    if live_settings.redis_url:
        started = time.perf_counter()
        try:
            from redis import Redis

            client = Redis.from_url(live_settings.redis_url, socket_connect_timeout=3, socket_timeout=3)
            pong = client.ping()
            client.close()
            if not pong:
                raise RuntimeError("Redis ping returned False")
            checks.append(
                IntegrationCheckResult(
                    name="redis",
                    category="storage",
                    configured=True,
                    status="verified_live",
                    latency_ms=round((time.perf_counter() - started) * 1000),
                    items_observed=1,
                    detail="Redis PING succeeded",
                )
            )
        except Exception as exc:  # noqa: BLE001
            checks.append(
                IntegrationCheckResult(
                    name="redis",
                    category="storage",
                    configured=True,
                    status="error",
                    latency_ms=round((time.perf_counter() - started) * 1000),
                    error=redact_secrets(str(exc), secrets),
                )
            )
    else:
        checks.append(
            IntegrationCheckResult(
                name="redis",
                category="storage",
                configured=False,
                status="unconfigured",
                detail="REDIS_URL not set",
            )
        )

    # 4. Configured LLM provider
    if include_llm:
        issue = live_settings.provider_issue()
        if live_settings.llm_provider == "mock":
            checks.append(
                IntegrationCheckResult(
                    name="llm:mock",
                    category="llm",
                    configured=False,
                    status="unconfigured",
                    detail="LLM_PROVIDER=mock",
                )
            )
        elif issue:
            checks.append(
                IntegrationCheckResult(
                    name=f"llm:{live_settings.llm_provider}",
                    category="llm",
                    configured=False,
                    status="unconfigured",
                    error=issue,
                )
            )
        else:
            started = time.perf_counter()
            provider = build_llm(live_settings)
            probe_ev = [
                Evidence(
                    id="ev_1",
                    incident_id=probe_incident.id,
                    source="prometheus",
                    kind=EvidenceKind.METRIC,
                    service=service,
                    summary="p99 latency 6.4s > 1s SLO on checkout",
                    severity=Severity.CRITICAL,
                    anomalous=True,
                )
            ]
            rc, pname, pstatus, perr = provider.analyze_with_status(probe_incident, probe_ev)
            elapsed_ms = round((time.perf_counter() - started) * 1000)
            usage = getattr(provider, "last_usage", None)
            checks.append(
                IntegrationCheckResult(
                    name=f"llm:{pname}",
                    category="llm",
                    configured=True,
                    status="verified_live" if pstatus == "ok" else "error",
                    latency_ms=elapsed_ms,
                    items_observed=len(rc.evidence_refs),
                    detail=(
                        f"model={live_settings.resolved_model(pname)}, tokens={usage.total_tokens}, cost=${usage.estimated_cost_usd:.6f}"
                        if pstatus == "ok" and usage is not None
                        else rc.summary[:120]
                    ),
                    error=redact_secrets(perr, secrets) if perr else None,
                )
            )

    verified = sum(1 for c in checks if c.status in ("verified_live", "empty"))
    unconfigured = sum(1 for c in checks if c.status == "unconfigured")
    errors = sum(1 for c in checks if c.status == "error")
    return IntegrationVerificationSummary(
        checks=checks,
        verified_live_count=verified,
        unconfigured_count=unconfigured,
        error_count=errors,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="aegis verify-integrations",
        description="Verify live connectivity to telemetry collectors, Postgres, Redis, and Gemini.",
    )
    parser.add_argument("--service", default="checkout")
    parser.add_argument("--namespace", default="production")
    parser.add_argument("--skip-llm", action="store_true", help="Skip live LLM provider probe.")
    parser.add_argument("--json", action="store_true", help="Output JSON verification report.")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit with code 1 if any configured integration fails.",
    )
    args = parser.parse_args(argv)

    summary = verify_integrations(
        service=args.service,
        namespace=args.namespace,
        include_llm=not args.skip_llm,
    )
    if args.json:
        print(json.dumps(summary.to_dict(), indent=2))
    else:
        print("\n=== AEGIS Live Integration Verification ===")
        for chk in summary.checks:
            suffix = f" ({chk.latency_ms}ms, items={chk.items_observed})" if chk.configured else ""
            msg = chk.error or chk.detail or ""
            print(f"  [{chk.status.upper():13s}] {chk.name:18s}{suffix} {msg}".rstrip())
        print(
            f"\nSummary: {summary.verified_live_count} live/empty, "
            f"{summary.unconfigured_count} unconfigured, {summary.error_count} error(s)\n"
        )
    if args.strict and summary.error_count > 0:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
