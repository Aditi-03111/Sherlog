"""Opt-in local Workbench exercise. Run with a pinned artifact in mock mode."""
import json
import os
import socket
import tempfile
import threading
import time
from pathlib import Path

import uvicorn
from playwright.sync_api import sync_playwright


def run(folder):
    os.environ.update(MOCK_MODE="true", LLM_PROVIDER="mock", REDIS_URL="",
                      DATABASE_URL="sqlite:///"+str(folder/"reports.db"))
    from incident_agent.main import create_app
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    host = f"http://127.0.0.1:{port}"
    server = uvicorn.Server(uvicorn.Config(create_app(), host="127.0.0.1", port=port,
                                          log_level="warning"))
    thread = threading.Thread(target=server.run,daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(.1)
    errors = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width":1440, "height":960})
            page.set_default_timeout(120000)
            page.route("https://fonts.googleapis.com/**",lambda route:route.fulfill(status=200,body=""))
            page.route("https://fonts.gstatic.com/**",lambda route:route.fulfill(status=200,body=""))
            page.on("pageerror",lambda err:errors.append(str(err)))
            page.on("console",lambda msg:errors.append(msg.text) if msg.type=="error" else None)
            page.on("response",lambda r: print(r.status, r.url.split("?")[0], flush=True))
            page.goto(host+"/ui", wait_until="domcontentloaded")
            assert page.request.get(host+"/health").ok
            model = page.request.get(host+"/validate/model").json()
            print("model", model, flush=True)
            assert model["available"]
            with page.expect_response("**/eval/payment-demo") as start:
                page.click("#start-payment-demo")
            report = start.value.json()
            assert "100 to 10" in report["root_cause"]["summary"]
            url = host+"/reports/"+report["id"]
            page.click("#tab-validate")
            for seconds in (30, 45):
                page.fill("#plan-budget",str(seconds))
                with page.expect_response("**/validate/preview") as preview:
                    page.click("#preview-plan")
                selection = preview.value.json()
                assert selection["selection_mode"] == "v2_relevance"
                assert selection["estimated_total_duration_ms"] <= seconds*1000
                page.wait_for_selector("#plan-details .plan-table")
                print("preview",seconds,len(selection["selected_tests"]),selection["deferred_protected_tests"],flush=True)
                page.locator("#plan-details").screenshot(path=str(folder/f"preview-{seconds}.png"))
                with page.expect_response("**/validate",timeout=1300000) as execution:
                    page.click("#run-validate-btn")
                assert execution.value.ok, execution.value.status
                result = execution.value.json()
                assert result["selection"]["plan_id"]==selection["plan_id"]
                (folder/f"run-{seconds}.json").write_text(json.dumps(result,indent=2))
                print(result["summary"],result["wall_time_ms"],flush=True)
                print([(r["test_id"],r["status"],(r["failure_detail"] or "")[:100]) for r in result["test_results"] if r["status"]!="passed"][:8],flush=True)
                assert result["payment_checkout"]["status"]=="pass"
                assert page.request.get(url+"/validation").json()["validation_id"] == result["validation_id"]
                plan = page.request.get(url+"/remediation").json()
                assert plan["approval_status"] != "approved"
                assert plan["validation_status"] == result["status"]
                page.wait_for_function("!document.querySelector('#run-validate-btn').disabled")
                if seconds==30:
                    assert result["status"]=="incomplete" and selection["review_required"]
                    assert page.request.post(url+"/remediation/decision", data={
                        "approved":True, "approver":"demo-reviewer"}).status==409
                else:
                    assert result["status"]=="pass"
                    assert not selection["review_required"]
            assert len(page.request.get(url+"/validation/history").json())==2
            page.click("#tab-remediate")
            assert page.is_disabled("#remediate-execute-btn")
            print("console errors", errors,flush=True)
            assert not errors
            browser.close()
    finally:
        server.should_exit=True
        thread.join(5)


if __name__=="__main__":
    run(Path(tempfile.mkdtemp(prefix="round2-")))
