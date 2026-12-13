"""Optional Docker Compose integration verification for Phase 1 & Phase 3."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.skipif(
    os.getenv("AEGIS_RUN_DOCKER_TESTS") != "1",
    reason="Set AEGIS_RUN_DOCKER_TESTS=1 against a running Compose demo stack to verify in-container validation.",
)
def test_docker_demo_executes_pytest_and_playwright_and_persists():
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from ops.verification.docker_validation import verify_docker_demo

    summary = verify_docker_demo(
        base_url=os.getenv("AEGIS_DOCKER_BASE_URL", "http://127.0.0.1:8000"),
        api_key=os.getenv("AEGIS_DOCKER_API_KEY"),
        require_sql=os.getenv("AEGIS_DOCKER_REQUIRE_SQL", "1") == "1",
        check_compose_stores=os.getenv("AEGIS_DOCKER_CHECK_STORES", "1") == "1",
    )
    assert summary["pytest_passed"] >= 1
    assert summary["playwright_passed"] >= 1
    assert summary["execution_status"] == "executed"
