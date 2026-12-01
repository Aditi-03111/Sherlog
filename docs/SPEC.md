# Veronica Protocol (`veronica_protocol`) — Specification

> **Event / Track:** CODERED '26 · Track 01 · Problem Statement 02 (Niveus Solutions / NTT DATA Google Cloud Business Unit)  
> **Repository:** `Aditi-03111/Veronica_Protocol`

---

## 1. Problem Statement (PS 02 — Verbatim)

**Title:** AI Incident Investigation for Cloud-Native Systems

> On-call engineers switch between dashboards, logs, traces and runbooks while alert storms obscure the original fault. This challenge from the NTT DATA Google Cloud Business Unit asks you to build a working Gemini-powered product that helps an engineer investigate a defined cloud-native incident faster. Choose one user, one investigation bottleneck and one measurable outcome. Support every conclusion with specific telemetry evidence and keep a human in charge of any system change. A narrow incident type with a reproducible fault-injection test is sufficient.

---

## 2. Core Challenge Requirements

1. **Gemini-powered investigation product** — Real Gemini integration for root-cause synthesis in LIVE mode (no silent mock substitution).
2. **One defined user** — Clearly scoped persona using the product during an incident.
3. **One defined investigation bottleneck** — Clearly scoped manual triage bottleneck being eliminated.
4. **One measurable outcome** — Quantifiable before/after or benchmarked investigation metric (without fabricated numbers).
5. **Evidence-backed conclusions** — Every root-cause conclusion and contributing factor must cite specific collected telemetry evidence.
6. **Human-in-the-loop control** — All system changes / remediations remain gated behind explicit human approval; nothing auto-executes.
7. **Reproducible fault-injection test** — A defined narrow cloud-native incident type with a deterministic, reproducible fault-injection test.

---

## 3. Working Rules

1. Work one phase at a time, starting with Phase 0 (audit). Never start the next phase until the user replies `"continue"`.
2. Before editing in each phase, inspect existing code and preserve working components. Do not replace the project with a new template or rewrite the frontend without a technical reason.
3. Do not mark anything complete based on README claims. Verify by reading code and running it.
4. Never fabricate telemetry, timestamps, test results, confidence values, or evaluation numbers. In LIVE mode, never silently substitute mock or synthetic evidence. Failures must surface as explicit statuses.
5. Do not weaken or delete existing tests to make the suite pass.
6. No real API keys or credentials in commits. Use `.env.example`.
7. If something in the spec is ambiguous, or a dependency (Gemini key, kind cluster, GitHub token) is unavailable in this environment, say so and propose the smallest reasonable assumption instead of inventing a stub and calling it done.

---

## 4. Proposed Narrow Scope Assumptions (Pending User Confirmation)

Because PS 02 asks the team to *"Choose one user, one investigation bottleneck and one measurable outcome"* and notes *"A narrow incident type with a reproducible fault-injection test is sufficient"*, the smallest grounded assumptions matching the existing codebase are:

- **Target User:** On-call SRE / Platform Engineer responding to a Kubernetes service alert.
- **Target Investigation Bottleneck:** Correlating noisy alert storms across Kubernetes pod/event status, Prometheus metrics, Loki logs, and recent deployments/commits during the first 5 minutes of triage.
- **Target Narrow Incident Type:** Service regression after a deployment (either **p99 latency / DB pool exhaustion** or **pod `OOMKilled` / `CrashLoopBackOff`** in a Kubernetes namespace), triggered via a reproducible fault-injection script/harness.
- **Target Measurable Outcome:** Automated Time-to-Root-Cause (measured wall-clock seconds from alert submission to cited `Report`), **100% evidence citation rate** (every conclusion references collected `Evidence` IDs), and **0 unapproved mutations**.
- **Environment Assumption:** `kind` and `helm` are not currently installed in this environment (though `docker` v29.5.3 and `kubectl` v1.34.1 are installed, and no `GEMINI_API_KEY` is currently configured). Until a live `kind` cluster / `GEMINI_API_KEY` is provided, fault-injection verification can use ephemeral local HTTP telemetry fixtures / Docker Compose services for live collector integration tests, and Gemini verification requires a real `GEMINI_API_KEY` from the user.
