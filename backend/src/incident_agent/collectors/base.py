"""Base collector abstraction.

A *collector* gathers :class:`Evidence` about an incident from one data
source (Prometheus, Loki, Kubernetes, GitHub, Jenkins, ...).

Design goals:
    * Works offline when ``MOCK_MODE`` is enabled, returning synthetic evidence
      explicitly marked with ``CollectorStatus.MOCK``.
    * In LIVE mode (``MOCK_MODE=false``), never silently substitutes mock data;
      unconfigured or failing collectors surface explicit ``UNCONFIGURED`` or
      ``ERROR`` outcomes.
    * Lazy dependencies: heavy SDKs are imported inside ``_collect_live``.
    * Secret redaction and bounded retries/timeouts on network calls.
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from typing import Any

from ..config import Settings, get_settings
from ..models import (
    CollectorOutcome,
    CollectorStatus,
    Evidence,
    Incident,
    compute_evidence_fingerprint,
)
from ..security import collect_runtime_secrets, redact_secrets, redact_value

_TRANSIENT_STATUS_CODES = {429, 502, 503, 504}


class Collector(ABC):
    """Base class for all evidence collectors."""

    name: str = "base"

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self._lookback_minutes: int = 15

    # ---- public API ------------------------------------------------- #
    def collect_with_status(
        self, incident: Incident, lookback_minutes: int = 15
    ) -> tuple[list[Evidence], CollectorOutcome]:
        """Gather evidence and return an explicit :class:`CollectorOutcome`."""
        self._lookback_minutes = max(1, int(lookback_minutes))
        secrets = collect_runtime_secrets(self.settings)

        if self.settings.mock_mode:
            items = self._normalize_items(self._mock(incident), incident, secrets)
            return items, CollectorOutcome(
                source=self.name,
                status=CollectorStatus.MOCK,
                findings_count=len(items),
                anomalous_count=sum(1 for e in items if e.anomalous),
            )

        try:
            if not self.available():
                return [], CollectorOutcome(
                    source=self.name,
                    status=CollectorStatus.UNCONFIGURED,
                    error=f"{self.name} collector is not configured for live access.",
                )
            items = self._normalize_items(self._collect_live(incident), incident, secrets)
        except Exception as exc:  # noqa: BLE001
            return [], CollectorOutcome(
                source=self.name,
                status=CollectorStatus.ERROR,
                error=redact_secrets(str(exc), secrets),
            )

        return items, CollectorOutcome(
            source=self.name,
            status=CollectorStatus.LIVE,
            findings_count=len(items),
            anomalous_count=sum(1 for e in items if e.anomalous),
        )

    def collect(self, incident: Incident) -> list[Evidence]:
        """Gather evidence (returns ``[]`` on error/unconfigured in LIVE mode)."""
        items, _ = self.collect_with_status(incident)
        return items

    def _normalize_items(
        self,
        items: list[Evidence],
        incident: Incident,
        secrets: list[str],
    ) -> list[Evidence]:
        """Ensure every Evidence item records source, service, redacted payloads, and fingerprint."""
        for ev in items:
            ev.incident_id = ev.incident_id or incident.id
            ev.source = self.name
            if ev.timestamp.tzinfo is None:
                ev.timestamp = ev.timestamp.replace(tzinfo=timezone.utc)
            else:
                ev.timestamp = ev.timestamp.astimezone(timezone.utc)
            if not ev.service:
                raw_svc = None
                if isinstance(ev.raw, dict):
                    raw_svc = ev.raw.get("service") or ev.raw.get("app")
                ev.service = str(raw_svc) if raw_svc else incident.service
            ev.summary = redact_secrets(ev.summary, secrets)
            if ev.detail is not None:
                ev.detail = redact_secrets(ev.detail, secrets)
            if ev.raw:
                ev.raw = redact_value(ev.raw, secrets)
            if not ev.fingerprint:
                ev.fingerprint = compute_evidence_fingerprint(
                    source=ev.source,
                    kind=ev.kind.value,
                    service=ev.service,
                    summary=ev.summary,
                    detail=ev.detail,
                )
        return items

    def _incident_window(self, incident: Incident) -> tuple[datetime, datetime]:
        end = datetime.now(timezone.utc)
        if incident.incident_timestamp is not None:
            end = min(end, incident.reference_time + timedelta(minutes=5))
        # Keep the requested history relative to onset rather than shifting it forward.
        start = min(end, incident.reference_time) - timedelta(minutes=self._lookback_minutes)
        return start, end

    @staticmethod
    def _source_time(value: object, units_per_second: int | None = None) -> dict[str, Any]:
        """Return evidence fields for a valid timestamp supplied by the source."""
        try:
            if units_per_second is not None:
                timestamp = datetime.fromtimestamp(float(str(value)) / units_per_second, timezone.utc)
            elif isinstance(value, datetime):
                timestamp = value
            elif isinstance(value, str):
                timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            else:
                return {}
        except (ValueError, OverflowError, OSError):
            return {}
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        return {"timestamp": timestamp.astimezone(timezone.utc), "timestamp_origin": "source"}

    def _http_get(
        self,
        client: Any,
        url: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> Any:
        """Bounded retry wrapper for HTTP GET calls against telemetry backends."""
        import httpx

        max_retries = max(0, int(getattr(self.settings, "collector_max_retries", 1)))
        last_exc: Exception | None = None
        for attempt in range(max_retries + 1):
            try:
                resp = client.get(url, params=params)
                status_code = getattr(resp, "status_code", 200)
                if (
                    isinstance(status_code, int)
                    and status_code in _TRANSIENT_STATUS_CODES
                    and attempt < max_retries
                ):
                    time.sleep(0.15 * (attempt + 1))
                    continue
                resp.raise_for_status()
                return resp
            except (httpx.TimeoutException, httpx.ConnectError) as exc:
                last_exc = exc
                if attempt < max_retries:
                    time.sleep(0.15 * (attempt + 1))
                    continue
                raise
        if last_exc is not None:  # pragma: no cover
            raise last_exc
        raise RuntimeError("HTTP GET failed without response")  # pragma: no cover

    # ---- to be implemented by subclasses ---------------------------- #
    @abstractmethod
    def available(self) -> bool:
        """Return True when the collector is configured for live access."""
        raise NotImplementedError

    @abstractmethod
    def _mock(self, incident: Incident) -> list[Evidence]:
        """Return synthetic evidence for offline/demo use."""
        raise NotImplementedError

    def _collect_live(self, incident: Incident) -> list[Evidence]:
        """Collect real evidence when implemented for this integration."""
        raise NotImplementedError(f"{self.name} does not implement live collection.")


def local_fixture_options(base: str) -> dict:
    """Direct HTTP only for loopback fixtures. Leave remote TLS and proxies intact."""
    import ssl
    from urllib.parse import urlsplit

    url = urlsplit(base)
    if url.scheme == "http" and url.hostname == "127.0.0.1":
        # No redirects or TLS are needed for the embedded HTTP fixture server.
        # This client context still requires verified certificates for any TLS.
        return {"trust_env": False, "verify": ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)}
    return {}
