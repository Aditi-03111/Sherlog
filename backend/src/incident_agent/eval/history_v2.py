"""Version 2 synthetic replay. Offline only; no production store or model writes."""
import hashlib
import json
import random
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import pvariance

from ..models import CandidateTest, TestHistoryRecord, TestSelectionRequest
from ..validate.features import FEATURE_NAMES, HistoryIndex, extract_feature_vector
from ..validate.selector import DeterministicTestSelector
from .frozen_catalog import default_test_catalog

SEED = 260213
SIZES = {"train": 400, "validation": 100, "test": 200}
ROOT = Path("docs/selector/v2")
# Provider -> potential consumers. These are simulated contracts, not live topology.
GRAPH = {
    "postgres": ["payments", "checkout", "api"],
    "redis": ["checkout", "api"],
    "payments": ["checkout", "checkout-worker"],
    "checkout": ["api", "checkout-worker"],
    "checkout-worker": ["api"],
    "gemini": ["llm", "api"],
    "llm": ["api"],
    "jaeger": ["api"],
    "api": ["edge-gateway", "frontend"],
    "edge-gateway": ["frontend"],
    "frontend": [],
}
KINDS = ("single", "multi", "downstream", "new_module", "infrastructure",
         "refactor", "flaky", "environment", "accumulation", "recovery")
WEIGHTS = (24, 14, 12, 10, 8, 10, 5, 4, 8, 5)
PARTS = ("contract", "state", "latency", "configuration")
COVERAGE = {
    "collectors": ["latency", "configuration"],
    "agent": ["contract", "state"],
    "llm": ["contract", "latency"],
    "api": ["contract", "configuration"],
    "store": ["state", "configuration"],
    "memory": ["state"],
    "reporting": ["contract"],
    "fault-injection": ["latency", "state"],
    "security": ["configuration", "contract"],
    "correlation": ["latency", "contract"],
    "playwright": ["contract", "latency"],
}


def catalog():
    tests = {}
    for t in default_test_catalog():
        tests[t.test_id] = dict(candidate=t.model_dump(), introduced=0,
                                coverage=COVERAGE[t.tags[0]])
    for at, service, part in [(80, "payments", "state"), (250, "redis", "latency"),
                              (430, "checkout", "contract"), (540, "frontend", "configuration")]:
        tid = f"synthetic::{service}_{part}"
        t = CandidateTest(test_id=tid, target=tid, services=[service], tags=["synthetic"],
                          source_files=[f"services/{service}/{part}.py"],
                          estimated_duration_ms=800)
        tests[tid] = dict(candidate=t.model_dump(), introduced=at, coverage=[part])
    return tests


def signature(c):
    return tuple(sorted(c["changed_files"])), tuple(sorted(c["affected_services"]))


def generate(seed=SEED):
    tests = catalog()
    commits, defects, past = [], {}, set()
    history = Counter()
    for block, (split, size) in enumerate(SIZES.items()):
        rng = random.Random(seed + block)
        active, seen = {}, set()
        # Independent defect episodes per split. Only frozen training history crosses boundaries.
        prior = history.copy()
        for _ in range(size):
            n = len(commits)
            sha = hashlib.sha1(f"v2-{seed}-{n}".encode()).hexdigest()
            kind = rng.choices(KINDS, WEIGHTS)[0]
            if kind == "recovery" and not active:
                kind = "single"
            closed = []
            if kind == "recovery":
                key = rng.choice(sorted(active))
                closed = active.pop(key)
                for did in closed:
                    defects[did]["resolved_by"] = sha
                service, part = key
            elif kind == "accumulation" and active:
                service, part = rng.choice(sorted(active))
            else:
                service = rng.choice([s for s in GRAPH if GRAPH[s] or kind != "downstream"])
                part = rng.choice(PARTS)
            if kind == "infrastructure":
                part = "configuration"
            services = [service]
            if kind == "multi":
                services.append(rng.choice([s for s in GRAPH if s != service]))
            edges = [[s, d] for s in services for d in GRAPH[s] if d not in services
                     and rng.random() < .65]
            if kind == "downstream" and not edges:
                edges = [[service, rng.choice(GRAPH[service])]]
            deps = sorted({d for _, d in edges})
            files = []
            for s in services:
                paths = sorted({p for item in tests.values() if item["introduced"] <= n
                                and s in item["candidate"]["services"]
                                for p in item["candidate"]["source_files"]})
                if kind == "infrastructure":
                    path = f"infra/{s}/{rng.choice(['deployment', 'limits', 'routing'])}.yaml"
                elif kind == "new_module":
                    path = f"modules/{s}/adapter_{n}.py"
                else:
                    path = rng.choice(paths) if paths and rng.random() < .55 else f"services/{s}/{part}.py"
                files.append(path)
            if kind != "infrastructure" and rng.random() < .32:
                files.append(f"services/{service}/{rng.choice(PARTS)}.py")
            files = sorted(set(files))
            # Avoid any cross-partition input signature duplicates.
            if rng.random() < .15 or (tuple(files), tuple(sorted(services))) in past:
                prefix = "infra" if kind == "infrastructure" else "services"
                # Add a related configuration edit, using the same vocabulary in all splits.
                options = [f"{prefix}/{service}/{area}_{zone}.yaml"
                           for area in ("limits", "routes", "retries", "pool", "timeouts")
                           for zone in ("worker", "api", "regional", "batch", "default")]
                rng.shuffle(options)
                for extra in options:
                    proposed = sorted(set(files + [extra]))
                    if (tuple(proposed), tuple(sorted(services))) not in past:
                        files = proposed
                        break
            severity = rng.choices(["low", "medium", "high", "critical"], [35, 38, 20, 7])[0]
            magnitude = rng.randint(2, 240)
            spread = {"low": .20, "medium": .40, "high": .65, "critical": .85}[severity]
            impacted = services + [d for d in deps if kind == "downstream" or rng.random() < spread]
            fault_key = (service, part)
            debt = len(active.get(fault_key, []))
            inject = kind in ("downstream", "accumulation") or (
                kind not in ("refactor", "recovery", "environment", "flaky")
                and rng.random() < .12 + magnitude / 1200 + .16 * debt / (1 + debt)
            )
            if inject:
                did = f"D{n}"
                defects[did] = dict(opened_by=sha, service=service, component=part,
                                    resolved_by=None)
                active.setdefault(fault_key, []).append(did)
            relevant_defects = active.get(fault_key, []) if kind != "refactor" else []
            c = dict(commit_sha=sha, index=n, split=split, scenario=kind,
                     timestamp=(datetime(2026, 1, 1, tzinfo=timezone.utc)
                                + timedelta(hours=6*n)).isoformat(),
                     changed_files=files, affected_services=services, dependencies=edges,
                     incident_severity=severity, change_magnitude=magnitude,
                     component=part, impacted_services=impacted, previous_open_defects=debt + len(closed),
                     injected=f"D{n}" if inject else None, resolved=closed, runs=[])
            live = [tid for tid, spec in tests.items() if spec["introduced"] <= n]
            noisy = rng.choice(live)
            for tid in live:
                spec = tests[tid]
                test = spec["candidate"]
                covers = bool(set(test["services"]) & set(impacted)) and part in spec["coverage"]
                relevant = covers and (kind != "refactor" or rng.random() < .30)
                associated = list(relevant_defects) if covers else []
                runs, failures, flakes, bugs = (prior[tid, k] for k in range(4))
                flaky = .008 + .055 * (test["runner"] == "playwright") + .12 * flakes / (runs + 8)
                if kind == "environment" and (tid == noisy or rng.random() < .35):
                    outcome, cause = "error", "environment"
                elif associated and rng.random() < 1 - .42 ** len(associated):
                    outcome, cause = "failed", "defect"
                elif (kind == "flaky" and tid == noisy) or rng.random() < flaky:
                    outcome, cause = "failed", "flake"
                else:
                    outcome, cause = "passed", "clean"
                c["runs"].append(dict(test_id=tid, outcome=outcome, cause=cause,
                    duration_ms=max(1, round(test["estimated_duration_ms"] * rng.lognormvariate(0,.25))),
                    previous_runs=runs, previous_failures=failures, previous_flakes=flakes,
                    historical_failure_rate=failures / runs if runs else 0.0,
                    defect_history=bugs, associated_defects=associated, regression_relevant=relevant))
                if split == "train":
                    prior[tid, 0] += 1
                    prior[tid, 1] += outcome != "passed"
                    prior[tid, 2] += cause == "flake"
                    prior[tid, 3] += cause == "defect"
            commits.append(c)
            seen.add(signature(c))
        past.update(seen)
        if split == "train":
            history = prior
    return dict(version=2, seed=seed, topology=GRAPH, tests=tests, defects=defects, commits=commits)


def request(c):
    return TestSelectionRequest(changed_files=c["changed_files"],
        affected_services=c["affected_services"],
        dependent_services=sorted({d for _, d in c["dependencies"]}),
        incident_severity=c["incident_severity"],
        code_change_metadata={"change_magnitude": c["change_magnitude"]})


def records(c):
    return [TestHistoryRecord(test_id=r["test_id"], commit_sha=c["commit_sha"],
            timestamp=c["timestamp"], changed_files=c["changed_files"],
            affected_services=c["affected_services"], outcome=r["outcome"],
            duration_ms=r["duration_ms"]) for r in c["runs"]]


def batches(data):
    """Yield pre-commit feature vectors, relevance, and the actual fallback decisions."""
    index = HistoryIndex()
    rule = DeterministicTestSelector()
    tests = {k: CandidateTest.model_validate(v["candidate"]) for k, v in data["tests"].items()}
    for c in data["commits"]:
        req = request(c)
        candidates = [tests[r["test_id"]] for r in c["runs"]]
        picked = rule.select(candidates, req, index)
        vectors = [extract_feature_vector(t, req, index)[0] for t in candidates]
        yield c, vectors, [int(r["regression_relevant"]) for r in c["runs"]], {
            t.test_id for t in picked.selected_tests}
        if c["split"] == "train":
            delta = HistoryIndex.from_records(records(c))
            index.last_failed.update(delta.last_failed)
            for name in ("total_runs", "fail_runs", "co_total", "co_fail"):
                table = getattr(index, name)
                for k, value in getattr(delta, name).items():
                    table[k] = table.get(k, 0) + value


def check(condition, message):
    if not condition:
        raise ValueError(message)


def validate(data):
    check(data["tests"] == catalog() and data["topology"] == GRAPH, "invalid catalog")
    expected = [s for s, count in SIZES.items() for _ in range(count)]
    check(len(data["commits"]) == len(expected), "invalid size")
    owners, ids, known, active, counters, stats = {}, set(), set(), {}, Counter(), {}
    last, split = None, None
    for n, c in enumerate(data["commits"]):
        sha = c["commit_sha"]
        stamp = datetime.fromisoformat(c["timestamp"])
        check(c["index"] == n and c["split"] == expected[n] and sha not in ids
              and (last is None or stamp > last), "invalid chronology or duplicate commit")
        last = stamp
        ids.add(sha)
        if split != c["split"]:
            split = c["split"]
            active = {}
            stats[split] = Counter()
        check(owners.setdefault(signature(c), split) == split, "repeated change across splits")
        check(c["changed_files"] and c["affected_services"] and c["scenario"] in KINDS,
              "invalid scenario")
        for src, dst in c["dependencies"]:
            check(src in c["affected_services"] and dst in GRAPH[src], "invalid edge")
        check(set(c["affected_services"]) <= set(c["impacted_services"]) <= (
            set(c["affected_services"]) | {dst for _, dst in c["dependencies"]}), "invalid impact")
        key = (c["affected_services"][0], c["component"])
        check(c["previous_open_defects"] == len(active.get(key, [])), "incorrect debt")
        if c["resolved"]:
            check(c["resolved"] == active.pop(key, []), "invalid recovery")
            for did in c["resolved"]:
                check(data["defects"][did]["resolved_by"] == sha, "bad resolution")
        if c["injected"]:
            did = c["injected"]
            d = data["defects"][did]
            check(did not in known and d["opened_by"] == sha and
                  (d["service"], d["component"]) == key, "invalid injection")
            known.add(did)
            active.setdefault(key, []).append(did)
        eligible = {k for k, spec in data["tests"].items() if spec["introduced"] <= n}
        check(len(c["runs"]) == len(eligible) and {r["test_id"] for r in c["runs"]} == eligible,
              "missing, duplicate or premature test")
        for r in c["runs"]:
            tid = r["test_id"]
            check(type(r["regression_relevant"]) is bool and r["duration_ms"] > 0
                  and {"environment":"error", "clean":"passed", "defect":"failed",
                       "flake":"failed"}.get(r["cause"]) == r["outcome"], "invalid execution")
            check(set(r["associated_defects"]) <= set(active.get(key, [])) and
                  (r["cause"] != "defect" or (r["associated_defects"] and r["regression_relevant"])),
                  "unlinked failure")
            for col in ("previous_runs", "previous_failures", "previous_flakes", "defect_history"):
                check(r[col] == counters[tid, col], "history leakage")
            check(r["historical_failure_rate"] == r["previous_failures"] / max(1,r["previous_runs"]),
                  "incorrect rate")
            if split == "train":
                counters[tid,"previous_runs"] += 1
                counters[tid,"previous_failures"] += r["outcome"] != "passed"
                counters[tid,"previous_flakes"] += r["cause"] == "flake"
                counters[tid,"defect_history"] += r["cause"] == "defect"
    check(known == set(data["defects"]), "orphan defects")
    check({d["resolved_by"] for d in data["defects"].values() if d["resolved_by"]}
          == {c["commit_sha"] for c in data["commits"] if c["resolved"]}, "orphan recovery")
    return stats


def summarize(data):
    stats = validate(data)
    vectors = {s: [] for s in SIZES}
    for c, x, labels, selected in batches(data):
        split = c["split"]
        vectors[split].extend(x)
        counts = stats[split]
        counts["commits"] += 1
        counts[c["scenario"]] += 1
        counts["injections"] += int(bool(c["injected"]))
        counts["severity_" + c["incident_severity"]] += 1
        for r, y in zip(c["runs"], labels, strict=True):
            counts["rows"] += 1
            counts["relevant"] += y
            counts["irrelevant"] += 1 - y
            counts["outcome_" + r["outcome"]] += 1
            counts["cause_" + r["cause"]] += 1
            counts["relevant_pass"] += y and r["outcome"] == "passed"
            counts["irrelevant_nonpass"] += not y and r["outcome"] != "passed"
            counts["relevant_unselected"] += y and r["test_id"] not in selected
            counts["irrelevant_selected"] += not y and r["test_id"] in selected
    result = {}
    training_files = {p for c in data["commits"] if c["split"] == "train" for p in c["changed_files"]}
    for s, counts in stats.items():
        groups = [c for c in data["commits"] if c["split"] == s]
        runs = [r for c in groups for r in c["runs"]]
        variance = {k: round(pvariance(col), 9)
                    for k, col in zip(FEATURE_NAMES, zip(*vectors[s], strict=False), strict=True)}
        check(all(counts[k] for k in (*KINDS, "relevant_pass", "irrelevant_nonpass",
                                     "relevant_unselected", "irrelevant_selected")), "missing diversity")
        check(variance["dependency_match"] > .01 and variance["incident_risk_score"] > .01,
              "insufficient feature variation")
        result[s] = dict(counts=counts, feature_variance=variance,
            unique_inputs=len({signature(c) for c in groups}),
            files_not_in_training=len({p for c in groups for p in c["changed_files"]}-training_files),
            positive_fraction=round(counts["relevant"]/counts["rows"], 6),
            history={name: dict(min=min(r[name] for r in runs), max=max(r[name] for r in runs),
                                distinct=len({r[name] for r in runs}))
                     for name in ("previous_failures","historical_failure_rate",
                                  "previous_flakes","defect_history")})
    return result


def encode(data):
    return (json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)+"\n").encode()


def main():
    data = generate()
    summary = summarize(data)
    raw = encode(data)
    metadata = dict(version=2, seed=SEED, source="synthetic catalog replay; no production data",
                    generator="incident_agent.eval.history_v2", sha256=hashlib.sha256(raw).hexdigest(),
                    scenario_weights=dict(zip(KINDS, WEIGHTS, strict=False)), split_seeds={
                        s: SEED+i for i,s in enumerate(SIZES)}, splits=summary)
    ROOT.mkdir(parents=True, exist_ok=True)
    (ROOT/"history.json").write_bytes(raw)
    (ROOT/"metadata.json").write_bytes((json.dumps(metadata, indent=2)+"\n").encode())
    for split, values in summary.items():
        print(split, values["counts"], values["feature_variance"], values["history"])


if __name__ == "__main__":
    main()
