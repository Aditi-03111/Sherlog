"""Reproducible cloud-native fault-injection & 10-scenario evaluation harness.

Runs an ephemeral HTTP telemetry & Kubernetes API server on localhost so all
live collectors execute their real HTTP/SDK code paths with ``MOCK_MODE=false``
and zero silent mock substitution.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any
from urllib.parse import parse_qs, urlparse

from ..agent import run_investigation
from ..config import Settings, get_settings
from ..llm.base import MockProvider
from ..llm.gemini import GeminiProvider
from ..models import CollectorStatus, Incident, RemediationType, Report, Severity
from .payment_demo import DEGRADED_POOL_SIZE, HEALTHY_POOL_SIZE


@dataclass(frozen=True)
class FixtureDeployment:
    id: int
    sha: str
    service: str
    message: str
    changed_file: str
    patch: str
    offset_minutes: float


@dataclass(frozen=True)
class FaultScenario:
    name: str
    title: str
    description: str
    severity: Severity
    service: str
    namespace: str
    expected_actions: tuple[RemediationType, ...]
    prometheus_values: dict[str, str]
    alerts: list[dict[str, Any]]
    loki_lines: list[str]
    k8s_pods: list[dict[str, Any]]
    k8s_pod_logs: dict[str, str]
    k8s_events: list[dict[str, Any]]
    github_commit_msg: str
    jenkins_jobs: list[dict[str, Any]]
    github_affected_service: str | None = None
    github_changed_file: str | None = None
    github_patch: str | None = None
    deploy_offset_minutes: float = -8.0
    alert_offset_minutes: float | None = 0.0
    include_loki: bool = True
    include_jaeger: bool = True
    simulate_llm_error: str | None = None
    ground_truth_keywords: tuple[str, ...] = ()
    ground_truth_blamed_change: bool = True
    expect_abstention: bool = False
    expected_relevant_tests: tuple[str, ...] = ()
    extra_deployments: tuple[FixtureDeployment, ...] = ()
    db_operation: str = "SELECT orders"
    db_error_message: str | None = None
    is_demo: bool = False


def _build_scenarios() -> dict[str, FaultScenario]:
    now_iso = datetime.now(timezone.utc).isoformat()
    return {
        "oomkill-checkout": FaultScenario(
            name="oomkill-checkout",
            title="Checkout worker pods entering CrashLoopBackOff with OOMKilled",
            description=(
                "Kubernetes terminated checkout-worker containers with exit code 137 "
                "under load spike."
            ),
            severity=Severity.CRITICAL,
            service="checkout-worker",
            namespace="payments",
            expected_actions=(RemediationType.SCALE, RemediationType.ROLLBACK),
            prometheus_values={
                "latency_p99_seconds": "0.42",
                "error_rate_5xx": "0.31",
                "cpu_usage": "0.68",
                "memory_working_set_mb": "994.5",
            },
            alerts=[
                {
                    "labels": {
                        "alertname": "KubePodCrashLooping",
                        "severity": "critical",
                        "service": "checkout-worker",
                        "namespace": "payments",
                    },
                    "annotations": {
                        "summary": "Pod checkout-worker-6d9f OOMKilled 5 times in 10m",
                    },
                    "status": {"state": "active"},
                    "startsAt": now_iso,
                }
            ],
            loki_lines=[
                "MemoryError: unable to allocate 512 MiB for batch checkout cache",
                "Process killed by cgroup OOM killer (exit code 137)",
            ],
            k8s_pods=[
                {
                    "metadata": {
                        "name": "checkout-worker-6d9f",
                        "namespace": "payments",
                        "labels": {"app": "checkout-worker"},
                    },
                    "status": {
                        "phase": "Running",
                        "containerStatuses": [
                            {
                                "name": "worker",
                                "image": "ghcr.io/aegis-demo/checkout-worker:v1.4.2",
                                "imageID": "docker-pullable://checkout-worker@sha256:abc123",
                                "ready": False,
                                "started": False,
                                "restartCount": 5,
                                "state": {
                                    "waiting": {
                                        "reason": "CrashLoopBackOff",
                                        "message": "back-off 40s restarting failed container",
                                    }
                                },
                                "lastState": {
                                    "terminated": {
                                        "reason": "OOMKilled",
                                        "exitCode": 137,
                                    }
                                },
                            }
                        ],
                    },
                }
            ],
            k8s_pod_logs={
                "checkout-worker-6d9f": (
                    "2026-12-02T01:40:01Z INFO warming checkout cache\n"
                    "2026-12-02T01:40:04Z ERROR MemoryError allocating batch buffer\n"
                    "Killed\n"
                )
            },
            k8s_events=[
                {
                    "metadata": {"name": "checkout-worker-6d9f.1", "namespace": "payments"},
                    "type": "Warning",
                    "reason": "OOMKilling",
                    "message": "Memory cgroup out of memory: Killed process 412 (python)",
                    "count": 5,
                    "involvedObject": {"name": "checkout-worker-6d9f"},
                }
            ],
            github_commit_msg="checkout-worker: increase in-memory batch cache",
            github_affected_service="checkout-worker",
            github_changed_file="services/checkout-worker/cache.py",
            github_patch="@@ -1,2 +1,2 @@\n-CACHE_MB = 128\n+CACHE_MB = 512\n",
            jenkins_jobs=[
                {"name": "payments-deploy", "lastBuild": {"number": 412, "result": "SUCCESS"}}
            ],
            ground_truth_keywords=("oom", "memory", "137", "cache"),
            ground_truth_blamed_change=True,
            expected_relevant_tests=(
                "backend/tests/test_collectors.py",
                "backend/tests/test_fault_injection.py",
                "backend/tests/test_agent.py",
            ),
        ),
        "db-pool-latency": FaultScenario(
            name="db-pool-latency",
            title="Production API latency increased to 6.4 seconds",
            description="Checkout requests timing out waiting for database pool connections.",
            severity=Severity.CRITICAL,
            service="api",
            namespace="production",
            expected_actions=(RemediationType.ROLLBACK, RemediationType.CONFIG_CHANGE),
            prometheus_values={
                "latency_p99_seconds": "6.4",
                "error_rate_5xx": "0.28",
                "cpu_usage": "0.31",
                "memory_working_set_mb": "412.0",
            },
            alerts=[
                {
                    "labels": {
                        "alertname": "HighLatency",
                        "severity": "critical",
                        "service": "api",
                        "namespace": "production",
                    },
                    "annotations": {
                        "summary": "p99 request latency 6.4s exceeds 1s SLO",
                    },
                    "status": {"state": "active"},
                    "startsAt": now_iso,
                }
            ],
            loki_lines=[
                "psycopg2.OperationalError: connection timed out after 5000ms",
                "QueuePool limit of size 5 overflow 10 reached, connection timed out",
            ],
            k8s_pods=[
                {
                    "metadata": {
                        "name": "api-5b8d9",
                        "namespace": "production",
                        "labels": {"app": "api"},
                    },
                    "status": {
                        "phase": "Running",
                        "containerStatuses": [
                            {
                                "name": "api",
                                "image": "ghcr.io/aegis-demo/api:v2.1.0",
                                "imageID": "docker-pullable://api@sha256:def456",
                                "ready": False,
                                "started": True,
                                "restartCount": 0,
                                "state": {"running": {"startedAt": "2026-12-02T01:30:00Z"}},
                                "lastState": {},
                            }
                        ],
                    },
                }
            ],
            k8s_pod_logs={},
            k8s_events=[
                {
                    "metadata": {"name": "api-5b8d9.1", "namespace": "production"},
                    "type": "Warning",
                    "reason": "Unhealthy",
                    "message": "Readiness probe failed: context deadline exceeded",
                    "count": 4,
                    "involvedObject": {"name": "api-5b8d9"},
                }
            ],
            github_commit_msg="api: reduce SQLALCHEMY_POOL_SIZE from 20 to 5",
            github_affected_service="api",
            github_changed_file="services/api/config.py",
            github_patch="@@ -1,3 +1,3 @@\n-SQLALCHEMY_POOL_SIZE = 20\n+SQLALCHEMY_POOL_SIZE = 5\n",
            jenkins_jobs=[
                {"name": "api-release", "lastBuild": {"number": 338, "result": "SUCCESS"}}
            ],
            ground_truth_keywords=("pool", "database", "deployment", "regression"),
            ground_truth_blamed_change=True,
            expected_relevant_tests=(
                "backend/tests/test_store.py",
                "backend/tests/test_api.py",
                "backend/tests/test_fault_injection.py",
            ),
        ),
        "payment-latency-regression": FaultScenario(
            name="payment-latency-regression",
            title="Payment-service p99 latency regression impacting checkout",
            description="Checkout calls to payment-service stalled on SQL pool timeouts after release.",
            severity=Severity.CRITICAL,
            service="payment-service",
            namespace="payments",
            expected_actions=(RemediationType.ROLLBACK, RemediationType.CONFIG_CHANGE),
            prometheus_values={
                "latency_p99_seconds": "4.9",
                "error_rate_5xx": "0.19",
                "cpu_usage": "0.42",
                "memory_working_set_mb": "512.0",
            },
            alerts=[
                {
                    "labels": {
                        "alertname": "PaymentLatencySLO",
                        "severity": "critical",
                        "service": "payment-service",
                        "namespace": "payments",
                    },
                    "annotations": {"summary": "payment-service p99 latency 4.9s > 1s"},
                    "status": {"state": "active"},
                    "startsAt": now_iso,
                }
            ],
            loki_lines=[
                "ERROR payment-service timeout waiting for database connection pool",
                "ERROR SQLAlchemy TimeoutError: QueuePool limit of size 3 reached",
            ],
            k8s_pods=[
                {
                    "metadata": {
                        "name": "payment-service-8a1c",
                        "namespace": "payments",
                        "labels": {"app": "payment-service"},
                    },
                    "status": {"phase": "Running", "containerStatuses": []},
                }
            ],
            k8s_pod_logs={},
            k8s_events=[],
            github_commit_msg="payment-service: tighten DB pool_size to 3",
            github_affected_service="payment-service",
            github_changed_file="services/payments/config.py",
            github_patch="@@ -1,2 +1,2 @@\n-SQLALCHEMY_POOL_SIZE = 15\n+SQLALCHEMY_POOL_SIZE = 3\n",
            jenkins_jobs=[{"name": "payments-ci", "lastBuild": {"number": 102, "result": "SUCCESS"}}],
            ground_truth_keywords=("deployment", "regression", "pool", "payment"),
            ground_truth_blamed_change=True,
            expected_relevant_tests=(
                "backend/tests/test_store.py",
                "backend/tests/test_api.py",
                "backend/tests/test_fault_injection.py",
            ),
        ),
        "payment-pool-exhaustion": FaultScenario(
            name="payment-pool-exhaustion",
            title="[DEMO DATA] E-commerce payment service DB pool exhaustion under high traffic",
            description=(
                "DEMO DATA: High-traffic payment failures caused by reducing DB pool size "
                "from 100 to 10; includes an unrelated frontend deploy to verify selectivity."
            ),
            severity=Severity.CRITICAL,
            service="payment-service",
            namespace="payments",
            expected_actions=(RemediationType.ROLLBACK, RemediationType.CONFIG_CHANGE),
            prometheus_values={
                "latency_p99_seconds": "6.8",
                "error_rate_5xx": "0.34",
                "cpu_usage": "0.45",
                "memory_working_set_mb": "512.0",
            },
            alerts=[
                {
                    "labels": {
                        "alertname": "PaymentPoolExhaustion",
                        "severity": "critical",
                        "service": "payment-service",
                        "namespace": "payments",
                    },
                    "annotations": {
                        "summary": "[DEMO DATA] payment-service p99 latency 6.8s and 34% 5xx during peak checkout",
                    },
                    "status": {"state": "active"},
                    "startsAt": now_iso,
                }
            ],
            loki_lines=[
                "[DEMO DATA] ERROR payment-service psycopg2.OperationalError: QueuePool limit of size 10 overflow 0 reached",
                "[DEMO DATA] ERROR payment-service downstream checkout timeout waiting for Postgres connection",
            ],
            k8s_pods=[
                {
                    "metadata": {
                        "name": "payment-service-7c9f",
                        "namespace": "payments",
                        "labels": {"app": "payment-service"},
                    },
                    "status": {
                        "phase": "Running",
                        "containerStatuses": [
                            {
                                "name": "payment-service",
                                "image": "ghcr.io/aegis-demo/payment-service:v4.1.8",
                                "imageID": "docker-pullable://payment-service@sha256:dec418",
                                "ready": True,
                                "started": True,
                                "restartCount": 0,
                                "state": {"running": {"startedAt": "2026-12-02T01:30:00Z"}},
                                "lastState": {},
                            }
                        ],
                    },
                }
            ],
            k8s_pod_logs={},
            k8s_events=[],
            github_commit_msg="payment-service: reduce DB_POOL_SIZE from 100 to 10",
            github_affected_service="payment-service",
            github_changed_file="services/payment-service/config.py",
            github_patch=(
                "@@ -1,4 +1,4 @@\n"
                "-DB_POOL_SIZE = 100\n"
                "+DB_POOL_SIZE = 10\n"
                "-SQLALCHEMY_POOL_SIZE = 100\n"
                "+SQLALCHEMY_POOL_SIZE = 10\n"
            ),
            deploy_offset_minutes=-7.0,
            extra_deployments=(
                FixtureDeployment(
                    id=419, sha="f9e8d7c6b5a4", service="frontend",
                    message="frontend: adjust marketing banner spacing", changed_file="frontend/banner.css",
                    patch="@@ -1,2 +1,2 @@\n-.banner{margin:12px}\n+.banner{margin:16px}\n", offset_minutes=-3.0,
                ),
            ),
            jenkins_jobs=[{"name": "payments-ci", "lastBuild": {"number": 418, "result": "SUCCESS"}}],
            ground_truth_keywords=("deployment", "regression", "pool", "10"),
            ground_truth_blamed_change=True,
            expected_relevant_tests=(
                "backend/tests/test_store.py",
                "backend/tests/test_api.py",
                "backend/tests/test_fault_injection.py",
            ),
            is_demo=True,
        ),
        "faulty-deployment": FaultScenario(
            name="faulty-deployment",
            title="Faulty deployment triggered HTTP 503 storm on orders API",
            description="Orders service returning 503 after faulty config deployment.",
            severity=Severity.CRITICAL,
            service="orders",
            namespace="production",
            expected_actions=(RemediationType.ROLLBACK, RemediationType.CONFIG_CHANGE),
            prometheus_values={
                "latency_p99_seconds": "3.8",
                "error_rate_5xx": "0.62",
                "cpu_usage": "0.25",
                "memory_working_set_mb": "310.0",
            },
            alerts=[
                {
                    "labels": {
                        "alertname": "Orders5xxSpike",
                        "severity": "critical",
                        "service": "orders",
                        "namespace": "production",
                    },
                    "annotations": {"summary": "orders 5xx rate 62%"},
                    "status": {"state": "active"},
                    "startsAt": now_iso,
                }
            ],
            loki_lines=[
                "ERROR orders.http request timeout to primary database pool",
                "ERROR orders failed startup config check DB_TIMEOUT=50ms",
            ],
            k8s_pods=[],
            k8s_pod_logs={},
            k8s_events=[],
            github_commit_msg="orders: set DB_TIMEOUT=50ms in production config",
            github_affected_service="orders",
            github_changed_file="services/orders/config.yaml",
            github_patch="@@ -1,2 +1,2 @@\n-DB_TIMEOUT: 5000ms\n+DB_TIMEOUT: 50ms\n",
            jenkins_jobs=[{"name": "orders-deploy", "lastBuild": {"number": 89, "result": "FAILURE"}}],
            ground_truth_keywords=("deployment", "regression", "config", "pipeline"),
            ground_truth_blamed_change=True,
            expected_relevant_tests=("backend/tests/test_collectors.py", "backend/tests/test_agent.py"),
        ),
        "innocent-frontend-deploy": FaultScenario(
            name="innocent-frontend-deploy",
            title="Payments database pool saturation with unrelated frontend deploy",
            description="Payments DB timeouts occurred 4 minutes after a harmless frontend CSS deploy.",
            severity=Severity.HIGH,
            service="payments",
            namespace="production",
            expected_actions=(
                RemediationType.INVESTIGATE,
                RemediationType.CONFIG_CHANGE,
                RemediationType.SCALE,
            ),
            prometheus_values={
                "latency_p99_seconds": "5.1",
                "error_rate_5xx": "0.22",
                "cpu_usage": "0.40",
                "memory_working_set_mb": "480.0",
            },
            alerts=[
                {
                    "labels": {
                        "alertname": "PaymentsDBSaturation",
                        "severity": "critical",
                        "service": "payments",
                        "namespace": "production",
                    },
                    "annotations": {"summary": "payments DB pool exhausted"},
                    "status": {"state": "active"},
                    "startsAt": now_iso,
                }
            ],
            loki_lines=[
                "ERROR payments.db psycopg2.OperationalError: connection pool exhausted",
            ],
            k8s_pods=[],
            k8s_pod_logs={},
            k8s_events=[],
            github_commit_msg="frontend: adjust header spacing in styles.css",
            github_affected_service="frontend",
            github_changed_file="frontend/styles.css",
            github_patch="@@ -1,2 +1,2 @@\n-.hdr{gap:8px}\n+.hdr{gap:10px}\n",
            deploy_offset_minutes=-4.0,
            jenkins_jobs=[{"name": "frontend-ui", "lastBuild": {"number": 51, "result": "SUCCESS"}}],
            ground_truth_keywords=("database", "pool", "saturation"),
            ground_truth_blamed_change=False,
            expected_relevant_tests=("backend/tests/test_store.py",),
        ),
        "post-onset-deployment": FaultScenario(
            name="post-onset-deployment",
            title="API DB timeout incident with deployment occurring after onset",
            description="A deployment landed 6 minutes AFTER incident onset; must not be blamed.",
            severity=Severity.HIGH,
            service="api",
            namespace="production",
            expected_actions=(
                RemediationType.INVESTIGATE,
                RemediationType.CONFIG_CHANGE,
                RemediationType.SCALE,
            ),
            prometheus_values={
                "latency_p99_seconds": "4.4",
                "error_rate_5xx": "0.18",
                "cpu_usage": "0.35",
                "memory_working_set_mb": "400.0",
            },
            alerts=[
                {
                    "labels": {
                        "alertname": "ApiLatency",
                        "severity": "critical",
                        "service": "api",
                        "namespace": "production",
                    },
                    "annotations": {"summary": "api latency elevated prior to post-onset hotfix"},
                    "status": {"state": "active"},
                    "startsAt": (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat(),
                }
            ],
            loki_lines=[
                "ERROR api.db connection pool saturated",
            ],
            k8s_pods=[],
            k8s_pod_logs={},
            k8s_events=[],
            github_commit_msg="api: post-onset diagnostic logging tweak",
            github_affected_service="api",
            github_changed_file="services/api/logging.py",
            github_patch="@@ -1,2 +1,2 @@\n-LOG_LEVEL='INFO'\n+LOG_LEVEL='DEBUG'\n",
            deploy_offset_minutes=6.0,
            alert_offset_minutes=-2.0,
            jenkins_jobs=[{"name": "api-hotfix", "lastBuild": {"number": 339, "result": "SUCCESS"}}],
            ground_truth_keywords=("database", "pool"),
            ground_truth_blamed_change=False,
            expected_relevant_tests=("backend/tests/test_store.py", "backend/tests/test_api.py"),
        ),
        "missing-logs": FaultScenario(
            name="missing-logs",
            title="API latency spike with Loki log backend unavailable",
            description="Loki is unconfigured in LIVE mode while Prometheus and traces remain online.",
            severity=Severity.HIGH,
            service="api",
            namespace="production",
            expected_actions=(RemediationType.ROLLBACK, RemediationType.INVESTIGATE),
            prometheus_values={
                "latency_p99_seconds": "5.8",
                "error_rate_5xx": "0.25",
                "cpu_usage": "0.30",
                "memory_working_set_mb": "390.0",
            },
            alerts=[],
            loki_lines=[],
            k8s_pods=[],
            k8s_pod_logs={},
            k8s_events=[],
            github_commit_msg="api: pool size config change",
            github_affected_service="api",
            github_changed_file="services/api/config.py",
            github_patch="@@ -1,2 +1,2 @@\n-SQLALCHEMY_POOL_SIZE = 20\n+SQLALCHEMY_POOL_SIZE = 5\n",
            include_loki=False,
            jenkins_jobs=[],
            ground_truth_keywords=("deployment", "latency", "regression"),
            ground_truth_blamed_change=True,
            expected_relevant_tests=("backend/tests/test_store.py", "backend/tests/test_api.py"),
        ),
        "missing-traces": FaultScenario(
            name="missing-traces",
            title="Checkout OOMKilled with Jaeger tracing backend unavailable",
            description="Jaeger is unconfigured; Aegis must never fabricate trace spans.",
            severity=Severity.CRITICAL,
            service="checkout-worker",
            namespace="payments",
            expected_actions=(RemediationType.SCALE, RemediationType.ROLLBACK),
            prometheus_values={
                "latency_p99_seconds": "0.5",
                "error_rate_5xx": "0.30",
                "cpu_usage": "0.60",
                "memory_working_set_mb": "980.0",
            },
            alerts=[],
            loki_lines=["MemoryError: OOM killer terminated worker (exit 137)"],
            k8s_pods=[],
            k8s_pod_logs={},
            k8s_events=[],
            github_commit_msg="checkout-worker: cache update",
            github_affected_service="checkout-worker",
            github_changed_file="services/checkout-worker/cache.py",
            include_jaeger=False,
            jenkins_jobs=[],
            ground_truth_keywords=("oom", "memory", "deployment", "regression"),
            ground_truth_blamed_change=True,
            expected_relevant_tests=("backend/tests/test_collectors.py", "backend/tests/test_fault_injection.py"),
        ),
        "gemini-timeout": FaultScenario(
            name="gemini-timeout",
            title="Production API timeout while Gemini reasoning times out",
            description="Gemini API times out; Aegis must abstain and preserve partial telemetry.",
            severity=Severity.CRITICAL,
            service="api",
            namespace="production",
            expected_actions=(RemediationType.INVESTIGATE,),
            prometheus_values={
                "latency_p99_seconds": "7.1",
                "error_rate_5xx": "0.33",
                "cpu_usage": "0.35",
                "memory_working_set_mb": "410.0",
            },
            alerts=[],
            loki_lines=["psycopg2.OperationalError: connection timed out"],
            k8s_pods=[],
            k8s_pod_logs={},
            k8s_events=[],
            github_commit_msg="api: reduce pool size",
            github_affected_service="api",
            github_changed_file="services/api/config.py",
            simulate_llm_error="timeout",
            jenkins_jobs=[],
            ground_truth_keywords=("timeout", "failed", "investigate"),
            ground_truth_blamed_change=True,
            expect_abstention=True,
            expected_relevant_tests=("backend/tests/test_llm.py", "backend/tests/test_phase1_grounding.py"),
        ),
        "gemini-rate-limit": FaultScenario(
            name="gemini-rate-limit",
            title="Production checkout outage during Gemini 429 rate limiting",
            description="Gemini API returns 429 RESOURCE_EXHAUSTED; Aegis retries boundedly then abstains.",
            severity=Severity.CRITICAL,
            service="checkout",
            namespace="production",
            expected_actions=(RemediationType.INVESTIGATE,),
            prometheus_values={
                "latency_p99_seconds": "6.0",
                "error_rate_5xx": "0.27",
                "cpu_usage": "0.41",
                "memory_working_set_mb": "512.0",
            },
            alerts=[],
            loki_lines=["ERROR checkout pool timeout"],
            k8s_pods=[],
            k8s_pod_logs={},
            k8s_events=[],
            github_commit_msg="checkout: pool config change",
            github_affected_service="checkout",
            github_changed_file="services/checkout/db.py",
            simulate_llm_error="rate_limit",
            jenkins_jobs=[],
            ground_truth_keywords=("rate_limit", "429", "failed", "investigate"),
            ground_truth_blamed_change=True,
            expect_abstention=True,
            expected_relevant_tests=("backend/tests/test_llm.py", "backend/tests/test_phase1_grounding.py"),
        ),
    }


SCENARIOS: dict[str, FaultScenario] = _build_scenarios()


class FaultTelemetryServer:
    """Ephemeral localhost server exposing live Prom/Alertmanager/Loki/Jaeger/K8s/GitHub/Jenkins APIs."""

    def __init__(self, scenario: FaultScenario) -> None:
        self.scenario = scenario
        self._tmpdir: tempfile.TemporaryDirectory[str] | None = None
        self.kubeconfig_path: str = ""
        self.base_url: str = ""
        self._server: ThreadingHTTPServer | None = None
        self._thread: Thread | None = None

    def __enter__(self) -> "FaultTelemetryServer":
        scenario = self.scenario
        now_dt = datetime.now(timezone.utc)
        start_us = int((now_dt - timedelta(minutes=2)).timestamp() * 1_000_000)
        affected_svc = scenario.github_affected_service or scenario.service
        primary_deployment = FixtureDeployment(
            id=412,
            sha="a1b2c3d4e5f6",
            service=affected_svc,
            message=scenario.github_commit_msg,
            changed_file=scenario.github_changed_file or f"services/{affected_svc}/config.py",
            patch=scenario.github_patch or "@@ -1,2 +1,2 @@\n-CACHE_MB = 128\n+CACHE_MB = 512\n",
            offset_minutes=scenario.deploy_offset_minutes,
        )
        deployments = sorted(
            (primary_deployment, *scenario.extra_deployments),
            key=lambda deployment: deployment.offset_minutes,
            reverse=True,
        )
        by_sha = {deployment.sha: deployment for deployment in deployments}
        by_id = {str(deployment.id): deployment for deployment in deployments}

        def timestamp(deployment: FixtureDeployment, minutes_before: int = 0) -> str:
            return (now_dt + timedelta(minutes=deployment.offset_minutes - minutes_before)).isoformat()

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_json(self, code: int, payload: Any) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _send_text(self, code: int, text: str) -> None:
                body = text.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                path = parsed.path
                qs = parse_qs(parsed.query)

                if path == "/prometheus/api/v1/query":
                    promql = (qs.get("query") or [""])[0]
                    val = None
                    if "http_request_duration_seconds_bucket" in promql:
                        val = scenario.prometheus_values.get("latency_p99_seconds")
                    elif "http_requests_total" in promql:
                        val = scenario.prometheus_values.get("error_rate_5xx")
                    elif "process_cpu_seconds_total" in promql:
                        val = scenario.prometheus_values.get("cpu_usage")
                    elif "container_memory_working_set_bytes" in promql:
                        val = scenario.prometheus_values.get("memory_working_set_mb")
                    result = [{"value": [start_us / 1_000_000, val]}] if val is not None else []
                    self._send_json(200, {"status": "success", "data": {"result": result}})
                    return

                if path == "/alertmanager/api/v2/alerts":
                    alerts_payload = []
                    for alert in scenario.alerts:
                        item = dict(alert)
                        if scenario.alert_offset_minutes is not None:
                            item["startsAt"] = (
                                now_dt + timedelta(minutes=scenario.alert_offset_minutes)
                            ).isoformat()
                        alerts_payload.append(item)
                    self._send_json(200, alerts_payload)
                    return

                if path == "/loki/loki/api/v1/query_range":
                    values = [
                        [str(start_us * 1000 + i), line]
                        for i, line in enumerate(scenario.loki_lines)
                    ]
                    self._send_json(
                        200,
                        {"status": "success", "data": {"result": [{"values": values}] if values else []}},
                    )
                    return

                if path == "/jenkins/api/json":
                    jobs = [
                        {**job, "lastBuild": {"timestamp": int(now_dt.timestamp() * 1000), **job["lastBuild"]}}
                        if job.get("lastBuild") else job
                        for job in scenario.jenkins_jobs
                    ]
                    self._send_json(200, {"jobs": jobs})
                    return

                if path == "/jaeger/api/traces":
                    trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"
                    is_db = "pool" in scenario.name or "db" in scenario.name or "payment" in scenario.name
                    span_dur_us = 6_400_000 if is_db else 820_000
                    db_dur_us = 6_310_000 if is_db else 42_000
                    db_tags = [
                        {"key": "db.system", "value": "postgresql"},
                        {"key": "error", "value": is_db},
                    ]
                    if scenario.db_error_message:
                        db_tags.append({"key": "error.message", "value": scenario.db_error_message})
                    self._send_json(
                        200,
                        {
                            "data": [
                                {
                                    "traceID": trace_id,
                                    "processes": {
                                        "p1": {"serviceName": "edge-gateway"},
                                        "p2": {"serviceName": scenario.service},
                                        "p3": {"serviceName": "postgres"},
                                    },
                                    "spans": [
                                        {
                                            "traceID": trace_id,
                                            "spanID": "sp_edge_1",
                                            "operationName": "POST /checkout",
                                            "processID": "p1",
                                            "startTime": start_us,
                                            "duration": span_dur_us + 25_000,
                                            "tags": [{"key": "error", "value": True}],
                                            "references": [],
                                        },
                                        {
                                            "traceID": trace_id,
                                            "spanID": "sp_svc_2",
                                            "operationName": f"{scenario.service}.handle",
                                            "processID": "p2",
                                            "startTime": start_us + 5_000,
                                            "duration": span_dur_us,
                                            "tags": [{"key": "error", "value": True}],
                                            "references": [{"refType": "CHILD_OF", "spanID": "sp_edge_1"}],
                                        },
                                        {
                                            "traceID": trace_id,
                                            "spanID": "sp_db_3",
                                            "operationName": scenario.db_operation,
                                            "processID": "p3",
                                            "startTime": start_us + 15_000,
                                            "duration": db_dur_us,
                                            "tags": db_tags,
                                            "references": [{"refType": "CHILD_OF", "spanID": "sp_svc_2"}],
                                        },
                                    ],
                                }
                            ]
                        },
                    )
                    return

                if path.startswith("/github/repos/") and path.endswith("/commits"):
                    self._send_json(
                        200,
                        [
                            {
                                "sha": deployment.sha,
                                "commit": {
                                    "message": deployment.message,
                                    "author": {"date": timestamp(deployment, minutes_before=8)},
                                    "committer": {"date": timestamp(deployment, minutes_before=8)},
                                },
                            }
                            for deployment in deployments
                        ],
                    )
                    return

                if path.startswith("/github/repos/") and "/commits/" in path:
                    sha = path.split("/commits/", 1)[1].split("/", 1)[0]
                    deployment = by_sha.get(sha)
                    if deployment is None:
                        self._send_json(404, {"error": "unknown commit"})
                    elif path.endswith("/pulls"):
                        self._send_json(200, [{
                            "number": deployment.id,
                            "merged_at": timestamp(deployment, minutes_before=2),
                        }])
                    else:
                        self._send_json(200, {
                            "sha": deployment.sha,
                            "files": [{"filename": deployment.changed_file, "patch": deployment.patch}],
                        })
                    return

                if path.startswith("/github/repos/") and path.endswith("/deployments"):
                    self._send_json(
                        200,
                        [
                            {
                                "id": deployment.id,
                                "sha": deployment.sha,
                                "environment": scenario.namespace,
                                "created_at": timestamp(deployment),
                                "payload": {"service": deployment.service},
                            }
                            for deployment in deployments
                        ],
                    )
                    return

                if path.startswith("/github/repos/") and "/deployments/" in path and path.endswith("/statuses"):
                    deploy_id = path.split("/deployments/", 1)[1].split("/", 1)[0]
                    deployment = by_id.get(deploy_id)
                    if deployment is None:
                        self._send_json(404, {"error": "unknown deployment"})
                    else:
                        self._send_json(200, [{"state": "success", "created_at": timestamp(deployment)}])
                    return

                if path == f"/api/v1/namespaces/{scenario.namespace}/pods":
                    self._send_json(
                        200, {"apiVersion": "v1", "kind": "PodList", "items": scenario.k8s_pods}
                    )
                    return

                if path == f"/api/v1/namespaces/{scenario.namespace}/events":
                    self._send_json(
                        200,
                        {"apiVersion": "v1", "kind": "EventList", "items": scenario.k8s_events},
                    )
                    return

                if path.startswith(f"/api/v1/namespaces/{scenario.namespace}/pods/") and path.endswith(
                    "/log"
                ):
                    parts = path.split("/")
                    pod_name = parts[-2]
                    logs = scenario.k8s_pod_logs.get(pod_name, "")
                    self._send_text(200, logs)
                    return

                self._send_json(404, {"error": f"unhandled path: {path}"})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"

        self._thread = Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

        self._tmpdir = tempfile.TemporaryDirectory()
        kubeconfig_file = Path(self._tmpdir.name) / "kubeconfig.yaml"
        kubeconfig_file.write_text(
            "\n".join(
                [
                    "apiVersion: v1",
                    "kind: Config",
                    "clusters:",
                    "- name: fault-local",
                    "  cluster:",
                    f"    server: {self.base_url}",
                    "contexts:",
                    "- name: fault-ctx",
                    "  context:",
                    "    cluster: fault-local",
                    "    user: fault-user",
                    "current-context: fault-ctx",
                    "users:",
                    "- name: fault-user",
                    "  user:",
                    "    token: fault-test-token",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        self.kubeconfig_path = str(kubeconfig_file)
        return self

    def __exit__(self, *args: Any) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._tmpdir is not None:
            self._tmpdir.cleanup()

    def build_live_settings(self, base_settings: Settings | None = None) -> Settings:
        base = base_settings or get_settings()
        return Settings(
            mock_mode=False,
            llm_provider=base.llm_provider,
            llm_model=base.llm_model,
            gemini_api_key=base.gemini_api_key,
            openai_api_key=base.openai_api_key,
            anthropic_api_key=base.anthropic_api_key,
            prometheus_url=f"{self.base_url}/prometheus",
            alertmanager_url=f"{self.base_url}/alertmanager",
            loki_url=f"{self.base_url}/loki" if self.scenario.include_loki else None,
            jaeger_url=f"{self.base_url}/jaeger" if self.scenario.include_jaeger else None,
            kubeconfig=self.kubeconfig_path,
            k8s_namespace=self.scenario.namespace,
            github_token="fault-test-token",
            github_repo="Aditi-03111/Sherlog",
            github_api_base=f"{self.base_url}/github",
            jenkins_url=f"{self.base_url}/jenkins",
        )


@dataclass
class EvalResult:
    scenario: str
    mode: str
    provider: str
    provider_status: str
    provider_error: str | None
    duration_ms: int
    live_collectors: int
    total_collectors: int
    evidence_count: int
    anomalous_count: int
    valid_citations: int
    unverified_citations: int
    citation_precision: float
    recommended_action: str
    expected_actions: list[str]
    action_matched: bool
    human_gate_preserved: bool
    report: Report


class _SimulatedFaultyGemini(GeminiProvider):
    """Simulates deterministic Gemini timeout or 429 rate-limit failure for reproducible eval."""

    def __init__(self, error_kind: str) -> None:
        super().__init__(
            api_key="AIzaSimulatedEvalKey12345678901234567",
            model="gemini-3.5-flash-lite",
            max_retries=1,
            retry_base_delay_s=0.0,
        )
        self._error_kind = error_kind

    def _client(self):
        kind = self._error_kind

        class _Models:
            def generate_content(self, **kwargs):
                if kind == "timeout":
                    raise TimeoutError("Deadline exceeded waiting for Gemini response (30000ms)")
                raise RuntimeError("429 RESOURCE_EXHAUSTED: Gemini API rate limit exceeded")

        from types import SimpleNamespace

        return SimpleNamespace(models=_Models())


def evaluate_scenario(
    scenario_name: str,
    settings: Settings | None = None,
    *,
    allow_heuristic_baseline: bool = False,
) -> EvalResult:
    """Inject a reproducible fault scenario and measure agent outcomes."""
    fresh_scenarios = _build_scenarios()
    if scenario_name not in fresh_scenarios:
        raise ValueError(f"Unknown scenario '{scenario_name}'. Available: {list(fresh_scenarios)}")
    return _evaluate_fixture(
        fresh_scenarios[scenario_name], settings or get_settings(),
        allow_heuristic_baseline=allow_heuristic_baseline,
    )


def evaluate_payment_challenge(settings: Settings) -> EvalResult:
    """Run the database-pool incident with a newer competing deployment."""
    scenario = replace(
        _build_scenarios()["db-pool-latency"],
        title="Checkout payments failing during a sale",
        description="High checkout traffic coincides with failed payments and downstream database connection timeouts.",
        github_commit_msg=f"api: reduce SQLALCHEMY_POOL_SIZE from {HEALTHY_POOL_SIZE} to {DEGRADED_POOL_SIZE}",
        github_patch=(
            f"@@ -1 +1 @@\n-SQLALCHEMY_POOL_SIZE = {HEALTHY_POOL_SIZE}\n"
            f"+SQLALCHEMY_POOL_SIZE = {DEGRADED_POOL_SIZE}\n"
        ),
        loki_lines=[
            f"QueuePool limit of size {DEGRADED_POOL_SIZE} reached: database connection timed out",
            "Checkout payment failed while acquiring a database connection; downstream request timed out",
        ],
        db_operation="db.pool.acquire",
        db_error_message="Timed out acquiring a database pool connection",
        extra_deployments=(
            FixtureDeployment(
                id=413,
                sha="b2c3d4e5f6a7",
                service="frontend",
                message="frontend: update sale banner copy",
                changed_file="services/frontend/sale-banner.html",
                patch="@@ -1 +1 @@\n-<p>Weekend deals</p>\n+<p>Flash sale</p>\n",
                offset_minutes=-3,
            ),
        ),
    )
    return _evaluate_fixture(scenario, settings)


def _evaluate_fixture(
    scenario: FaultScenario,
    settings: Settings,
    *,
    allow_heuristic_baseline: bool = False,
) -> EvalResult:
    with FaultTelemetryServer(scenario) as srv:
        live_settings = srv.build_live_settings(settings)
        if scenario.simulate_llm_error:
            live_settings = live_settings.model_copy(
                update={
                    "llm_provider": "gemini",
                    "gemini_api_key": "AIzaSimulatedEvalKey12345678901234567",
                }
            )
        elif allow_heuristic_baseline and live_settings.provider_issue() is not None:
            # Explicit offline deterministic baseline run: keeps MOCK_MODE=false for
            # all live collectors while explicitly using MockProvider for reasoning.
            live_settings = live_settings.model_copy(update={"llm_provider": "mock"})

        incident = Incident(
            title=scenario.title,
            description=scenario.description,
            severity=scenario.severity,
            service=scenario.service,
            namespace=scenario.namespace,
            labels={"demo": "true", "scenario": scenario.name} if scenario.is_demo else {},
        )

        if scenario.simulate_llm_error:
            import incident_agent.agent.graph as graph_mod

            orig_build = graph_mod.build_llm
            graph_mod.build_llm = lambda s: _SimulatedFaultyGemini(scenario.simulate_llm_error)  # type: ignore[arg-type]
            try:
                report = run_investigation(incident, settings=live_settings, use_langgraph=True)
            finally:
                graph_mod.build_llm = orig_build
        else:
            report = run_investigation(incident, settings=live_settings, use_langgraph=True)

    report.data_origin = "demo"
    report.is_demo = True
    live_count = sum(1 for c in report.collector_statuses if c.status == CollectorStatus.LIVE)
    valid_cites = len(report.root_cause.evidence_refs)
    unverified_cites = len(report.root_cause.unverified_refs)
    total_cites = valid_cites + unverified_cites
    citation_precision = round(valid_cites / total_cites, 4) if total_cites else 0.0

    return EvalResult(
        scenario=scenario.name,
        mode=report.mode,
        provider=report.provider,
        provider_status=report.provider_status,
        provider_error=report.provider_error,
        duration_ms=report.duration_ms or 0,
        live_collectors=live_count,
        total_collectors=len(report.collector_statuses),
        evidence_count=len(report.evidence),
        anomalous_count=sum(1 for e in report.evidence if e.anomalous),
        valid_citations=valid_cites,
        unverified_citations=unverified_cites,
        citation_precision=citation_precision,
        recommended_action=report.root_cause.recommended_action.value,
        expected_actions=[a.value for a in scenario.expected_actions],
        action_matched=report.root_cause.recommended_action in scenario.expected_actions,
        human_gate_preserved=report.approved is False,
        report=report,
    )


def trigger_docker_oom_repro() -> dict[str, Any]:
    """Run a real 32 MiB memory-capped container that triggers exit code 137 (OOM)."""
    proc = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--memory=32m",
            "--memory-swap=32m",
            "python:3.14-slim",
            "python",
            "-c",
            "buf = bytearray(256 * 1024 * 1024)",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return {
        "exit_code": proc.returncode,
        "oom_reproduced": proc.returncode == 137,
        "stderr": proc.stderr.strip(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="aegis-eval")
    parser.add_argument(
        "--scenario",
        default="oomkill-checkout",
        choices=[*SCENARIOS.keys(), "all"],
    )
    parser.add_argument(
        "--allow-heuristic-baseline",
        action="store_true",
        help="Run live collectors with offline MockProvider when no Gemini key is configured.",
    )
    parser.add_argument(
        "--provider",
        choices=["gemini", "mock"],
        default=None,
        help="Explicitly override LLM provider for evaluation.",
    )
    parser.add_argument(
        "--benchmark",
        action="store_true",
        help="Run full 10-scenario comparison against Naive Single-Prompt LLM Triage.",
    )
    parser.add_argument(
        "--docker-oom",
        action="store_true",
        help="Also reproduce a real Docker container OOMKill (exit code 137).",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON metrics.")
    args = parser.parse_args(argv)

    settings = get_settings()
    if args.provider:
        settings = settings.model_copy(update={"llm_provider": args.provider})
    if not args.allow_heuristic_baseline and settings.provider_issue() is not None:
        print(
            f"ERROR: {settings.provider_issue()} "
            "Set GEMINI_API_KEY in .env or pass --allow-heuristic-baseline.",
            file=sys.stderr,
        )
        return 2

    if args.benchmark:
        from .benchmark import run_benchmark_comparison

        bench = run_benchmark_comparison(
            settings=settings,
            allow_heuristic_baseline=args.allow_heuristic_baseline or settings.llm_provider == "mock",
        )
        if args.json:
            print(json.dumps(asdict(bench), indent=2))
            return 0
        print("=== AEGIS vs Naive Single-Prompt Baseline (10 Scenarios) ===")
        for label, agg in (("AEGIS", bench.aegis_summary), ("Baseline (Naive)", bench.baseline_summary)):
            print(f"\n[{label}]")
            for k, v in agg.items():
                print(f"  {k}: {v}")
        return 0

    names = list(SCENARIOS.keys()) if args.scenario == "all" else [args.scenario]
    results = [
        evaluate_scenario(
            name,
            settings=settings,
            allow_heuristic_baseline=args.allow_heuristic_baseline,
        )
        for name in names
    ]

    docker_result = trigger_docker_oom_repro() if args.docker_oom else None

    if args.json:
        payload = {
            "results": [
                {k: v for k, v in asdict(r).items() if k != "report"} for r in results
            ],
            "docker_oom": docker_result,
        }
        print(json.dumps(payload, indent=2))
        return 0

    for r in results:
        print(f"\n=== Scenario: {r.scenario} ===")
        print(f"  Mode / Provider  : {r.mode} / {r.provider} ({r.provider_status})")
        if r.provider_error:
            print(f"  Provider Error   : {r.provider_error}")
        print(f"  Duration         : {r.duration_ms} ms")
        print(f"  Live Collectors  : {r.live_collectors}/{r.total_collectors}")
        print(f"  Evidence         : {r.evidence_count} total ({r.anomalous_count} anomalous)")
        print(
            f"  Citations        : {r.valid_citations} valid, {r.unverified_citations} unverified "
            f"(precision={r.citation_precision:.0%})"
        )
        print(
            f"  Action           : {r.recommended_action} "
            f"(expected={r.expected_actions}, matched={r.action_matched})"
        )
        print(f"  Human Gate       : approved={not r.human_gate_preserved} (preserved={r.human_gate_preserved})")

    if docker_result is not None:
        print(f"\n=== Docker OOM Repro: exit_code={docker_result['exit_code']} ===")

    _ = MockProvider
    return 0


if __name__ == "__main__":
    sys.exit(main())
