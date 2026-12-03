"""Test catalog mappings and JUnit execution history parser."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from ..models import CandidateTest, TestHistoryRecord


def default_test_catalog() -> list[CandidateTest]:
    """Return Aegis's inspectable test-to-file and test-to-service mapping catalog."""
    return [
        CandidateTest(
            test_id="backend/tests/test_collectors.py",
            runner="pytest",
            target="backend/tests/test_collectors.py",
            services=["api", "checkout", "checkout-worker", "payments", "postgres"],
            source_files=[
                "backend/src/incident_agent/collectors/prometheus.py",
                "backend/src/incident_agent/collectors/alertmanager.py",
                "backend/src/incident_agent/collectors/loki.py",
                "backend/src/incident_agent/collectors/jaeger.py",
                "backend/src/incident_agent/collectors/kubernetes.py",
                "backend/src/incident_agent/collectors/github.py",
                "backend/src/incident_agent/collectors/jenkins.py",
                "backend/src/incident_agent/collectors/base.py",
            ],
            tags=["collectors", "telemetry", "kubernetes", "prometheus", "loki", "jaeger"],
            estimated_duration_ms=4200.0,
        ),
        CandidateTest(
            test_id="backend/tests/test_agent.py",
            runner="pytest",
            target="backend/tests/test_agent.py",
            services=["api", "checkout", "checkout-worker", "payments"],
            source_files=[
                "backend/src/incident_agent/agent/graph.py",
                "backend/src/incident_agent/agent/planner.py",
                "backend/src/incident_agent/agent/state.py",
            ],
            tags=["agent", "langgraph", "orchestration", "recollection"],
            estimated_duration_ms=2600.0,
        ),
        CandidateTest(
            test_id="backend/tests/test_llm.py",
            runner="pytest",
            target="backend/tests/test_llm.py",
            services=["api", "llm", "gemini"],
            source_files=[
                "backend/src/incident_agent/llm/base.py",
                "backend/src/incident_agent/llm/gemini.py",
                "backend/src/incident_agent/llm/prompts.py",
                "backend/src/incident_agent/llm/heuristics.py",
            ],
            tags=["llm", "gemini", "citations", "heuristics"],
            estimated_duration_ms=450.0,
        ),
        CandidateTest(
            test_id="backend/tests/test_api.py",
            runner="pytest",
            target="backend/tests/test_api.py",
            services=["api", "edge-gateway", "checkout", "payments"],
            source_files=[
                "backend/src/incident_agent/api/__init__.py",
                "backend/src/incident_agent/main.py",
                "backend/src/incident_agent/config.py",
            ],
            tags=["api", "fastapi", "http", "auth", "approval"],
            estimated_duration_ms=16000.0,
        ),
        CandidateTest(
            test_id="backend/tests/test_store.py",
            runner="pytest",
            target="backend/tests/test_store.py",
            services=["postgres", "redis", "api", "checkout", "payment-service", "payments"],
            source_files=[
                "backend/src/incident_agent/store.py",
                "services/checkout/db.py",
                "services/api/config.py",
                "services/payments/config.py",
            ],
            tags=["store", "postgres", "redis", "pool", "database", "sqlalchemy"],
            estimated_duration_ms=350.0,
        ),
        CandidateTest(
            test_id="backend/tests/test_memory.py",
            runner="pytest",
            target="backend/tests/test_memory.py",
            services=["api", "postgres"],
            source_files=["backend/src/incident_agent/agent/memory.py"],
            tags=["memory", "similarity"],
            estimated_duration_ms=220.0,
        ),
        CandidateTest(
            test_id="backend/tests/test_reporting.py",
            runner="pytest",
            target="backend/tests/test_reporting.py",
            services=["api"],
            source_files=["backend/src/incident_agent/reporting.py"],
            tags=["reporting", "markdown"],
            estimated_duration_ms=180.0,
        ),
        CandidateTest(
            test_id="backend/tests/test_fault_injection.py",
            runner="pytest",
            target="backend/tests/test_fault_injection.py",
            services=["checkout", "checkout-worker", "api", "payments", "postgres"],
            source_files=[
                "backend/src/incident_agent/eval/fault_injection.py",
                "ops/observability/demo_service.py",
            ],
            tags=["fault-injection", "oomkill", "db-pool", "latency", "checkout"],
            estimated_duration_ms=15500.0,
        ),
        CandidateTest(
            test_id="backend/tests/test_phase1_grounding.py",
            runner="pytest",
            target="backend/tests/test_phase1_grounding.py",
            services=["api", "gemini", "postgres"],
            source_files=[
                "backend/src/incident_agent/security.py",
                "backend/src/incident_agent/llm/gemini.py",
                "backend/src/incident_agent/llm/prompts.py",
            ],
            tags=["security", "redaction", "auth", "gemini", "citations"],
            estimated_duration_ms=650.0,
        ),
        CandidateTest(
            test_id="backend/tests/test_phase2_change_and_traces.py",
            runner="pytest",
            target="backend/tests/test_phase2_change_and_traces.py",
            services=["api", "checkout", "payments", "edge-gateway", "jaeger"],
            source_files=[
                "backend/src/incident_agent/agent/correlation.py",
                "backend/src/incident_agent/collectors/jaeger.py",
                "backend/src/incident_agent/collectors/github.py",
                "backend/src/incident_agent/collectors/kubernetes.py",
            ],
            tags=["correlation", "traces", "jaeger", "deployment", "dependency"],
            estimated_duration_ms=800.0,
        ),
        CandidateTest(
            test_id="playwright::workbench-ui",
            runner="playwright",
            target="workbench_smoke",
            services=["frontend", "ui", "workbench", "edge-gateway"],
            source_files=[
                "frontend/index.html",
                "frontend/home.html",
                "frontend/app.js",
                "frontend/styles.css",
            ],
            tags=["playwright", "browser", "ui", "frontend"],
            estimated_duration_ms=3200.0,
        ),
    ]


def parse_junit_history(
    xml_path: str | Path,
    *,
    commit_sha: Optional[str] = None,
    changed_files: list[str] | None = None,
    affected_services: list[str] | None = None,
    timestamp: Optional[datetime] = None,
) -> list[TestHistoryRecord]:
    """Parse JUnit XML test outcomes into normalized ``TestHistoryRecord`` items."""
    path = Path(xml_path)
    tree = ET.parse(path)
    root = tree.getroot()
    ts = timestamp or datetime.now(timezone.utc)
    records: list[TestHistoryRecord] = []

    for tc in root.findall(".//testcase"):
        classname = tc.get("classname", "")
        name = tc.get("name", "")
        test_id = f"{classname}::{name}" if classname else name
        raw_time = tc.get("time")
        dur_ms = round(float(raw_time) * 1000.0, 2) if raw_time is not None else None

        if tc.find("failure") is not None:
            outcome = "failed"
        elif tc.find("error") is not None:
            outcome = "error"
        elif tc.find("skipped") is not None:
            outcome = "skipped"
        else:
            outcome = "passed"

        records.append(
            TestHistoryRecord(
                test_id=test_id,
                commit_sha=commit_sha,
                changed_files=list(changed_files or []),
                affected_services=list(affected_services or []),
                outcome=outcome,
                duration_ms=dur_ms,
                timestamp=ts,
            )
        )
    return records
