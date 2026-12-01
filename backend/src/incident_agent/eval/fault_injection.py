"""Reproducible cloud-native fault-injection & evaluation harness.

Runs an ephemeral HTTP telemetry & Kubernetes API server on localhost so ALL
six live collectors execute their real HTTP/SDK code paths with ``MOCK_MODE=false``
and zero silent mock substitution.

Usage:
    python -m incident_agent.eval.fault_injection --scenario oomkill-checkout --allow-heuristic-baseline
    python -m incident_agent.eval.fault_injection --scenario all --allow-heuristic-baseline --json
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any
from urllib.parse import parse_qs, urlparse

from ..agent import run_investigation
from ..config import Settings, get_settings
from ..llm.base import MockProvider
from ..models import CollectorStatus, Incident, RemediationType, Report, Severity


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


def _build_scenarios() -> dict[str, FaultScenario]:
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
                    "startsAt": datetime.now(timezone.utc).isoformat(),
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
                                "image": "ghcr.io/veronica-org/checkout-worker:v1.4.2",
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
            jenkins_jobs=[
                {"name": "payments-deploy", "lastBuild": {"number": 412, "result": "SUCCESS"}}
            ],
        ),
        "db-pool-latency": FaultScenario(
            name="db-pool-latency",
            title="Production API latency increased to 6.4 seconds",
            description="Checkout requests timing out waiting for database pool connections.",
            severity=Severity.CRITICAL,
            service="api",
            namespace="production",
            expected_actions=(RemediationType.ROLLBACK,),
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
                    "startsAt": datetime.now(timezone.utc).isoformat(),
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
                                "image": "ghcr.io/veronica-org/api:v2.1.0",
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
            jenkins_jobs=[
                {"name": "api-release", "lastBuild": {"number": 338, "result": "SUCCESS"}}
            ],
        ),
    }


SCENARIOS: dict[str, FaultScenario] = _build_scenarios()


class FaultTelemetryServer:
    """Ephemeral localhost server exposing live Prom/Alertmanager/Loki/K8s/GitHub/Jenkins APIs."""

    def __init__(self, scenario: FaultScenario) -> None:
        self.scenario = scenario
        self._tmpdir: tempfile.TemporaryDirectory[str] | None = None
        self.kubeconfig_path: str = ""
        self.base_url: str = ""
        self._server: ThreadingHTTPServer | None = None
        self._thread: Thread | None = None

    def __enter__(self) -> "FaultTelemetryServer":
        scenario = self.scenario
        commit_ts = (datetime.now(timezone.utc) - timedelta(minutes=8)).isoformat()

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
                    result = [{"value": [1733090000, val]}] if val is not None else []
                    self._send_json(200, {"status": "success", "data": {"result": result}})
                    return

                if path == "/alertmanager/api/v2/alerts":
                    self._send_json(200, scenario.alerts)
                    return

                if path == "/loki/loki/api/v1/query_range":
                    values = [
                        [str(1733090000000000000 + i), line]
                        for i, line in enumerate(scenario.loki_lines)
                    ]
                    self._send_json(
                        200,
                        {"status": "success", "data": {"result": [{"values": values}]}},
                    )
                    return

                if path == "/jenkins/api/json":
                    self._send_json(200, {"jobs": scenario.jenkins_jobs})
                    return

                if path.startswith("/github/repos/") and path.endswith("/commits"):
                    self._send_json(
                        200,
                        [
                            {
                                "sha": "a1b2c3d4e5f6",
                                "commit": {
                                    "message": scenario.github_commit_msg,
                                    "committer": {"date": commit_ts},
                                },
                            }
                        ],
                    )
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
            loki_url=f"{self.base_url}/loki",
            kubeconfig=self.kubeconfig_path,
            k8s_namespace=self.scenario.namespace,
            github_token="fault-test-token",
            github_repo="veronica-org/payments",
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


def evaluate_scenario(
    scenario_name: str,
    settings: Settings | None = None,
    *,
    allow_heuristic_baseline: bool = False,
) -> EvalResult:
    """Inject a reproducible fault scenario and measure agent outcomes."""
    if scenario_name not in SCENARIOS:
        raise ValueError(f"Unknown scenario '{scenario_name}'. Available: {list(SCENARIOS)}")

    scenario = SCENARIOS[scenario_name]
    base = settings or get_settings()

    with FaultTelemetryServer(scenario) as srv:
        live_settings = srv.build_live_settings(base)
        if allow_heuristic_baseline and live_settings.provider_issue() is not None:
            # Explicit offline heuristic baseline run: keeps MOCK_MODE=false for
            # all 6 live collectors while explicitly using MockProvider for reasoning.
            live_settings = live_settings.model_copy(update={"llm_provider": "mock"})

        incident = Incident(
            title=scenario.title,
            description=scenario.description,
            severity=scenario.severity,
            service=scenario.service,
            namespace=scenario.namespace,
        )
        report = run_investigation(incident, settings=live_settings, use_langgraph=True)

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
    parser = argparse.ArgumentParser(prog="veronica-eval")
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
        "--docker-oom",
        action="store_true",
        help="Also reproduce a real Docker container OOMKill (exit code 137).",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON metrics.")
    args = parser.parse_args(argv)

    settings = get_settings()
    if not args.allow_heuristic_baseline and settings.provider_issue() is not None:
        print(
            f"ERROR: {settings.provider_issue()} "
            "Set GEMINI_API_KEY in .env or pass --allow-heuristic-baseline.",
            file=sys.stderr,
        )
        return 2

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

    # Ensure MockProvider isn't unused if imported for typing/clarity
    _ = MockProvider
    return 0


if __name__ == "__main__":
    sys.exit(main())
