"""CI/CD CLI entrypoint for Aegis Validate (Git diff -> ML selection -> execution -> retraining)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ..config import get_settings
from ..models import TestSelectionRequest
from .catalog import load_persisted_test_history, parse_junit_history
from .git_diff import analyze_git_changes
from .runner import IsolatedTestRunner
from .selector import TestSelectionService, retrain_selection_model


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="aegis-validate")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sel_p = sub.add_parser("git-select", help="Select and optionally execute tests from Git diff")
    sel_p.add_argument("--base-ref", default="HEAD~1")
    sel_p.add_argument("--max-tests", type=int, default=4)
    sel_p.add_argument("--execute", action="store_true")
    sel_p.add_argument("--json", action="store_true")

    ret_p = sub.add_parser("retrain", help="Ingest JUnit/feedback logs and retrain Joblib ML model")
    ret_p.add_argument("--history-path", default=None)
    ret_p.add_argument("--junit-file", default=None)
    ret_p.add_argument("--junit-dir", default=None)
    ret_p.add_argument("--model-out", default=None)
    ret_p.add_argument("--use-benchmark-history", action="store_true")
    ret_p.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    settings = get_settings()

    if args.cmd == "git-select":
        diff_summary = analyze_git_changes(base_ref=args.base_ref)
        history = load_persisted_test_history(
            history_path=settings.test_history_path,
            junit_dir=settings.junit_reports_dir,
        )
        svc = TestSelectionService(
            historical_records=history,
            model_path=settings.test_model_path,
        )
        req = TestSelectionRequest(
            changed_files=diff_summary.changed_files,
            changed_components=diff_summary.changed_components,
            code_change_metadata={"change_magnitude": diff_summary.change_magnitude},
            max_tests=args.max_tests,
            include_playwright=True,
        )
        selection = svc.select_tests(req)
        results = []
        if args.execute and selection.selected_tests:
            runner = IsolatedTestRunner()
            results, _ = runner.execute_selected(selection.selected_tests)

        execution_status = "not_run"
        if args.execute:
            if any(result.status == "failed" for result in results):
                execution_status = "fail"
            elif any(result.status in ("incomplete", "error", "rejected", "timeout") for result in results) or not any(
                result.status == "passed" for result in results
            ):
                execution_status = "incomplete"
            else:
                execution_status = "pass"
        payload = {
            "git_diff": diff_summary.model_dump(mode="json"),
            "selection": selection.model_dump(mode="json"),
            "execution": [r.model_dump(mode="json") for r in results],
            "execution_status": execution_status,
        }
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"AEGIS Validate ({selection.selection_mode}): {len(selection.selected_tests)} test(s) selected")
            for t in selection.selected_tests:
                print(f"  #{t.priority_rank} {t.test_id} ({round(t.relevance_score * 100)}%)")
            if args.execute:
                print(f"Workspace checks: {execution_status.upper()}")
        return {"fail": 1, "incomplete": 2}.get(execution_status, 0)

    if args.cmd == "retrain":
        hpath = args.history_path or settings.test_history_path
        records = parse_junit_history(Path(args.junit_file)) if args.junit_file else None
        res = retrain_selection_model(
            history_path=hpath,
            junit_dir=args.junit_dir or settings.junit_reports_dir,
            model_path=args.model_out or settings.test_model_path,
            use_benchmark_history=args.use_benchmark_history,
            extra_records=records,
        )
        if args.json:
            print(json.dumps(res.model_dump(mode="json"), indent=2))
        else:
            print(
                f"Retrained model={res.model_name} ml_active={res.ml_active} "
                f"samples={res.sample_count} model_path={res.model_path}"
            )
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
