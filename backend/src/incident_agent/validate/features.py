"""Explainable feature extraction for ML-based regression test selection."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

from ..models import CandidateTest, TestHistoryRecord, TestSelectionRequest

FEATURE_NAMES: tuple[str, ...] = (
    "file_overlap_score",
    "service_match",
    "dependency_match",
    "component_token_jaccard",
    "historical_fail_rate",
    "recent_failure_flag",
    "co_failure_rate",
    "high_risk_change",
    "incident_risk_score",
    "ui_relevance",
    "duration_log_ms",
)

_SEVERITY_RISK: dict[str, float] = {
    "critical": 1.0,
    "high": 0.75,
    "medium": 0.5,
    "low": 0.25,
    "info": 0.1,
}

_HIGH_RISK_PATTERNS = (
    ".github/workflows",
    "pyproject.toml",
    "requirements",
    "dockerfile",
    "incident_agent/models/",
    "incident_agent/config.py",
    "incident_agent/security.py",
    "incident_agent/main.py",
    "incident_agent/api/",
)

_UI_PATH_PATTERNS = ("frontend/", ".html", ".css", ".js", "/ui")
_UI_SERVICES = {"frontend", "ui", "web", "workbench", "console", "edge-gateway"}


def _tokenize(text: str) -> set[str]:
    tokens = {
        tok
        for tok in re.split(r"[^a-z0-9]+", text.lower())
        if tok and len(tok) > 1 and tok not in {"py", "test", "tests", "src", "backend", "incident", "agent"}
    }
    return tokens


def _stem(path: str) -> str:
    leaf = path.replace("\\", "/").split("/")[-1].lower()
    if leaf.endswith(".py"):
        leaf = leaf[:-3]
    if leaf.startswith("test_"):
        leaf = leaf[5:]
    return leaf


def is_high_risk_change(
    changed_files: list[str], metadata: dict[str, Any] | None = None
) -> bool:
    """Return True if changes touch core schemas, CI/build configs, or entrypoints."""
    if metadata and metadata.get("high_risk"):
        return True
    for cf in changed_files:
        low = cf.replace("\\", "/").lower()
        if any(pat in low for pat in _HIGH_RISK_PATTERNS):
            return True
    return False


def is_ui_relevant_change(request: TestSelectionRequest) -> bool:
    """Return True only when browser/frontend validation is relevant to the change."""
    for cf in request.changed_files:
        low = cf.replace("\\", "/").lower()
        if any(pat in low for pat in _UI_PATH_PATTERNS):
            return True
    for item in [*request.affected_services, *request.changed_components]:
        if item.strip().lower() in _UI_SERVICES:
            return True
    meta = request.code_change_metadata or {}
    return bool(meta.get("ui_affected"))


@dataclass
class HistoryIndex:
    """Pre-aggregated test failure statistics for fast feature extraction."""

    total_runs: dict[str, int] = field(default_factory=dict)
    fail_runs: dict[str, int] = field(default_factory=dict)
    last_failed: dict[str, bool] = field(default_factory=dict)
    co_total: dict[tuple[str, str], int] = field(default_factory=dict)
    co_fail: dict[tuple[str, str], int] = field(default_factory=dict)

    @classmethod
    def from_records(cls, records: list[TestHistoryRecord]) -> "HistoryIndex":
        idx = cls()
        ordered = sorted(records, key=lambda r: r.timestamp)
        for rec in ordered:
            tid = rec.test_id
            failed = rec.outcome in ("failed", "error")
            idx.total_runs[tid] = idx.total_runs.get(tid, 0) + 1
            if failed:
                idx.fail_runs[tid] = idx.fail_runs.get(tid, 0) + 1
            idx.last_failed[tid] = failed

            keys = {_stem(f) for f in rec.changed_files if _stem(f)}
            keys.update(s.strip().lower() for s in rec.affected_services if s.strip())
            for key in keys:
                pair = (tid, key)
                idx.co_total[pair] = idx.co_total.get(pair, 0) + 1
                if failed:
                    idx.co_fail[pair] = idx.co_fail.get(pair, 0) + 1
        return idx


def extract_feature_vector(
    candidate: CandidateTest,
    request: TestSelectionRequest,
    history: HistoryIndex,
) -> tuple[list[float], dict[str, float], list[str]]:
    """Compute explainable ML features and human-readable reasons for ``candidate``."""
    reasons: list[str] = []

    changed_norm = [f.replace("\\", "/").lower() for f in request.changed_files]
    changed_stems = {_stem(f) for f in changed_norm if _stem(f)}
    test_stem = _stem(candidate.test_id.split("::")[0])
    source_norm = [s.replace("\\", "/").lower() for s in candidate.source_files]

    # 1. File / module overlap
    file_overlap = 0.0
    matched_files: list[str] = []
    for cf, c_stem in zip(changed_norm, [_stem(f) for f in changed_norm], strict=False):
        if any(cf == sf or cf.endswith(sf) or sf.endswith(cf) for sf in source_norm):
            file_overlap = 1.0
            matched_files.append(cf)
        elif c_stem and (c_stem in test_stem or test_stem in c_stem):
            file_overlap = max(file_overlap, 0.85)
            matched_files.append(cf)
    if matched_files:
        reasons.append(f"Direct file/module match: {', '.join(dict.fromkeys(matched_files[:3]))}")

    # 2. Affected service / component match & incident dependency match
    req_services = {s.strip().lower() for s in [*request.affected_services, *request.changed_components] if s.strip()}
    cand_services = {s.strip().lower() for s in candidate.services if s.strip()}
    matched_svcs = sorted(req_services & cand_services)
    service_match = 1.0 if matched_svcs else 0.0
    if matched_svcs:
        reasons.append(f"Covers affected service/component: {', '.join(matched_svcs)}")

    dep_services = {s.strip().lower() for s in request.dependent_services if s.strip()} - req_services
    matched_deps = sorted(dep_services & cand_services)
    dependency_match = 1.0 if matched_deps else 0.0
    if matched_deps:
        reasons.append(f"Covers downstream dependent service: {', '.join(matched_deps)}")

    # 3. Token Jaccard similarity across paths, components, root-cause hypotheses, and tags
    req_tokens = set()
    for txt in [
        *request.changed_files,
        *request.changed_components,
        *request.affected_services,
        *request.root_cause_keywords,
    ]:
        req_tokens.update(_tokenize(txt))
    cand_tokens = set()
    for txt in [candidate.test_id, *candidate.source_files, *candidate.services, *candidate.tags]:
        cand_tokens.update(_tokenize(txt))
    union = req_tokens | cand_tokens
    token_jaccard = round(len(req_tokens & cand_tokens) / len(union), 4) if union else 0.0
    if token_jaccard >= 0.15 and not matched_files and not matched_svcs:
        reasons.append(f"Incident/component token similarity ({token_jaccard:.2f})")

    # 4. Historical failure rate
    tot = history.total_runs.get(candidate.test_id, 0)
    fails = history.fail_runs.get(candidate.test_id, 0)
    hist_fail_rate = round(fails / tot, 4) if tot > 0 else 0.0
    if hist_fail_rate > 0:
        reasons.append(f"Historical failure rate {hist_fail_rate:.0%} ({fails}/{tot} runs)")

    # 5. Previous / recent failure flag
    prev_set = {p.strip() for p in request.previous_failures}
    recent_failure = 1.0 if (
        candidate.test_id in prev_set or history.last_failed.get(candidate.test_id, False)
    ) else 0.0
    if recent_failure > 0:
        reasons.append("Failed in previous/recent test execution")

    # 6. Co-failure rate with the currently changed files/services
    co_keys = changed_stems | req_services
    co_t = 0
    co_f = 0
    for key in co_keys:
        co_t += history.co_total.get((candidate.test_id, key), 0)
        co_f += history.co_fail.get((candidate.test_id, key), 0)
    co_failure_rate = round(co_f / co_t, 4) if co_t > 0 else 0.0
    if co_failure_rate > 0:
        reasons.append(f"Co-failed {co_failure_rate:.0%} when overlapping files/services changed")

    # 7. High-risk change flag
    high_risk = 1.0 if is_high_risk_change(request.changed_files, request.code_change_metadata) else 0.0
    if high_risk > 0:
        reasons.append("High-risk core/config/CI change detected")

    # 8. Incident-aware risk score (severity + Git change magnitude + hypothesis tag match)
    sev_val = (
        request.incident_severity.value
        if hasattr(request.incident_severity, "value")
        else str(request.incident_severity or "").lower()
    )
    sev_score = _SEVERITY_RISK.get(sev_val, 0.35 if request.incident_report_id else 0.0)
    raw_mag = float((request.code_change_metadata or {}).get("change_magnitude") or 0.0)
    mag_boost = min(0.3, raw_mag / 500.0) if raw_mag > 0 else 0.0
    hyp_tokens = {_tokenize_item for txt in request.root_cause_keywords for _tokenize_item in _tokenize(txt)}
    hyp_hit = 0.25 if (hyp_tokens & cand_tokens) and (service_match or dependency_match or file_overlap) else 0.0
    incident_risk_score = round(min(1.0, sev_score * 0.65 + mag_boost + hyp_hit), 4)
    if hyp_hit > 0:
        reasons.append("Aligned with Aegis Investigate root-cause hypothesis")

    # 9. UI / Playwright relevance
    ui_change = is_ui_relevant_change(request)
    ui_relevance = 1.0 if (candidate.runner == "playwright" and ui_change) else 0.0
    if ui_relevance > 0:
        reasons.append("Browser/UI files or frontend service affected")

    # 10. Duration log
    duration_log = round(math.log1p(max(1.0, candidate.estimated_duration_ms)), 4)

    vec = [
        file_overlap,
        service_match,
        dependency_match,
        token_jaccard,
        hist_fail_rate,
        recent_failure,
        co_failure_rate,
        high_risk,
        incident_risk_score,
        ui_relevance,
        duration_log,
    ]
    feature_map = dict(zip(FEATURE_NAMES, vec, strict=True))
    return vec, feature_map, reasons
