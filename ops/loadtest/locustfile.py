"""Locust load test scenarios for AEGIS horizontal and background-worker scalability.

Exercises:
    1. Concurrent synchronous incident creation (`POST /investigate`)
    2. Asynchronous Redis job submission + worker completion polling
       (`POST /investigate/async` -> `GET /jobs/{job_id}`)
    3. Paginated incident history retrieval (`GET /reports`) & single report reads
    4. Idempotent duplicate submission handling (`Idempotency-Key`)
"""

from __future__ import annotations

import os
import random
import time
from itertools import count

from locust import HttpUser, between, events, task

_SERVICES = ["api", "payments", "checkout", "auth", "database"]
_SEVERITIES = ["critical", "high", "medium"]
_SEQ = count(1)

_AUTH_TOKEN = os.environ.get("AEGIS_API_TOKEN", "").strip()
_POLL_ASYNC = os.environ.get("AEGIS_LOADTEST_ASYNC_POLL", "true").lower() == "true"

_STATS = {
    "sync_created": 0,
    "async_queued": 0,
    "async_completed": 0,
    "async_failed": 0,
    "worker_latencies_ms": [],
    "idempotent_replays": 0,
    "created_report_ids": [],
}


def _headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if _AUTH_TOKEN:
        headers["Authorization"] = f"Bearer {_AUTH_TOKEN}"
    if extra:
        headers.update(extra)
    return headers


@events.quitting.add_listener
def _write_custom_summary(environment, **kwargs):
    latencies = sorted(_STATS["worker_latencies_ms"])
    avg_w = round(sum(latencies) / len(latencies), 2) if latencies else 0.0
    p95_idx = min(len(latencies) - 1, int(round(0.95 * (len(latencies) - 1)))) if latencies else 0
    p95_w = round(latencies[p95_idx], 2) if latencies else 0.0
    summary_path = os.environ.get("AEGIS_LOADTEST_META_JSON")
    if summary_path:
        import json
        from pathlib import Path

        Path(summary_path).parent.mkdir(parents=True, exist_ok=True)
        Path(summary_path).write_text(
            json.dumps(
                {
                    "sync_created": _STATS["sync_created"],
                    "async_queued": _STATS["async_queued"],
                    "async_completed": _STATS["async_completed"],
                    "async_failed": _STATS["async_failed"],
                    "worker_samples": len(latencies),
                    "worker_avg_ms": avg_w,
                    "worker_p95_ms": p95_w,
                    "idempotent_replays": _STATS["idempotent_replays"],
                    "sample_report_ids": _STATS["created_report_ids"][-20:],
                },
                indent=2,
            ),
            encoding="utf-8",
        )


class AegisScalabilityUser(HttpUser):
    wait_time = between(0.05, 0.25)

    def on_start(self) -> None:
        self._user_seq = next(_SEQ)
        self._local_reports: list[str] = []

    @task(3)
    def create_sync_incident(self) -> None:
        seq = next(_SEQ)
        service = random.choice(_SERVICES)
        payload = {
            "title": f"Loadtest latency spike #{seq} on {service}",
            "description": "P95 latency elevated and DB pool saturation detected.",
            "service": service,
            "severity": random.choice(_SEVERITIES),
        }
        with self.client.post(
            "/investigate",
            json=payload,
            headers=_headers(),
            name="POST /investigate",
            catch_response=True,
        ) as resp:
            if resp.status_code != 200:
                resp.failure(f"HTTP {resp.status_code}: {resp.text[:160]}")
                return
            data = resp.json()
            rid = data.get("id")
            if not rid:
                resp.failure("Missing report id")
                return
            _STATS["sync_created"] += 1
            if len(_STATS["created_report_ids"]) < 200:
                _STATS["created_report_ids"].append(rid)
            self._local_reports.append(rid)
            if len(self._local_reports) > 20:
                self._local_reports.pop(0)

    @task(2)
    def create_and_poll_async_job(self) -> None:
        seq = next(_SEQ)
        service = random.choice(_SERVICES)
        payload = {
            "title": f"Async worker incident #{seq} on {service}",
            "description": "Testing Redis background worker queue drain.",
            "service": service,
            "severity": "high",
        }
        submitted_at = time.perf_counter()
        with self.client.post(
            "/investigate/async",
            json=payload,
            headers=_headers(),
            name="POST /investigate/async",
            catch_response=True,
        ) as resp:
            if resp.status_code != 202:
                resp.failure(f"HTTP {resp.status_code}: {resp.text[:160]}")
                return
            job_id = resp.json().get("job_id")
            if not job_id:
                resp.failure("Missing job_id")
                return
            _STATS["async_queued"] += 1

        if not _POLL_ASYNC:
            return

        deadline = time.perf_counter() + 20.0
        while time.perf_counter() < deadline:
            with self.client.get(
                f"/jobs/{job_id}",
                headers=_headers(),
                name="GET /jobs/{id}",
                catch_response=True,
            ) as poll_resp:
                if poll_resp.status_code != 200:
                    poll_resp.failure(f"HTTP {poll_resp.status_code}")
                    return
                jdata = poll_resp.json()
                status = jdata.get("status")
                if status == "completed" and jdata.get("report_id"):
                    _STATS["async_completed"] += 1
                    _STATS["worker_latencies_ms"].append(
                        round((time.perf_counter() - submitted_at) * 1000, 2)
                    )
                    self._local_reports.append(jdata["report_id"])
                    return
                if status == "failed":
                    _STATS["async_failed"] += 1
                    poll_resp.failure(f"Job failed: {jdata.get('error')}")
                    return
            time.sleep(0.15)
        _STATS["async_failed"] += 1

    @task(3)
    def list_and_fetch_reports(self) -> None:
        self.client.get(
            "/reports?limit=20&offset=0",
            headers=_headers(),
            name="GET /reports",
        )
        rid = None
        if self._local_reports:
            rid = random.choice(self._local_reports)
        elif _STATS["created_report_ids"]:
            rid = random.choice(_STATS["created_report_ids"])
        if rid:
            with self.client.get(
                f"/reports/{rid}",
                headers=_headers(),
                name="GET /reports/{id}",
                catch_response=True,
            ) as resp:
                if resp.status_code != 200:
                    resp.failure(f"HTTP {resp.status_code}")

    @task(1)
    def duplicate_idempotency_check(self) -> None:
        shard = self._user_seq % 5
        key = f"loadtest-idem-{shard}"
        payload = {
            "title": f"Idempotent alert shard {shard}",
            "service": "payments",
            "severity": "high",
        }
        with self.client.post(
            "/investigate",
            json=payload,
            headers=_headers({"Idempotency-Key": key}),
            name="POST /investigate [idempotent]",
            catch_response=True,
        ) as resp:
            if resp.status_code != 200:
                resp.failure(f"HTTP {resp.status_code}: {resp.text[:160]}")
                return
            if resp.headers.get("X-Idempotency-Replay") == "true":
                _STATS["idempotent_replays"] += 1
