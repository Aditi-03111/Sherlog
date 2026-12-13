"""Offline adaptive selection with hard cardinality and millisecond caps."""
from dataclasses import dataclass, replace
from math import ceil, isfinite

from .critical import MAX_EXACT, Planner, risk_signal


@dataclass(frozen=True)
class Result:
    selected: tuple
    deferred: tuple
    unknown: tuple
    ms: int
    score: float
    algorithm: str
    fallback: bool

    @property
    def review_required(self):
        return bool(self.deferred or self.unknown)


def pack(rows, cap, budget, mode):
    # A shortest-protected prefix attains maximum feasible protection.
    safe = sorted((r for r in rows if r[2]), key=lambda r: (r[1], -r[3], r[0]))
    rest = [r for r in rows if not r[2] and r[3] > 0]
    def order(r):
        return (-r[3], r[1], r[0])
    def density(r):
        return (-r[3]/r[1], *order(r))

    def fill(seq):
        picked, left = [], budget
        for r in seq:
            if len(picked) == cap:
                break
            if r[1] <= left:
                picked.append(r)
                left -= r[1]
        return picked

    def quality(group):
        return sum(r[2] for r in group), sum(r[3] for r in group), -sum(r[1] for r in group)

    if budget >= sum(r[1] for r in rows):
        return fill(sorted(safe, key=order) + sorted(rest, key=order))
    best = fill(safe + sorted(rest, key=density))
    if mode == "hybrid":
        for key in (order, density):
            other = fill(sorted(safe, key=key) + sorted(rest, key=key))
            best = max(best, other, key=quality)
    if mode == "dp" and budget:
        # Conservative rounding. Store backpointers as Python bit masks.
        unit = max(1, ceil(budget/256))
        width = budget//unit
        states = {0: (0, 0., 0, 0)}
        for i, (_, cost, protected, score) in enumerate(rows):
            step = ceil(cost/unit)
            if step > width:
                continue
            for j in range(width-step, -1, -1):
                if j not in states:
                    continue
                p, s, neg, mask = states[j]
                candidate = (p+protected, s+score, neg-cost, mask | (1 << i))
                if j+step not in states or candidate[:3] > states[j+step][:3]:
                    states[j+step] = candidate
        bits = max(states.values(), key=lambda x: x[:3])[3]
        best = max(best, [r for i, r in enumerate(rows) if bits >> i & 1], key=quality)
    return best


def solve(items, scores, *, files=(), coverage=None, critical=False, risk_weight=.5,
          penalty=.02, max_tests=None, budget_ms=None, algorithm="auto",
          memory_mb=64, work=250000, omit=None):
    items = sorted(items, key=lambda x: x.test_id)
    if len({x.test_id for x in items}) != len(items):
        raise ValueError("Repeated test")
    for limit in (budget_ms, max_tests):
        if limit is not None and (type(limit) is not int or limit < 0):
            raise ValueError("Invalid limit")
    if algorithm not in ("auto", "exact", "greedy", "dp", "hybrid"):
        raise ValueError("Unknown solver")
    fallback = not scores or any(scores.get(x.test_id) is None or
                                not 0 <= scores[x.test_id] <= 1 for x in items)
    rows, unknown, safe = [], [], set()
    for x in items:
        k = x.test_id
        if x.protected:
            safe.add(k)
        if not x.duration_ms or not isfinite(x.duration_ms) or x.duration_ms < 0:
            unknown.append(k)
            continue
        p = x.fallback if fallback else scores[k]
        if not 0 <= p <= 1:
            raise ValueError("Bad fallback")
        cost = ceil(x.duration_ms)
        if omit in ("dependency", "service_risk", "component_risk", "flakes"):
            x = replace(x, **{omit: 0})
        cov = (coverage or {}).get(k)
        risk = risk_signal(x, files, cov, critical)
        if omit == "defects":
            risk -= (1 if critical else .35)*.20*((x.defects or 0)+1)/((x.runs or 0)+10)
        score = p*(1+risk_weight*risk)
        if omit != "duration" and not (critical and budget_ms is None):
            score -= penalty*cost/15000
        rows.append((k, cost, int(x.protected and omit != "protection"), score))
    n = len(rows)
    cap = n if max_tests is None else min(max_tests, n)
    budget = sum(r[1] for r in rows) if budget_ms is None else budget_ms
    if algorithm == "auto":
        if not omit and n <= MAX_EXACT and 2**n <= work and 80*2**n <= memory_mb*1048576:
            algorithm = "exact"
        elif budget_ms is not None and cap == n and n*256 <= work and memory_mb >= 2:
            algorithm = "dp"
        else:
            algorithm = "hybrid" if memory_mb >= 2 else "greedy"
    if algorithm == "exact":
        if omit:
            raise ValueError("Ablations require scalable solver")
        result = Planner(items, scores, files=files, coverage=coverage, critical=critical).select(
            max_tests=max_tests, budget_ms=budget_ms, risk_weight=risk_weight, penalty=penalty)
        ids = set(result.selected)
        chosen = [r for r in rows if r[0] in ids]
    else:
        if algorithm == "dp" and cap < n:
            raise ValueError("Time-only DP")
        chosen = pack(rows, cap, budget, algorithm)
    ids = tuple(sorted(r[0] for r in chosen))
    return Result(ids, tuple(sorted(safe.difference(ids))), tuple(unknown),
                  sum(r[1] for r in chosen), float(sum(r[3] for r in chosen)), algorithm, fallback)
