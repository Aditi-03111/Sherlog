"""Reproducible Locust + Live Gemini concurrency benchmark runner for AEGIS.

Usage:
    python ops/loadtest/run_benchmark.py --host http://127.0.0.1:8000 --users 10,25,50 --duration 25
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path


def _http_get_json(url: str, headers: dict[str, str] | None = None) -> dict:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_post_json(url: str, payload: dict, headers: dict[str, str] | None = None) -> tuple[int, dict]:
    req_headers = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=req_headers,
        method="POST",
    )
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=45) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    return round((time.perf_counter() - t0) * 1000), body


def _parse_locust_stats(csv_prefix: Path) -> dict:
    stats_file = Path(f"{csv_prefix}_stats.csv")
    agg = {}
    per_endpoint = []
    if not stats_file.is_file():
        return {"aggregated": agg, "endpoints": per_endpoint}
    with stats_file.open("r", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            entry = {
                "type": row.get("Type", ""),
                "name": row.get("Name", ""),
                "requests": int(float(row.get("Request Count", 0) or 0)),
                "failures": int(float(row.get("Failure Count", 0) or 0)),
                "avg_ms": round(float(row.get("Average Response Time", 0) or 0), 2),
                "median_ms": round(float(row.get("Median Response Time", 0) or 0), 2),
                "p95_ms": round(float(row.get("95%", 0) or 0), 2),
                "p99_ms": round(float(row.get("99%", 0) or 0), 2),
                "max_ms": round(float(row.get("Max Response Time", 0) or 0), 2),
                "rps": round(float(row.get("Requests/s", 0) or 0), 2),
            }
            if entry["name"] == "Aggregated":
                agg = entry
            else:
                per_endpoint.append(entry)
    return {"aggregated": agg, "endpoints": per_endpoint}


def run_tier(
    host: str,
    users: int,
    spawn_rate: int,
    duration_seconds: int,
    out_dir: Path,
    api_token: str | None,
) -> dict:
    prefix = out_dir / f"tier_{users}u"
    meta_file = out_dir / f"tier_{users}u_meta.json"
    env = dict(os.environ)
    env["AEGIS_LOADTEST_META_JSON"] = str(meta_file)
    if api_token:
        env["AEGIS_API_TOKEN"] = api_token

    headers = {"Authorization": f"Bearer {api_token}"} if api_token else {}
    before_reports = _http_get_json(f"{host.rstrip('/')}/reports?limit=1", headers=headers).get("total", 0)

    t0 = time.perf_counter()
    cmd = [
        sys.executable,
        "-m",
        "locust",
        "-f",
        str(Path(__file__).with_name("locustfile.py")),
        "--headless",
        "--host",
        host.rstrip("/"),
        "--users",
        str(users),
        "--spawn-rate",
        str(spawn_rate),
        "--run-time",
        f"{duration_seconds}s",
        "--csv",
        str(prefix),
        "--only-summary",
    ]
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
    wall_s = round(time.perf_counter() - t0, 2)

    # Give background workers up to 10s to finish trailing queued jobs, then inspect DB totals.
    time.sleep(2.0)
    health_after = _http_get_json(f"{host.rstrip('/')}/health", headers=headers)
    after_reports = _http_get_json(f"{host.rstrip('/')}/reports?limit=1", headers=headers).get("total", 0)

    t_sql0 = time.perf_counter()
    _http_get_json(f"{host.rstrip('/')}/reports?limit=20&offset=0", headers=headers)
    summary_query_ms = round((time.perf_counter() - t_sql0) * 1000, 2)

    stats = _parse_locust_stats(prefix)
    meta = json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.is_file() else {}
    agg = stats.get("aggregated", {})
    total_reqs = agg.get("requests", 0)
    failures = agg.get("failures", 0)
    error_rate = round((failures / total_reqs) * 100, 2) if total_reqs else 0.0

    # Completion rate for created incidents (sync + async)
    expected_completed = meta.get("sync_created", 0) + meta.get("async_queued", 0)
    actual_completed = meta.get("sync_created", 0) + meta.get("async_completed", 0)
    completion_rate = round((actual_completed / expected_completed) * 100, 2) if expected_completed else 100.0

    return {
        "users": users,
        "spawn_rate": spawn_rate,
        "duration_s": duration_seconds,
        "wall_s": wall_s,
        "exit_code": proc.returncode,
        "rps": agg.get("rps", 0.0),
        "total_requests": total_reqs,
        "failures": failures,
        "error_rate_pct": error_rate,
        "avg_latency_ms": agg.get("avg_ms", 0.0),
        "p95_latency_ms": agg.get("p95_ms", 0.0),
        "p99_latency_ms": agg.get("p99_ms", 0.0),
        "completion_rate_pct": completion_rate,
        "reports_before": before_reports,
        "reports_after": after_reports,
        "new_reports_persisted": after_reports - before_reports,
        "summary_query_ms": summary_query_ms,
        "db_pool": health_after.get("db_pool", {}),
        "meta": meta,
        "endpoints": stats.get("endpoints", []),
    }


def probe_live_gemini_concurrency(
    base_url: str,
    *,
    concurrency: int = 3,
    api_token: str | None = None,
) -> dict:
    """Measure bounded real Gemini API concurrency separately from mock-mode Locust load tests."""
    headers = {"Authorization": f"Bearer {api_token}"} if api_token else {}
    health = _http_get_json(f"{base_url.rstrip('/')}/health", headers=headers)
    if health.get("mock_mode") or health.get("llm_provider") != "gemini":
        return {
            "executed": False,
            "reason": f"Target server is running in mock/non-gemini mode ({health.get('llm_provider')}, mock_mode={health.get('mock_mode')}).",
        }

    def _one(idx: int):
        payload = {
            "title": f"Bounded live Gemini concurrency probe #{idx}",
            "description": "Synthetic alert used solely to measure real Gemini API response latency and token usage.",
            "service": "payments",
            "severity": "high",
        }
        t0 = time.perf_counter()
        try:
            ms, body = _http_post_json(f"{base_url.rstrip('/')}/investigate", payload, headers=headers)
            usage = body.get("llm_usage") or {}
            return {
                "ok": body.get("provider_status") == "ok",
                "provider_status": body.get("provider_status"),
                "provider_error": body.get("provider_error"),
                "latency_ms": ms,
                "tokens": usage.get("total_tokens", 0),
                "report_id": body.get("id"),
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "error": str(exc),
                "latency_ms": round((time.perf_counter() - t0) * 1000),
            }

    t_all = time.perf_counter()
    with ThreadPoolExecutor(max_workers=concurrency) as ex:
        results = list(ex.map(_one, range(1, concurrency + 1)))
    wall_ms = round((time.perf_counter() - t_all) * 1000)
    ok_runs = [r for r in results if r.get("ok")]
    latencies = [r["latency_ms"] for r in results]
    return {
        "executed": True,
        "concurrency": concurrency,
        "wall_ms": wall_ms,
        "succeeded": len(ok_runs),
        "failed": len(results) - len(ok_runs),
        "avg_latency_ms": round(sum(latencies) / len(latencies), 2) if latencies else 0.0,
        "total_tokens": sum(r.get("tokens", 0) for r in results),
        "runs": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AEGIS Locust scalability benchmark")
    parser.add_argument("--host", default="http://127.0.0.1:8000")
    parser.add_argument("--users", default="10,25,50", help="Comma-separated concurrency levels")
    parser.add_argument("--duration", type=int, default=20, help="Seconds per load tier")
    parser.add_argument("--out", default="ops/loadtest/results", help="Output directory for CSV/JSON")
    parser.add_argument("--live-gemini-host", default=None, help="Optional live Gemini server URL for bounded probe")
    args = parser.parse_args(argv)

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    token = os.environ.get("AEGIS_API_TOKEN")

    tiers = [int(u.strip()) for u in args.users.split(",") if u.strip()]
    health = _http_get_json(
        f"{args.host.rstrip('/')}/health",
        headers={"Authorization": f"Bearer {token}"} if token else None,
    )
    results = []
    for users in tiers:
        spawn_rate = max(5, min(25, users))
        print(f"=== Running Locust tier: {users} concurrent users for {args.duration}s ===")
        res = run_tier(args.host, users, spawn_rate, args.duration, out_dir, token)
        results.append(res)
        print(
            f"Tier {users}u -> RPS={res['rps']}, avg={res['avg_latency_ms']}ms, "
            f"p95={res['p95_latency_ms']}ms, err={res['error_rate_pct']}%, "
            f"completion={res['completion_rate_pct']}%, new_reports={res['new_reports_persisted']}"
        )

    live_probe = (
        probe_live_gemini_concurrency(args.live_gemini_host, api_token=token)
        if args.live_gemini_host
        else {"executed": False, "reason": "No --live-gemini-host specified."}
    )

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "host": args.host,
        "target_health": health,
        "tiers": results,
        "live_gemini_probe": live_probe,
    }
    report_path = out_dir / "benchmark_summary.json"
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"Wrote benchmark report to {report_path}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
