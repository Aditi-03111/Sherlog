"""Isolated regression test runner for pytest and relevant Playwright checks."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from ..config import get_settings
from ..models import SelectedTest, TestCaseResult
from ..security import collect_runtime_secrets, emit_audit_event, redact_secrets

_SAFE_PYTEST_TARGET_RE = re.compile(
    r"^backend/tests/test_[A-Za-z0-9_]+\.py(?:::[A-Za-z0-9_\[\]-]+)?$"
)
_ALLOWED_PLAYWRIGHT_TARGETS = {"workbench_smoke"}

_STRIPPED_ENV_KEYS = (
    "GEMINI_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GITHUB_TOKEN",
    "JENKINS_TOKEN",
    "JENKINS_USER",
    "KUBECONFIG",
    "PROMETHEUS_URL",
    "ALERTMANAGER_URL",
    "LOKI_URL",
    "JAEGER_URL",
    "DATABASE_URL",
    "REDIS_URL",
    "API_AUTH_TOKEN",
)


def _resolve_repo_root() -> Path:
    return Path(__file__).resolve().parents[4]


def _build_isolated_env(repo_root: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in (
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "COMSPEC",
        "TEMP",
        "TMP",
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "LANG",
        "LC_ALL",
        "PYTHONIOENCODING",
        "PLAYWRIGHT_BROWSERS_PATH",
    ):
        if key in os.environ:
            env[key] = os.environ[key]
    for key in _STRIPPED_ENV_KEYS:
        env.pop(key, None)

    backend_src = str(repo_root / "backend" / "src")
    env["PYTHONPATH"] = backend_src
    env["POWERSHELL_TELEMETRY_OPTOUT"] = "1"
    env["DOTNET_CLI_TELEMETRY_OPTOUT"] = "1"
    env["VSCMD_SKIP_SENDTELEMETRY"] = "1"
    env["MOCK_MODE"] = "true"
    env["LLM_PROVIDER"] = "mock"
    env["AEGIS_ISOLATED_TEST_SANDBOX"] = "1"
    env["LANGCHAIN_TRACING_V2"] = "false"
    env["LANGSMITH_TRACING"] = "false"
    # Keep OpenBLAS/OMP single-threaded so scientific libs fit under POSIX RLIMIT_AS.
    env["OPENBLAS_NUM_THREADS"] = "1"
    env["OMP_NUM_THREADS"] = "1"
    env["MKL_NUM_THREADS"] = "1"
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    return env


def _parse_junit_results(
    xml_path: Path, runner: str = "pytest"
) -> list[TestCaseResult]:
    if not xml_path.is_file():
        return []
    tree = ET.parse(xml_path)
    root = tree.getroot()
    results: list[TestCaseResult] = []
    for tc in root.findall(".//testcase"):
        classname = tc.get("classname", "")
        name = tc.get("name", "")
        test_id = f"{classname}::{name}" if classname else name
        dur_ms = round(float(tc.get("time") or 0.0) * 1000.0, 2)

        failure = tc.find("failure")
        error = tc.find("error")
        skipped = tc.find("skipped")
        if failure is not None:
            status = "failed"
            detail = failure.get("message") or (failure.text or "")[:400]
        elif error is not None:
            status = "error"
            detail = error.get("message") or (error.text or "")[:400]
        elif skipped is not None:
            status = "skipped"
            detail = skipped.get("message")
        else:
            status = "passed"
            detail = None

        results.append(
            TestCaseResult(
                test_id=test_id,
                runner=runner,  # type: ignore[arg-type]
                status=status,  # type: ignore[arg-type]
                duration_ms=dur_ms,
                failure_detail=detail,
            )
        )
    return results


class IsolatedTestRunner:
    """Executes allowlisted pytest and Playwright checks in an isolated sandbox."""

    def __init__(
        self,
        *,
        repo_root: Path | None = None,
        timeout_seconds: float = 55.0,
    ) -> None:
        self.repo_root = (repo_root or _resolve_repo_root()).resolve()
        self.allowed_tests_root = (self.repo_root / "backend" / "tests").resolve()
        self.timeout_seconds = max(2.0, min(120.0, float(timeout_seconds)))

    def validate_target(self, test: SelectedTest) -> tuple[bool, str]:
        target = (test.target or "").strip()
        if test.runner == "playwright":
            if target in _ALLOWED_PLAYWRIGHT_TARGETS:
                return True, ""
            return False, f"Playwright target '{target}' is not in the allowlist."

        if not _SAFE_PYTEST_TARGET_RE.match(target):
            return (
                False,
                f"Rejected unsafe or non-allowlisted pytest target '{target}'.",
            )
        file_part = target.split("::", 1)[0]
        resolved = (self.repo_root / file_part).resolve()
        if not resolved.is_relative_to(self.allowed_tests_root):
            return False, f"Rejected path outside tests root: '{target}'."
        if not resolved.is_file():
            return False, f"Test file does not exist: '{file_part}'."
        return True, ""

    def _preexec_limits(self, *, limit_address_space: bool = True):
        if os.name != "posix":
            return None

        def _apply() -> None:
            import resource

            cpu_cap = max(5, int(self.timeout_seconds) + 5)
            resource.setrlimit(resource.RLIMIT_CPU, (cpu_cap, cpu_cap))
            # macOS rejects finite RLIMIT_AS values.
            if limit_address_space and sys.platform != "darwin":
                mem_cap = 1024 * 1024 * 1024
                resource.setrlimit(resource.RLIMIT_AS, (mem_cap, mem_cap))

        return _apply

    def _run_pytest_target(
        self, test: SelectedTest, sandbox_dir: Path, env: dict[str, str]
    ) -> list[TestCaseResult]:
        if os.environ.get("AEGIS_ISOLATED_TEST_SANDBOX") == "1":
            return [
                TestCaseResult(
                    test_id=test.test_id,
                    runner="pytest",
                    status="skipped",
                    duration_ms=0.0,
                    failure_detail="Nested sandbox execution skipped to prevent recursion.",
                )
            ]

        file_part, *node_parts = test.target.split("::", 1)
        abs_file = str((self.repo_root / file_part).resolve())
        abs_target = f"{abs_file}::{node_parts[0]}" if node_parts else abs_file
        junit_path = sandbox_dir / f"junit_{abs(hash(test.target))}.xml"

        cmd = [
            sys.executable,
            "-m",
            "pytest",
            abs_target,
            "-q",
            "--no-header",
            "-o",
            "addopts=",
            "-p",
            "pytest_asyncio.plugin",
            "--tb=short",
            f"--junitxml={junit_path}",
            "-o",
            f"cache_dir={sandbox_dir / 'pytest_cache'}",
        ]
        started = time.perf_counter()
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(sandbox_dir),
                env=env,
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                shell=False,
                preexec_fn=self._preexec_limits(),
                check=False,
            )
        except subprocess.TimeoutExpired:
            dur = round((time.perf_counter() - started) * 1000.0, 2)
            return [
                TestCaseResult(
                    test_id=test.test_id,
                    runner="pytest",
                    status="timeout",
                    duration_ms=dur,
                    failure_detail=f"Pytest execution exceeded {self.timeout_seconds}s timeout.",
                )
            ]

        dur = round((time.perf_counter() - started) * 1000.0, 2)
        try:
            parsed = _parse_junit_results(junit_path, runner="pytest")
        except (ET.ParseError, OSError, ValueError):
            parsed = []
        if not parsed or (proc.returncode != 0 and all(item.status in ("passed", "skipped") for item in parsed)):
            parsed.append(TestCaseResult(
                test_id=test.test_id,
                runner="pytest",
                status="incomplete",
                duration_ms=dur,
                failure_detail=f"Pytest did not produce a conclusive JUnit result (exit {proc.returncode}).",
            ))
        return parsed

    def _run_playwright_smoke(
        self, test: SelectedTest, sandbox_dir: Path, env: dict[str, str]
    ) -> list[TestCaseResult]:
        script = (
            "import json, threading, uvicorn\n"
            "from playwright.sync_api import sync_playwright\n"
            "from incident_agent.main import create_app\n"
            "import socket\n"
            "s = socket.socket(); s.bind(('127.0.0.1', 0)); port = s.getsockname()[1]; s.close()\n"
            "app = create_app()\n"
            "cfg = uvicorn.Config(app, host='127.0.0.1', port=port, log_level='critical', timeout_graceful_shutdown=0)\n"
            "srv = uvicorn.Server(cfg)\n"
            "t = threading.Thread(target=srv.run, daemon=True); t.start()\n"
            "import time, urllib.request\n"
            "for _ in range(100):\n"
            "    try:\n"
            "        if urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=1).status == 200:\n"
            "            break\n"
            "    except Exception:\n"
            "        time.sleep(0.1)\n"
            "errors = []\n"
            "with sync_playwright() as p:\n"
            "    browser = p.chromium.launch(headless=True)\n"
            "    page = browser.new_page()\n"
            "    page.route('https://fonts.googleapis.com/**', lambda r: r.fulfill(status=200, content_type='text/css', body=''))\n"
            "    page.route('https://fonts.gstatic.com/**', lambda r: r.fulfill(status=200, content_type='font/woff2', body=b''))\n"
            "    page.on('pageerror', lambda e: errors.append(str(e)))\n"
            "    page.goto(f'http://127.0.0.1:{port}/ui', wait_until='domcontentloaded')\n"
            "    page.wait_for_selector('#investigate-form')\n"
            "    title = page.title()\n"
            "    browser.close()\n"
            "srv.should_exit = True\n"
            "assert title, 'empty page title'\n"
            "assert not errors, f'page errors: {errors}'\n"
            "print(json.dumps({'title': title}))\n"
        )
        started = time.perf_counter()
        try:
            proc = subprocess.run(
                [sys.executable, "-c", script],
                cwd=str(sandbox_dir),
                env=env,
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                shell=False,
                # Chromium and its driver reserve large virtual address ranges.
                preexec_fn=self._preexec_limits(limit_address_space=False),
                check=False,
            )
        except subprocess.TimeoutExpired:
            dur = round((time.perf_counter() - started) * 1000.0, 2)
            return [
                TestCaseResult(
                    test_id=test.test_id,
                    runner="playwright",
                    status="timeout",
                    duration_ms=dur,
                    failure_detail=f"Playwright validation exceeded {self.timeout_seconds}s timeout.",
                )
            ]

        dur = round((time.perf_counter() - started) * 1000.0, 2)
        if proc.returncode == 0:
            return [
                TestCaseResult(
                    test_id=test.test_id,
                    runner="playwright",
                    status="passed",
                    duration_ms=dur,
                )
            ]

        err_text = (proc.stderr or proc.stdout or "").strip()[-500:]
        if "Executable doesn't exist" in err_text or "No module named 'playwright'" in err_text:
            return [
                TestCaseResult(
                    test_id=test.test_id,
                    runner="playwright",
                    status="incomplete",
                    duration_ms=dur,
                    failure_detail=err_text,
                )
            ]
        return [
            TestCaseResult(
                test_id=test.test_id,
                runner="playwright",
                status="failed",
                duration_ms=dur,
                failure_detail=err_text,
            )
        ]

    def execute_selected(
        self, selected_tests: list[SelectedTest]
    ) -> tuple[list[TestCaseResult], dict[str, Any]]:
        """Execute allowlisted selected tests inside an isolated temporary directory."""
        results: list[TestCaseResult] = []
        secrets = collect_runtime_secrets(get_settings())
        with tempfile.TemporaryDirectory(prefix="aegis_validate_") as tmpdir:
            sandbox = Path(tmpdir)
            env = _build_isolated_env(self.repo_root)
            for test in selected_tests:
                ok, reason = self.validate_target(test)
                if not ok:
                    emit_audit_event(
                        "validate.rejected_target",
                        target=test.target,
                        details={"reason": reason},
                    )
                    results.append(
                        TestCaseResult(
                            test_id=test.test_id,
                            runner=test.runner,
                            status="rejected",
                            duration_ms=0.0,
                            failure_detail=reason,
                        )
                    )
                    continue

                if test.runner == "playwright":
                    target_results = self._run_playwright_smoke(test, sandbox, env)
                else:
                    target_results = self._run_pytest_target(test, sandbox, env)
                for result in target_results:
                    result.selected_test_id = test.test_id
                    if result.failure_detail:
                        result.failure_detail = redact_secrets(result.failure_detail, secrets)
                results.extend(target_results)

            env_meta = {
                "sandbox_mode": "isolated_temp_subprocess",
                "mock_mode_forced": True,
                "production_env_stripped": True,
                "timeout_seconds": self.timeout_seconds,
                "posix_rlimits_applied": os.name == "posix",
            }
        return results, env_meta
