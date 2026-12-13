"""The payment demo measures checkouts before and after gated remediation."""

from fastapi.testclient import TestClient

from incident_agent.main import create_app


def test_payment_demo_verifies_recovery_only_after_approved_execution():
    with TestClient(create_app()) as client:
        incident = client.post("/eval/payment-demo")
        assert incident.status_code == 200, incident.text
        report = incident.json()
        assert report["data_origin"] == "demo"
        assert report["approved"] is False
        assert "100 to 10" in report["root_cause"]["summary"]
        assert "postgres" in report["affected_services"]
        attribution = report["change_attribution"]
        releases = {
            change["affected_services"][0]: change
            for change in attribution["changes"]
            if change["source"] == "github"
        }
        frontend = releases["frontend"]
        database = releases["api"]
        assert database["deployed_at"] < frontend["deployed_at"] < attribution["incident_onset_at"]
        assert frontend["classification"] == "innocent_unrelated_service"
        assert frontend["change_id"] in attribution["innocent_deployments"]
        assert database["change_id"] == attribution["suspected_change_id"]
        assert frontend["evidence_id"] in {
            item["evidence_id"] for item in report["root_cause"]["contradictory_evidence"]
        }
        moments = [moment["timestamp"] for moment in report["signal_timeline"]]
        assert moments == sorted(moments)
        assert "SQLALCHEMY_POOL_SIZE = 10" in database["code_diff"]
        pool_span = next(
            span for span in report["trace_summary"]["spans"]
            if span["operation_name"] == "db.pool.acquire"
        )
        assert pool_span["error"]
        assert "Timed out acquiring" in pool_span["error_message"]

        recovery = report["payment_demo_recovery"]
        assert recovery["status"] == "degraded"
        assert recovery["before"]["pool_size"] == 10
        assert recovery["after"] is None
        assert recovery["healthy_baseline"]["pool_size"] == 100
        for healthy, before in zip(recovery["healthy_baseline"]["windows"], recovery["before"]["windows"], strict=True):
            assert healthy["completed"] == healthy["attempted"] == before["attempted"]
        for window in recovery["before"]["windows"]:
            assert window["completed"] < window["attempted"]

        report_url = f"/reports/{report['id']}"
        execute_url = f"{report_url}/remediation/execute"
        assert client.post(execute_url, json={"actor": "judge"}).status_code == 409
        assert client.get(report_url).json()["payment_demo_recovery"]["after"] is None

        validation = client.post(
            f"{report_url}/validate",
            json={"max_tests": 1, "include_playwright": False},
        )
        assert validation.status_code == 200, validation.text
        checkout = validation.json()["payment_checkout"]
        assert checkout["status"] == "pass"
        assert checkout["before"]["windows"] == recovery["before"]["windows"]
        assert checkout["frontend_evidence_id"] == frontend["evidence_id"]
        assert checkout["frontend_rollback"]["windows"] == checkout["before"]["windows"]
        assert sum(window["completed"] for window in checkout["after"]["windows"]) == 90
        assert client.get(f"{report_url}/validation").json()["payment_checkout"] == checkout
        assert client.get(report_url).json()["payment_demo_recovery"]["after"] is None

        decision = client.post(
            f"{report_url}/remediation/decision",
            json={"approved": True, "approver": "judge"},
        )
        assert decision.status_code == 200, decision.text
        assert client.get(report_url).json()["payment_demo_recovery"]["after"] is None

        execution = client.post(execute_url, json={"actor": "judge"})
        assert execution.status_code == 200, execution.text
        updated = client.get(report_url).json()
        recovery = updated["payment_demo_recovery"]
        assert recovery["status"] == "recovered"
        assert recovery["after"]["pool_size"] == 100
        assert len(recovery["after"]["windows"]) == 3
        for before, after in zip(recovery["before"]["windows"], recovery["after"]["windows"], strict=True):
            assert after["completed"] == after["attempted"] == before["attempted"]

        retry = client.post(execute_url, json={"actor": "judge"})
        assert retry.status_code == 200, retry.text
        assert retry.json()["executed_at"] == execution.json()["executed_at"]
