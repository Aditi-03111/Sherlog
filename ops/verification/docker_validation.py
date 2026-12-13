"""End-to-end Docker demo validation & persistence verifier.

Exercises against a running `aegis:demo` container:
1. `/health` check (and optional `storage_backend == "sql"` check for Compose Postgres).
2. `POST /eval/payment-demo` + `POST /reports/{id}/validate` (real pytest + checkout comparison).
3. Direct UI-service investigation (`service="workbench"`) + `POST /reports/{id}/validate`
   (`include_playwright=True`) verifying real Chromium Playwright `workbench_smoke` passes.
4. Strict backend approval/execution gating (`409` before validation, `200` after validation,
   idempotent duplicate execution).
5. Optional PostgreSQL + Redis persistence checks via `docker compose exec`.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import urllib.error
import urllib.request
from typing import Any


def _request(
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 90.0,
) -> tuple[int, dict[str, Any]]:
    req_headers = {"Content-Type": "application/json", **(headers or {})}
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except ValueError:
            body = {"detail": raw}
        return exc.code, body


def verify_docker_demo(
    base_url: str = "http://127.0.0.1:8000",
    *,
    api_key: str | None = None,
    require_sql: bool = False,
    check_compose_stores: bool = False,
) -> dict[str, Any]:
    headers = {"X-API-Key": api_key} if api_key else {}
    base = base_url.rstrip("/")

    st, health = _request("GET", f"{base}/health", headers=headers, timeout=15.0)
    assert st == 200, f"Unexpected /health status {st}: {health}"
    if require_sql:
        assert health.get("storage_backend") == "sql", f"Expected SQL backend, got {health}"

    # 1. Start Payment Demo challenge and verify unvalidated approval is blocked (409).
    st, demo_report = _request("POST", f"{base}/eval/payment-demo", headers=headers)
    assert st == 200, f"/eval/payment-demo failed ({st}): {demo_report}"
    rid = demo_report["id"]

    for gate_path in (f"/reports/{rid}/approval", f"/reports/{rid}/remediation/decision"):
        st_block, block_body = _request(
            "POST",
            f"{base}{gate_path}",
            {"approved": True, "approver": "docker-verifier", "acknowledge_validation_failure": True},
            headers=headers,
        )
        assert st_block == 409, f"Expected 409 on {gate_path} before validation, got {st_block}: {block_body}"

    # 2. Run real pytest fix validation inside Docker demo container.
    st, val = _request(
        "POST",
        f"{base}/reports/{rid}/validate",
        {"max_tests": 2, "include_playwright": False},
        headers=headers,
    )
    assert st == 200, f"/validate failed ({st}): {val}"
    assert val["status"] == "pass", f"Expected validation pass, got {val}"
    assert val["passed_count"] >= 1 and val["failed_count"] == 0 and val["incomplete_count"] == 0
    assert any(tc["runner"] == "pytest" and tc["status"] == "passed" for tc in val["test_results"])

    # 3. Verify persisted validation report via GET and run Playwright Chromium smoke via UI incident.
    st, fetched_val = _request("GET", f"{base}/reports/{rid}/validation", headers=headers)
    assert st == 200 and fetched_val["validation_id"] == val["validation_id"]

    st, ui_report = _request(
        "POST",
        f"{base}/investigate",
        {"title": "Workbench UI smoke latency check", "service": "workbench", "severity": "high"},
        headers=headers,
    )
    assert st == 200, f"UI investigate failed ({st}): {ui_report}"
    st, ui_val = _request(
        "POST",
        f"{base}/reports/{ui_report['id']}/validate",
        {"max_tests": 3, "include_playwright": True, "use_benchmark_history": False},
        headers=headers,
    )
    assert st == 200, f"UI /validate failed ({st}): {ui_val}"
    assert ui_val["status"] == "pass", f"Expected UI validation pass, got {ui_val}"
    assert any(
        tc["runner"] == "playwright" and tc["status"] == "passed"
        for tc in ui_val["test_results"]
    ), f"Playwright check did not execute/pass: {ui_val['test_results']}"

    # 4. Approve after validation, execute once, and verify duplicate execution is idempotent.
    st, approved = _request(
        "POST",
        f"{base}/reports/{rid}/remediation/decision",
        {"approved": True, "approver": "docker-verifier", "note": "Verified in Docker demo"},
        headers=headers,
    )
    assert st == 200 and approved["approval_status"] == "approved"

    st, exec_first = _request(
        "POST",
        f"{base}/reports/{rid}/remediation/execute",
        {"actor": "docker-verifier"},
        headers=headers,
    )
    assert st == 200 and exec_first["execution_status"] == "executed"

    st, exec_dup = _request(
        "POST",
        f"{base}/reports/{rid}/remediation/execute",
        {"actor": "docker-verifier"},
        headers=headers,
    )
    assert st == 200
    assert exec_dup["executed_at"] == exec_first["executed_at"]
    assert len(exec_dup["audit_records"]) == len(exec_first["audit_records"])

    # 5. Optional PostgreSQL & Redis persistence check via docker compose.
    if check_compose_stores:
        pg_row = subprocess.check_output(
            [
                "docker",
                "compose",
                "exec",
                "-T",
                "postgres",
                "psql",
                "-U",
                "incident",
                "-d",
                "incidents",
                "-tAc",
                f"SELECT payload FROM incident_reports WHERE id = '{rid}';",
            ],
            text=True,
        ).strip()
        assert pg_row, f"Report {rid} not found in PostgreSQL"
        pg_report = json.loads(pg_row)
        assert pg_report["validation_report"]["status"] == "pass"
        assert pg_report["remediation_plan"]["execution_status"] == "executed"

        redis_raw = subprocess.check_output(
            ["docker", "compose", "exec", "-T", "redis", "redis-cli", "GET", f"incident_report:{rid}"],
            text=True,
        ).strip()
        assert redis_raw, f"Report {rid} not mirrored in Redis"
        redis_report = json.loads(redis_raw)
        assert redis_report["validation_report"]["validation_id"] == val["validation_id"]

    return {
        "payment_report_id": rid,
        "ui_report_id": ui_report["id"],
        "pytest_passed": val["passed_count"],
        "playwright_passed": sum(
            1 for tc in ui_val["test_results"] if tc["runner"] == "playwright" and tc["status"] == "passed"
        ),
        "execution_status": exec_first["execution_status"],
        "storage_backend": health["storage_backend"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="aegis-docker-verify")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--api-key", default=None)
    parser.add_argument("--require-sql", action="store_true")
    parser.add_argument("--check-compose-stores", action="store_true")
    args = parser.parse_args(argv)

    summary = verify_docker_demo(
        args.base_url,
        api_key=args.api_key,
        require_sql=args.require_sql,
        check_compose_stores=args.check_compose_stores,
    )
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
