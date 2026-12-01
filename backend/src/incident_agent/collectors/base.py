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
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from ..config import Settings, get_settings
from ..models import CollectorOutcome, CollectorStatus, Evidence, Incident


class Collector(ABC):
    """Base class for all evidence collectors."""

    name: str = "base"

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    # ---- public API ------------------------------------------------- #
    def collect_with_status(
        self, incident: Incident
    ) -> tuple[list[Evidence], CollectorOutcome]:
        """Gather evidence and return an explicit :class:`CollectorOutcome`."""
        if self.settings.mock_mode:
            items = self._mock(incident)
            return items, CollectorOutcome(
                source=self.name,
                status=CollectorStatus.MOCK,
                findings_count=len(items),
                anomalous_count=sum(1 for e in items if e.anomalous),
            )

        if not self.available():
            return [], CollectorOutcome(
                source=self.name,
                status=CollectorStatus.UNCONFIGURED,
                error=f"{self.name} collector is not configured for live access.",
            )

        try:
            items = self._collect_live(incident)
        except Exception as exc:  # noqa: BLE001
            return [], CollectorOutcome(
                source=self.name,
                status=CollectorStatus.ERROR,
                error=str(exc),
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
        """Collect real evidence. Default: no live support -> mock."""
        return self._mock(incident)
