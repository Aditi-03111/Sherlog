"""GitHub deployments / recent commits collector."""

from __future__ import annotations

from ..models import Evidence, EvidenceKind, Incident, Severity
from .base import Collector


class GitHubCollector(Collector):
    name = "github"

    def available(self) -> bool:
        return bool(self.settings.github_token and self.settings.github_repo)

    def _mock(self, incident: Incident) -> list[Evidence]:
        return [
            Evidence(
                source=self.name,
                kind=EvidenceKind.DEPLOYMENT,
                summary="Deployment shipped 8 minutes ago (commit a1b2c3d).",
                detail=(
                    "PR #412 'tune DB connection pool' merged to main; "
                    "changed SQLALCHEMY_POOL_SIZE from 20 to 5."
                ),
                severity=Severity.HIGH,
                anomalous=True,
                raw={
                    "sha": "a1b2c3d",
                    "pr": 412,
                    "title": "tune DB connection pool",
                    "minutes_ago": 8,
                },
            ),
        ]

    def _collect_live(self, incident: Incident) -> list[Evidence]:
        from datetime import datetime, timezone

        import httpx  # lazy

        repo = self.settings.github_repo
        api_base = self.settings.github_api_base.rstrip("/")
        headers = {
            "Authorization": f"Bearer {self.settings.github_token}",
            "Accept": "application/vnd.github+json",
        }
        with httpx.Client(timeout=10.0, headers=headers) as client:
            resp = client.get(
                f"{api_base}/repos/{repo}/commits",
                params={"per_page": 5},
            )
            resp.raise_for_status()
            commits = resp.json()

        ref_time = incident.created_at
        if ref_time.tzinfo is None:
            ref_time = ref_time.replace(tzinfo=timezone.utc)

        evidence: list[Evidence] = []
        for c in commits[:5]:
            commit_obj = c.get("commit", {}) or {}
            message = (commit_obj.get("message") or "").splitlines()[0]
            sha = (c.get("sha") or "")[:7]
            date_str = (
                (commit_obj.get("committer") or {}).get("date")
                or (commit_obj.get("author") or {}).get("date")
            )
            age_minutes = None
            is_recent = False
            if date_str:
                try:
                    dt = datetime.fromisoformat(str(date_str).replace("Z", "+00:00"))
                    age_minutes = round((ref_time - dt).total_seconds() / 60.0, 1)
                    is_recent = -5.0 <= age_minutes <= 120.0
                except ValueError:
                    pass
            mentions_service = bool(
                incident.service and incident.service.lower() in message.lower()
            )
            anomalous = is_recent or mentions_service
            evidence.append(
                Evidence(
                    source=self.name,
                    kind=EvidenceKind.DEPLOYMENT,
                    summary=f"Recent commit {sha}: {message}",
                    detail=(
                        f"age_minutes={age_minutes}" if age_minutes is not None else None
                    ),
                    severity=Severity.HIGH if anomalous else Severity.INFO,
                    anomalous=anomalous,
                    raw={
                        "sha": sha,
                        "message": message,
                        "date": date_str,
                        "age_minutes": age_minutes,
                    },
                )
            )
        return evidence
