"""Exact small-catalog planner. No production hooks or execution side effects."""
from dataclasses import dataclass
from math import ceil, isfinite
from typing import Mapping

import numpy as np


@dataclass(frozen=True)
class Decision:
    selected: tuple[str, ...]
    deferred_protected: tuple[str, ...]
    unknown_duration: tuple[str, ...]
    omitted_optional: tuple[str, ...]
    estimated_ms: int
    mass_fraction: float | None
    target_met: bool | None
    used_fallback: bool

    @property
    def review_required(self):
        return bool(self.deferred_protected or self.unknown_duration or self.target_met is False)


def risk_signal(item, files, coverage, critical):
    """Only static coverage, observable change paths, graph and prior confirmed hits."""
    hints = {f.replace(chr(92), "/").split("/")[-1].split(".")[0].lower()
             for f in (files or [])}
    if any(f.startswith("infra/") for f in (files or [])):
        hints.add("configuration")
    match = bool(hints.intersection(coverage or ()))
    # Neutral prior for new tests. Flakes do not contribute to confirmed defects.
    n, bugs, flakes = item.runs or 0, item.defects or 0, item.flakes or 0
    if min(n, bugs, flakes) < 0 or bugs + flakes > n:
        raise ValueError("Inconsistent previous counts")
    impact = (.38 * match + .16 * bool(item.service_risk)
              + .10 * bool(item.component_risk) + .16 * bool(item.dependency)
              + .20 * (bugs + 1) / (n + 10))
    return (1.0 if critical else .35) * impact - .10 * flakes / (n + 10)


def subset_sums(values):
    result = np.zeros(1 << len(values), dtype=float)
    for i, value in enumerate(values):
        size = 1 << i
        result[size:2*size] = result[:size] + value
    return result


MAX_EXACT = 18


class Planner:
    """Enumerate feasible subsets once for all objectives on a single commit."""

    def __init__(self, items, predictions: Mapping | None, *, files=(), coverage=None,
                 critical=False):
        roster = sorted(items, key=lambda t: t.test_id)
        self.ids = {t.test_id for t in roster}
        if len(self.ids) != len(roster):
            raise ValueError("Duplicate test identifier")
        self.critical = critical
        self.protected = {t.test_id for t in roster if t.protected}
        self.fallback = not predictions or any(
            predictions.get(k) is None or not 0 <= predictions[k] <= 1 for k in self.ids)
        self.unknown = {t.test_id for t in roster if t.duration_ms is None
                        or not isfinite(t.duration_ms) or t.duration_ms <= 0}
        self.keys, times, probabilities, impacts = [], [], [], []
        self.total = 0.0
        for item in roster:
            key = item.test_id
            value = item.fallback if self.fallback else predictions[key]
            if not 0 <= value <= 1:
                raise ValueError("Invalid score")
            self.total += value
            if key in self.unknown:
                continue
            self.keys.append(key)
            times.append(ceil(item.duration_ms))
            probabilities.append(value)
            risk = risk_signal(item, files, (coverage or {}).get(key), critical)
            impacts.append(value * risk)
        if len(self.keys) > MAX_EXACT:
            raise ValueError("Exact planner supports up to 18 costed tests")
        self.cost = subset_sums(times)
        self.count = subset_sums([1] * len(times))
        self.safe = subset_sums([int(k in self.protected) for k in self.keys])
        self.mass = subset_sums(probabilities)
        self.impact = subset_sums(impacts)

    def select(self, *, max_tests=None, budget_ms=None, objective="balanced",
               recall_target=.90, risk_weight=.5, penalty=.02):
        for limit in (max_tests, budget_ms):
            if limit is not None and (type(limit) is not int or limit < 0):
                raise ValueError("Limits must be nonnegative integers")
        if not 0 <= recall_target <= 1 or not all(
            isfinite(w) and w >= 0 for w in (risk_weight, penalty)
        ):
            raise ValueError("Invalid policy parameter")
        feasible = np.ones(len(self.mass), dtype=bool)
        if max_tests is not None:
            feasible &= self.count <= max_tests
        if budget_ms is not None:
            feasible &= self.cost <= budget_ms
        feasible &= self.safe == self.safe[feasible].max()
        met = None
        score = self.mass
        if objective == "min_cost":
            hits = feasible & (self.mass + 1e-12 >= recall_target * self.total)
            met = bool(hits.any() and (self.total > 0 or recall_target == 0))
            if met:
                feasible = hits & (self.cost == self.cost[hits].min())
        elif objective in ("risk", "balanced"):
            score = self.mass + risk_weight * self.impact
            if objective == "balanced" and not (self.critical and budget_ms is None):
                score = score - penalty * self.cost / 15000
        elif objective != "expected":
            raise ValueError("Unknown objective")
        feasible &= score == score[feasible].max()
        feasible &= self.cost == self.cost[feasible].min()
        index = int(np.flatnonzero(feasible)[0])
        # Stable subset encoding by sorted ID. This is a set, not a launch order.
        selected = tuple(k for i, k in enumerate(self.keys) if index & (1 << i))
        deferred = self.protected.difference(selected)
        optional = self.ids.difference(selected, self.protected, self.unknown)
        return Decision(selected, tuple(sorted(deferred)), tuple(sorted(self.unknown)),
                        tuple(sorted(optional)), int(self.cost[index]),
                        float(self.mass[index] / self.total) if self.total else None,
                        met, self.fallback)
