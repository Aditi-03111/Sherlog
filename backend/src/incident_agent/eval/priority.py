"""Opt-in, offline test prioritization. No runner, database or production hooks."""
from dataclasses import dataclass
from math import ceil, isfinite
from typing import Mapping

from ..validate.features import is_high_risk_change

CRITICAL_SERVICES = {"checkout", "payments", "postgres"}
CRITICAL_COMPONENTS = {"state", "contract"}


@dataclass(frozen=True)
class Signal:
    test_id: str
    duration_ms: float | None
    fallback: float
    service_risk: bool = False
    component_risk: bool = False
    dependency: bool = False
    runs: int = 0
    defects: int = 0
    flakes: int = 0
    protected: bool = False


@dataclass(frozen=True)
class Plan:
    selected: tuple[str, ...]
    estimated_ms: int
    deferred_critical: tuple[str, ...]
    unknown_duration: tuple[str, ...]
    used_fallback: bool
    scores: dict[str, float]


def signal(test, request, coverage, previous, fallback):
    """previous = (completed runs, confirmed defect hits, known flaky failures)."""
    direct = set(request.affected_services) & set(test.services)
    dependency = bool((set(request.dependent_services) - set(request.affected_services))
                      & set(test.services))
    important = bool(direct & CRITICAL_SERVICES)
    component = bool(set(coverage) & CRITICAL_COMPONENTS)
    severity = getattr(request.incident_severity, "value", request.incident_severity)
    protected = (
        is_high_risk_change(request.changed_files, request.code_change_metadata)
        or (severity == "critical" and bool(direct or dependency))
        or (severity == "high" and important and component)
    )
    return Signal(test.test_id, test.estimated_duration_ms, fallback, important,
                  component, dependency, *previous, protected)


def prioritize(items, predictions: Mapping[str, float] | None, *, max_tests=None,
               budget_ms=None, risk_weight=.2, cost_weight=.1):
    """Exact 0/1 packing for a small roster. No estimates are inferred from outcomes."""
    for limit in (max_tests, budget_ms):
        if limit is not None and (type(limit) is not int or limit < 0):
            raise ValueError("Budget must be a nonnegative integer")
    if not all(isfinite(x) and x >= 0 for x in (risk_weight, cost_weight)):
        raise ValueError("Invalid weight")
    roster = sorted(items, key=lambda x: x.test_id)
    ids = {t.test_id for t in roster}
    if len(ids) != len(roster):
        raise ValueError("Duplicate test ID")
    fallback = not predictions or any(
        k not in predictions or predictions[k] is None or not 0 <= predictions[k] <= 1
        for k in ids
    )
    unknown, scores, costs = [], {}, {}
    protected = {t.test_id for t in roster if t.protected}
    for t in roster:
        if min(t.runs, t.defects, t.flakes) < 0 or t.defects + t.flakes > t.runs:
            raise ValueError("Invalid historical counts")
        if t.duration_ms is None or not isfinite(t.duration_ms) or t.duration_ms <= 0:
            unknown.append(t.test_id)
            continue
        ms = ceil(t.duration_ms)
        costs[t.test_id] = ms
        p = t.fallback if fallback else predictions[t.test_id]
        if not 0 <= p <= 1:
            raise ValueError("Invalid fallback score")
        risk = (.4*t.service_risk + .25*t.component_risk + .35*t.dependency)
        history = (t.defects - t.flakes) / (t.runs + 10)
        scores[t.test_id] = p + risk_weight*(risk + history) - cost_weight*ms/15000

    # State value is (protected count, total utility, selected IDs). Sorted
    # input makes exact ties deterministic. Keep one best subset per size/cost.
    states = {(0, 0): (0, 0.0, ())}
    for key, utility in scores.items():
        if utility <= 0 and key not in protected:
            continue
        for (count, cost), (safe, total, chosen) in list(states.items()):
            new_cost = cost + costs[key]
            if (max_tests is not None and count >= max_tests) or (
                budget_ms is not None and new_cost > budget_ms
            ):
                continue
            index = (count + 1, new_cost)
            option = (safe + int(key in protected), total + utility, chosen + (key,))
            if index not in states or option[:2] > states[index][:2]:
                states[index] = option
    (_, cost), (_, _, chosen) = max(
        states.items(), key=lambda pair: (*pair[1][:2], -pair[0][1], -pair[0][0]))
    ordered = tuple(sorted(chosen, key=lambda k: (k not in protected, -scores[k], k)))
    return Plan(ordered, cost, tuple(sorted(protected.difference(chosen))),
                tuple(unknown), bool(fallback), scores)
