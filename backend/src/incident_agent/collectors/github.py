"""GitHub commits, code diffs, pull requests, and deployments collector."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

from ..models import Evidence, EvidenceKind, Incident, Severity
from .base import Collector

_CONFIG_FILE_RE = re.compile(
    r"(?i)(\.ya?ml|\.json|\.toml|\.ini|\.env|config|helm|values|k8s|deploy|terraform)"
)
_CONFIG_LINE_RE = re.compile(
    r"(?i)(pool_size|max_overflow|timeout|memory|limits|replicas|workers|SQLALCHEMY_|DB_|REDIS_|CACHE_)"
)


def infer_services_from_paths(paths: list[str], fallback: str | None = None) -> list[str]:
    """Infer impacted service names from changed file paths."""
    services: list[str] = []
    known = (
        "checkout-worker",
        "checkout",
        "payment-service",
        "payments",
        "edge-gateway",
        "gateway",
        "frontend",
        "billing",
        "orders",
        "auth",
        "api",
    )
    for p in paths:
        low = p.lower()
        for svc in known:
            if svc in low and svc not in services:
                services.append(svc)
    if not services and fallback:
        services.append(fallback)
    return services


def extract_config_changes(files: list[dict[str, Any]]) -> list[str]:
    """Extract config-related file or parameter changes from GitHub commit file patches."""
    changes: list[str] = []
    for f in files:
        filename = str(f.get("filename") or "")
        patch = str(f.get("patch") or "")
        is_cfg_file = bool(_CONFIG_FILE_RE.search(filename))
        for line in patch.splitlines():
            if not line or line.startswith(("+++", "---", "@@")):
                continue
            if line.startswith(("+", "-")) and (_CONFIG_LINE_RE.search(line) or is_cfg_file):
                changes.append(f"{filename}: {line[:120]}")
                if len(changes) >= 12:
                    return changes
        if is_cfg_file and not patch:
            changes.append(f"modified config file {filename}")
    return changes


def _parse_dt(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


class GitHubCollector(Collector):
    name = "github"

    def available(self) -> bool:
        return bool(self.settings.github_repo)

    def _mock(self, incident: Incident) -> list[Evidence]:
        now = incident.reference_time
        commit_created = (now - timedelta(minutes=18)).isoformat()
        commit_merged = (now - timedelta(minutes=11)).isoformat()
        deployed_at = (now - timedelta(minutes=8)).isoformat()
        svc = incident.service or "api"
        return [
            Evidence(
                source=self.name,
                kind=EvidenceKind.DEPLOYMENT,
                service=svc,
                summary="Deployment shipped 8 minutes ago (commit a1b2c3d).",
                detail=(
                    "PR #412 'tune DB connection pool' merged to main; "
                    "changed SQLALCHEMY_POOL_SIZE from 20 to 5."
                ),
                severity=Severity.HIGH,
                anomalous=True,
                raw={
                    "sha": "a1b2c3d",
                    "commit_sha": "a1b2c3d",
                    "deployment_id": "dep_412_prod",
                    "pr": 412,
                    "title": "tune DB connection pool",
                    "minutes_ago": 8,
                    "changed_files": [
                        f"services/{svc}/config.py",
                        f"k8s/{svc}/deployment.yaml",
                    ],
                    "code_diff": (
                        f"--- a/services/{svc}/config.py\n"
                        f"+++ b/services/{svc}/config.py\n"
                        "-SQLALCHEMY_POOL_SIZE = 20\n"
                        "+SQLALCHEMY_POOL_SIZE = 5\n"
                    ),
                    "config_changes": [
                        f"services/{svc}/config.py: -SQLALCHEMY_POOL_SIZE = 20",
                        f"services/{svc}/config.py: +SQLALCHEMY_POOL_SIZE = 5",
                    ],
                    "affected_services": [svc],
                    "commit_created_at": commit_created,
                    "commit_merged_at": commit_merged,
                    "deployed_at": deployed_at,
                },
                **self._source_time(deployed_at),
            ),
        ]

    def _safe_get_json(self, client: Any, url: str, params: dict[str, Any] | None = None) -> Any:
        try:
            resp = self._http_get(client, url, params=params)
            return resp.json()
        except Exception:  # noqa: BLE001 - optional enrichment endpoints degrade cleanly
            return None

    def _collect_live(self, incident: Incident) -> list[Evidence]:
        import httpx  # lazy

        repo = self.settings.github_repo
        api_base = self.settings.github_api_base.rstrip("/")
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "aegis-sre-agent",
        }
        if self.settings.github_token:
            headers["Authorization"] = f"Bearer {self.settings.github_token}"
        per_page = 15 if getattr(self, "_lookback_minutes", 15) > 15 else 5
        timeout = float(getattr(self.settings, "collector_timeout_seconds", 10.0))

        from .base import local_fixture_options

        with httpx.Client(**local_fixture_options(api_base), timeout=timeout, headers=headers) as client:
            resp = self._http_get(
                client,
                f"{api_base}/repos/{repo}/commits",
                params={
                    "per_page": per_page,
                    **({"until": self._incident_window(incident)[1].isoformat()} if incident.incident_timestamp else {}),
                },
            )
            commits = resp.json()
            if not isinstance(commits, list):
                commits = []

            deployments_raw = self._safe_get_json(
                client, f"{api_base}/repos/{repo}/deployments", params={"per_page": 10}
            )
            deployments_by_sha: dict[str, dict[str, Any]] = {}
            if isinstance(deployments_raw, list):
                for dep in deployments_raw:
                    if not isinstance(dep, dict):
                        continue
                    dep_sha = str(dep.get("sha") or "")
                    dep_id = dep.get("id")
                    if not dep_sha or dep_sha in deployments_by_sha:
                        continue
                    # Preserve full sha and short 7-char prefix lookup.
                    dep_info = {
                        "deployment_id": f"gh_dep_{dep_id}" if dep_id is not None else None,
                        "environment": dep.get("environment"),
                        "deployed_at": dep.get("deployed_at"),
                        "payload": dep.get("payload") or {},
                    }
                    if dep_id is not None:
                        statuses = self._safe_get_json(
                            client, f"{api_base}/repos/{repo}/deployments/{dep_id}/statuses"
                        )
                        if isinstance(statuses, list) and statuses:
                            success_st = next(
                                (s for s in statuses if isinstance(s, dict) and s.get("state") == "success"),
                                None,
                            )
                            if success_st and success_st.get("created_at"):
                                dep_info["deployed_at"] = success_st["created_at"]
                    deployments_by_sha[dep_sha] = dep_info
                    deployments_by_sha[dep_sha[:7]] = dep_info

            ref_time = incident.reference_time

            evidence: list[Evidence] = []
            for c in commits[:per_page]:
                if not isinstance(c, dict):
                    continue
                commit_obj = c.get("commit", {}) or {}
                message = (commit_obj.get("message") or "").split("\n", 1)[0]
                full_sha = str(c.get("sha") or "")
                sha = full_sha[:7]
                commit_created_str = (
                    (commit_obj.get("author") or {}).get("date")
                    or (commit_obj.get("committer") or {}).get("date")
                )

                # Fetch commit detail (changed files & diffs) if endpoint available.
                detail_obj = self._safe_get_json(
                    client, f"{api_base}/repos/{repo}/commits/{full_sha or sha}"
                )
                files_list = (
                    detail_obj.get("files", [])
                    if isinstance(detail_obj, dict) and isinstance(detail_obj.get("files"), list)
                    else []
                )
                changed_files = [
                    str(f.get("filename"))
                    for f in files_list
                    if isinstance(f, dict) and f.get("filename")
                ]
                patches = [
                    f"--- {f.get('filename')}\n{f.get('patch')}"
                    for f in files_list[:5]
                    if isinstance(f, dict) and f.get("patch")
                ]
                code_diff = "\n".join(patches)[:2000] if patches else None
                config_changes = extract_config_changes(files_list)

                # Fetch associated PR merge timestamp if endpoint available.
                pr_number = None
                commit_merged_str = None
                pulls_raw = self._safe_get_json(
                    client, f"{api_base}/repos/{repo}/commits/{full_sha or sha}/pulls"
                )
                if isinstance(pulls_raw, list) and pulls_raw:
                    pr0 = pulls_raw[0] if isinstance(pulls_raw[0], dict) else {}
                    pr_number = pr0.get("number")
                    commit_merged_str = pr0.get("merged_at")

                # Lookup explicit deployment record (never treat commit_created_at as deployed_at!).
                dep_match = deployments_by_sha.get(full_sha) or deployments_by_sha.get(sha)
                deployed_at_str = dep_match.get("deployed_at") if dep_match else None
                deployment_id = dep_match.get("deployment_id") if dep_match else None
                dep_payload = dep_match.get("payload", {}) if dep_match else {}
                explicit_services = []
                if isinstance(dep_payload, dict) and dep_payload.get("service"):
                    explicit_services.append(str(dep_payload["service"]))

                affected_services = explicit_services or infer_services_from_paths(
                    changed_files,
                    fallback=incident.service if (incident.service and incident.service.lower() in message.lower()) else None,
                )

                # Compute age from deployed_at if deployed, otherwise commit_created_at for display.
                deployed_dt = _parse_dt(deployed_at_str)
                created_dt = _parse_dt(commit_created_str)
                ts_for_age = deployed_dt or created_dt
                age_minutes = (
                    round((ref_time - ts_for_age).total_seconds() / 60.0, 1)
                    if ts_for_age is not None
                    else None
                )
                # Pre-onset deployment/recent window check: if deployed_at exists, require pre-onset (age >= 0);
                # if only commit timestamp exists (legacy mock tests), require recent window & not post-onset.
                is_recent_pre_onset = (
                    age_minutes is not None and 0.0 <= age_minutes <= 120.0
                )
                mentions_service = bool(
                    incident.service
                    and (
                        incident.service.lower() in message.lower()
                        or incident.service in affected_services
                    )
                )
                # Only mark anomalous here if within pre-onset window (or service match when no stale gap)
                anomalous = bool(
                    (deployed_dt is not None and is_recent_pre_onset and (mentions_service or not affected_services))
                    or (deployed_dt is None and is_recent_pre_onset and mentions_service)
                )

                svc = affected_services[0] if affected_services else incident.service
                detail_parts = []
                if age_minutes is not None:
                    detail_parts.append(f"age_minutes={age_minutes}")
                if deployment_id:
                    detail_parts.append(f"deployment_id={deployment_id}")
                if changed_files:
                    detail_parts.append(f"files={', '.join(changed_files[:6])}")
                if config_changes:
                    detail_parts.append(f"config_changes={'; '.join(config_changes[:3])}")

                evidence.append(
                    Evidence(
                        source=self.name,
                        kind=EvidenceKind.DEPLOYMENT,
                        service=svc,
                        summary=f"Commit {sha}: {message}",
                        detail=" | ".join(detail_parts) if detail_parts else None,
                        severity=Severity.HIGH if anomalous else Severity.INFO,
                        anomalous=anomalous,
                        raw={
                            "sha": sha,
                            "commit_sha": full_sha or sha,
                            "deployment_id": deployment_id,
                            "pr": pr_number,
                            "message": message,
                            "date": commit_created_str,
                            "commit_created_at": commit_created_str,
                            "commit_merged_at": commit_merged_str,
                            "deployed_at": deployed_at_str,
                            "age_minutes": age_minutes,
                            "changed_files": changed_files,
                            "code_diff": code_diff,
                            "config_changes": config_changes,
                            "affected_services": affected_services,
                        },
                        **self._source_time(deployed_at_str or commit_created_str),
                    )
                )
        return evidence
