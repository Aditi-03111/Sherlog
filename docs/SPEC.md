# AEGIS (`aegis`) — Specification

> **Event / Track:** CODERED '26 · Track 01 · Problem Statement 02  
> **Team:** Veronica Protocol  
> **Product Identity:** AEGIS – Evidence-Grounded Root-Cause Intelligence for Cloud-Native Systems  
> **Primary Direction:** Root-Cause Localization (Direction 01)  
> **Major Differentiator:** Change-Aware Investigation (Direction 03)

---

## 1. Integrated Modules

1. **Aegis Investigate:** Evidence-grounded telemetry collection across Prometheus, Alertmanager, Loki, OpenTelemetry/Jaeger, Kubernetes (pods, OOMKills, events, AppsV1 rollouts), GitHub (commits, changed files, diffs, config changes, PRs, deployments), and Jenkins; temporal correlation + service dependency attribution; structured Pydantic-validated Gemini reasoning with backend citation verification, alternative hypotheses, and uncertainty reporting.
2. **Aegis Validate:** Scikit-learn test relevance prediction with explainable feature contributions and deterministic fallback; isolated sandbox execution (`pytest` + relevant `playwright`); end-to-end fix validation workflow connecting diagnosis to proposed fix, test selection, execution, and validation report (`pass` / `fail` / `incomplete`).
3. **Aegis Remediate:** Structured remediation plans with before/after config diffs, dry-run previews, impact assessments, validation status gates, explicit approve/reject decisions with operator identity and timestamps, allowlisted isolated demo execution, and immutable audit logs.

---

## 2. Core Invariants & Working Rules

1. **Strict LIVE vs. MOCK Separation:** In `MOCK_MODE=false`, unconfigured or failing collectors and LLMs must surface explicit errors/statuses and preserve successfully collected partial telemetry. Synthetic data or heuristic fallbacks are never misrepresented as live or Gemini-generated results.
2. **Evidence Grounding:** Every root-cause hypothesis links to backend-verified `ev_*` IDs; observed facts are constructed from collected `Evidence` rather than raw LLM prose; hallucinated references are stripped and flagged.
3. **Temporal Honesty:** Git commit creation timestamps are never treated as deployment timestamps; deployments occurring after incident onset or targeting unrelated services are explicitly excluded.
4. **Zero Autonomous Infrastructure Mutation:** Nothing executes automatically. Unapproved, rejected, or non-allowlisted actions are blocked and audited. Isolated tests never target production infrastructure.
5. **No Fabricated Telemetry or Benchmarks:** Unavailable tracing or logging backends yield empty spans/logs and explicit uncertainty notes. All evaluation metrics reflect observed tool outputs, including failures and trade-offs.
