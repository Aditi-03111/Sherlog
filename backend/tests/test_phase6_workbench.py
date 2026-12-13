"""Phase 6 tests: real browser verification of the 3-section AEGIS Workbench."""

from __future__ import annotations

import socket
import threading
import time
import urllib.request

import uvicorn
from playwright.sync_api import expect, sync_playwright

from incident_agent.main import create_app


def _find_free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_aegis_workbench_three_modules_end_to_end_in_browser():
    port = _find_free_port()
    app = create_app()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    for _ in range(40):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as resp:
                if resp.status == 200:
                    break
        except Exception:
            time.sleep(0.1)

    errors: list[str] = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(timezone_id="UTC")
            # Keep Playwright test hermetic against external font CDN hiccups without silencing local errors.
            page.route(
                "https://fonts.googleapis.com/**",
                lambda route: route.fulfill(status=200, content_type="text/css", body=""),
            )
            page.route(
                "https://fonts.gstatic.com/**",
                lambda route: route.fulfill(status=200, content_type="font/woff2", body=b""),
            )
            page.on("pageerror", lambda exc: errors.append(f"pageerror: {exc}"))
            page.on(
                "console",
                lambda msg: errors.append(f"console.{msg.type}: {msg.text}")
                if msg.type == "error"
                else None,
            )

            # Verify landing page and wait for its live /health badge fetch before navigating
            page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
            assert "AEGIS" in page.title()
            page.wait_for_function(
                "() => !document.querySelector('#status-badge').textContent.includes('CHECKING')",
                timeout=10000,
            )

            # Verify Workbench (/ui)
            page.goto(f"http://127.0.0.1:{port}/ui", wait_until="load")
            assert "AEGIS" in page.title()
            page.wait_for_selector("#investigate-form")

            # Click preset & submit investigation
            page.click('button[data-preset-service="api"]')
            page.locator("#incident-timestamp").fill("2026-12-10T12:50")
            page.click("#investigate-submit")
            page.wait_for_selector("#report-view:not([hidden])", timeout=15000)

            # Verify Aegis Investigate panels (facts, affected services, contradictory, claims, demo badge)
            assert page.is_visible("#workbench-investigate")
            assert page.is_visible("#report-demo-badge")
            assert page.is_visible("#affected-services-wrap")
            assert page.is_visible("#contradictory-wrap")
            assert page.is_visible("#claim-mappings-wrap")
            assert page.is_visible("#change-attribution-panel")
            assert page.is_visible("#trace-summary-panel")
            expect(page.locator("#report-meta")).to_contain_text("Incident onset")
            expect(page.locator("#signal-timeline")).to_contain_text("Incident onset")
            assert "Rollback" in page.text_content("#rca-action-badge").capitalize() or "ROLLBACK" in page.text_content("#rca-action-badge")
            page.get_by_role("button", name="Open report:", exact=False).first.click()
            expect(page.locator("#report-title")).to_be_focused()

            # Switch to Aegis Validate tab
            page.click("#tab-validate")
            assert page.is_visible("#workbench-validate")
            page.click("#run-validate-btn")
            expect(page.locator("#validate-summary-banner")).to_contain_text("Validation PASS", timeout=45000)

            # Switch to Aegis Remediate tab & inspect diff + dry-run + approve
            page.click("#tab-remediate")
            assert page.is_visible("#workbench-remediate")
            page.wait_for_function(
                "() => document.querySelector('#remediate-config-diff').textContent.includes('SQLALCHEMY_POOL_SIZE')",
                timeout=10000,
            )
            page.click("#remediate-dryrun-btn")
            page.wait_for_function(
                "() => document.querySelector('#remediate-feedback').textContent.includes('Dry-run')",
                timeout=10000,
            )
            assert page.is_disabled("#remediate-execute-btn")

            page.fill("#remediate-approver", "alice-sre")
            page.fill("#remediate-note", "Verified diff and dry-run")
            page.click("#remediate-approve-btn")
            page.wait_for_function(
                "() => !document.querySelector('#remediate-execute-btn').disabled",
                timeout=10000,
            )
            page.click("#remediate-execute-btn")
            page.wait_for_function(
                "() => document.querySelector('#remediate-exec-outcome').textContent.includes('executed')",
                timeout=10000,
            )

            # Verify stored report can be reopened after reload
            page.reload(wait_until="load")
            page.wait_for_selector("#history-list .history-item", timeout=10000)
            page.click("#history-list .history-item")
            page.wait_for_selector("#report-view:not([hidden])", timeout=10000)
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=3)

    assert not errors, f"Browser runtime errors detected: {errors}"
