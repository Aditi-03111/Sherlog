/* AEGIS — SRE Incident Workbench Logic */

(() => {
  "use strict";

  // -------------------------------------------------------------------------
  // State
  // -------------------------------------------------------------------------
  const state = {
    currentReport: null,
    apiToken: "",
    validatingReportId: null,
    executingReportId: null,
    activeTab: "investigate",
    reportsPage: { total: 0, limit: 20, offset: 0, items: [] },
    previewMode: "markdown", // "markdown" | "json"
    previewContent: "",
    previewFilename: "report.md",
  };

  function applyPresetToForm(sourceEl) {
    const form = $("#investigate-form");
    $("#incident-title").value = sourceEl.dataset.presetTitle || "";
    $("#incident-service").value = sourceEl.dataset.presetService || "";
    $("#incident-namespace").value = sourceEl.dataset.presetNamespace || "";
    $("#incident-description").value = sourceEl.dataset.presetDescription || "";
    if ($("#incident-timestamp")) {
      $("#incident-timestamp").value = sourceEl.dataset.presetTimestamp || "";
    }
    const sev = sourceEl.dataset.presetSeverity || "high";
    const radio = form.querySelector(`input[name="severity"][value="${sev}"]`);
    if (radio) radio.checked = true;
    clearFormFeedback();
  }

  // -------------------------------------------------------------------------
  // DOM Helpers (XSS-safe: never use innerHTML for dynamic values)
  // -------------------------------------------------------------------------
  const $ = (sel) => document.querySelector(sel);

  function el(tag, attrs = {}, children = []) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined) continue;
      if (k === "className") node.className = v;
      else if (k === "textContent") node.textContent = v;
      else if (k === "dataset") Object.assign(node.dataset, v);
      else node.setAttribute(k, String(v));
    }
    for (const child of Array.isArray(children) ? children : [children]) {
      if (child === null || child === undefined) continue;
      node.append(typeof child === "string" ? document.createTextNode(child) : child);
    }
    return node;
  }

  const dateFormatter = new Intl.DateTimeFormat(undefined, {
    dateStyle: "medium",
    timeStyle: "short",
  });

  function formatTimestamp(isoString) {
    if (!isoString) return "";
    try {
      return dateFormatter.format(new Date(isoString));
    } catch (_) {
      return isoString || "";
    }
  }

  function severityIcon(sev) {
    switch (sev) {
      case "critical":
        return "■";
      case "high":
        return "▲";
      case "medium":
        return "◆";
      case "low":
        return "●";
      default:
        return "·";
    }
  }

  function badgeForSeverity(sev) {
    const s = String(sev || "info").toLowerCase();
    return el("span", { className: `badge badge-${s}` }, [
      el("span", { "aria-hidden": "true", textContent: severityIcon(s) }),
      ` ${s.toUpperCase()}`,
    ]);
  }

  function badgeForApproval(report) {
    const hasHumanRejection = (report.timeline || []).some((line) =>
      line.includes("human rejected")
    );
    if (report.approved) {
      return el("span", { className: "badge badge-ok" }, [
        el("span", { "aria-hidden": "true", textContent: "✓" }),
        " Approved",
      ]);
    }
    if (hasHumanRejection) {
      return el("span", { className: "badge badge-critical" }, [
        el("span", { "aria-hidden": "true", textContent: "✕" }),
        " Rejected",
      ]);
    }
    return el("span", { className: "badge badge-high" }, [
      el("span", { "aria-hidden": "true", textContent: "○" }),
      " Pending Approval",
    ]);
  }

  // -------------------------------------------------------------------------
  // Synchronized CRT Theme Switcher (matches home.html 6 themes via aegis-theme)
  // -------------------------------------------------------------------------
  function initThemeToggle() {
    const meta = document.querySelector('meta[name="color-scheme"]');
    const toggleBtn = $("#theme-toggle");
    const toggleLabel = $("#theme-toggle-label");
    const themeBtns = Array.from(document.querySelectorAll("#th button[data-t]"));
    let lastDarkTheme = "phosphor";

    const currentTheme = () => {
      try {
        return localStorage.getItem("aegis-theme") || "phosphor";
      } catch (_) {
        return document.documentElement.dataset.t || "phosphor";
      }
    };

    const applyTheme = (theme) => {
      const next = theme || "phosphor";
      if (next !== "paper") lastDarkTheme = next;

      if (next === "phosphor") {
        document.documentElement.removeAttribute("data-t");
      } else {
        document.documentElement.dataset.t = next;
      }

      if (meta) {
        meta.setAttribute("content", next === "paper" ? "light" : "dark");
      }

      themeBtns.forEach((btn) => {
        btn.classList.toggle("on", btn.dataset.t === next);
      });

      if (toggleBtn && toggleLabel) {
        const isPaper = next === "paper";
        toggleLabel.textContent = isPaper ? `[${lastDarkTheme}]` : "[paper]";
        toggleBtn.setAttribute(
          "aria-label",
          isPaper ? `Switch to dark ${lastDarkTheme} CRT theme` : "Switch to light Paper theme"
        );
      }

      try {
        localStorage.setItem("aegis-theme", next);
      } catch (_) {}
    };

    themeBtns.forEach((btn) => {
      btn.addEventListener("click", () => applyTheme(btn.dataset.t));
    });

    if (toggleBtn) {
      toggleBtn.addEventListener("click", () => {
        const active = currentTheme();
        applyTheme(active === "paper" ? lastDarkTheme : "paper");
      });
    }

    window.addEventListener("storage", (e) => {
      if (e.key === "aegis-theme") {
        applyTheme(e.newValue || "phosphor");
      }
    });

    applyTheme(currentTheme());
  }

  // -------------------------------------------------------------------------
  // Accessible Form Validation & Error Announcer (Modern Web Guidance)
  // -------------------------------------------------------------------------
  function initFormAccessibility(form) {
    const linkError = (input, shown) => {
      const errorId = input.dataset.error;
      if (!errorId) return;
      const ids = (input.getAttribute("aria-describedby") || "")
        .split(/\s+/)
        .filter((id) => id && id !== errorId);
      if (shown) ids.push(errorId);
      if (ids.length) input.setAttribute("aria-describedby", ids.join(" "));
      else input.removeAttribute("aria-describedby");
    };

    const announcer = el("div", {
      className: "visually-hidden",
      "aria-live": "polite",
    });
    document.body.append(announcer);
    let announceTimer;
    let announcedField;

    const spokenText = (node) => {
      const copy = node.cloneNode(true);
      copy.querySelectorAll('[aria-hidden="true"]').forEach((n) => n.remove());
      copy
        .querySelectorAll('[role="img"][aria-label]')
        .forEach((n) => n.replaceWith(`${n.getAttribute("aria-label")}: `));
      return copy.textContent.replace(/\s+/g, " ").trim();
    };

    const announceError = (input) => {
      const error = document.getElementById(input.dataset.error);
      if (!error) return;
      const label = input.labels?.[0] ? `${spokenText(input.labels[0])}: ` : "";
      clearTimeout(announceTimer);
      announcer.textContent = "";
      announcedField = input;
      announceTimer = setTimeout(() => {
        announcer.textContent = label + spokenText(error);
      }, 450);
    };

    const supportsUserInvalid = CSS.supports("selector(:user-invalid)");
    const dirtyState = new WeakMap();
    const flagged = new WeakSet();
    const announced = new WeakSet();

    const syncField = (input, announce = false, forceCheck = false) => {
      if (!input.matches?.("input, select, textarea")) return;
      if (!input.willValidate) return;

      let invalid = false;
      if (supportsUserInvalid) {
        invalid = input.matches(":user-invalid");
      } else {
        const st = dirtyState.get(input);
        if (forceCheck || (st && st.hasBlurred && st.hasInteracted)) {
          invalid = !input.validity.valid;
          input.classList.toggle("user-invalid-fallback", invalid);
          input.classList.toggle("user-valid-fallback", !invalid);
        }
      }

      if (invalid) {
        if (announce && !announced.has(input)) {
          announceError(input);
          announced.add(input);
        }
        input.setAttribute("aria-invalid", "true");
        linkError(input, true);
        flagged.add(input);
      } else if (flagged.has(input) || input.getAttribute("aria-invalid") !== "true") {
        input.setAttribute("aria-invalid", "false");
        linkError(input, false);
        flagged.delete(input);
        announced.delete(input);
        if (announcedField === input) {
          clearTimeout(announceTimer);
          announcer.textContent = "";
        }
      }
    };

    form.querySelectorAll("input, select, textarea").forEach((ctrl) => syncField(ctrl));

    form.addEventListener(
      "blur",
      (e) => {
        const st = dirtyState.get(e.target) || { hasInteracted: false, hasBlurred: false };
        st.hasBlurred = true;
        dirtyState.set(e.target, st);
        syncField(e.target, true);
      },
      true
    );

    form.addEventListener("input", (e) => {
      const st = dirtyState.get(e.target) || { hasInteracted: false, hasBlurred: false };
      st.hasInteracted = true;
      dirtyState.set(e.target, st);
      if (e.target.hasAttribute("aria-invalid")) syncField(e.target);
    });

    form.addEventListener(
      "change",
      (e) => {
        const st = dirtyState.get(e.target) || { hasInteracted: false, hasBlurred: false };
        st.hasInteracted = true;
        dirtyState.set(e.target, st);
        syncField(e.target, true);
      },
      true
    );

    form.addEventListener(
      "invalid",
      (e) => {
        announced.add(e.target);
        dirtyState.set(e.target, { hasInteracted: true, hasBlurred: true });
        syncField(e.target, false, true);
      },
      true
    );

    form.addEventListener(
      "reset",
      () => {
        setTimeout(() => {
          [...form.elements].forEach((ctrl) => {
            dirtyState.delete(ctrl);
            ctrl.classList.remove("user-invalid-fallback", "user-valid-fallback");
            syncField(ctrl);
          });
        });
      },
      true
    );

    return {
      validateAll() {
        let firstInvalid = null;
        for (const ctrl of form.elements) {
          if (!ctrl.willValidate) continue;
          if (!ctrl.checkValidity()) {
            dirtyState.set(ctrl, { hasInteracted: true, hasBlurred: true });
            syncField(ctrl, false, true);
            if (!firstInvalid) firstInvalid = ctrl;
          }
        }
        if (firstInvalid) {
          firstInvalid.focus();
          return false;
        }
        return true;
      },
    };
  }

  // -------------------------------------------------------------------------
  // Dialog Light-Dismiss Fallback (Modern Web Guidance)
  // -------------------------------------------------------------------------
  function initDialogLightDismissFallback() {
    if ("closedBy" in HTMLDialogElement.prototype) return;
    const outside = (e, dialog) => {
      const r = dialog.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    for (const dialog of document.querySelectorAll('dialog[closedby="any"]')) {
      let pressedOutside = false;
      dialog.addEventListener("pointerdown", (e) => {
        pressedOutside = outside(e, dialog);
      });
      dialog.addEventListener("pointerup", (e) => {
        if (pressedOutside && outside(e, dialog)) dialog.close();
      });
    }
  }

  // -------------------------------------------------------------------------
  // API Client
  // -------------------------------------------------------------------------
  async function apiFetch(url, options = {}) {
    const headers = new Headers(options.headers);
    if (state.apiToken) headers.set("Authorization", `Bearer ${state.apiToken}`);
    const resp = await fetch(url, { ...options, headers });
    if (!resp.ok) {
      let msg = `Request failed (${resp.status})`;
      try {
        const body = await resp.json();
        if (typeof body.detail === "string") msg = body.detail;
        else if (Array.isArray(body.detail)) {
          msg = body.detail.map(({ loc, msg }) => `${loc.at(-1)} · ${msg}`).join("; ");
        }
      } catch (_) {}
      throw new Error(msg);
    }
    const contentType = resp.headers.get("content-type") || "";
    return contentType.includes("application/json") ? resp.json() : resp.text();
  }

  // -------------------------------------------------------------------------
  // Health Status
  // -------------------------------------------------------------------------
  async function loadHealth() {
    const pill = $("#health-pill");
    const text = $("#health-text");
    try {
      const data = await apiFetch("/health");
      pill.classList.remove("is-offline");
      pill.classList.add("is-online");
      $("#api-auth-open").hidden = !data.auth_enabled;
      const mode = data.mock_mode ? "Mock Mode" : "Live Mode";
      const issueNote = data.provider_issue ? " (unconfigured)" : "";
      text.textContent = `${mode} · ${data.llm_provider}${issueNote}`;
    } catch (_) {
      pill.classList.remove("is-online");
      pill.classList.add("is-offline");
      text.textContent = "Agent unreachable";
    }
  }

  function initApiAccess() {
    const dialog = $("#api-auth-dialog");
    const form = $("#api-auth-form");
    const error = $("#api-auth-error");
    const field = $("#api-auth-token");
    $("#api-auth-open").addEventListener("click", () => {
      error.hidden = true;
      dialog.showModal();
    });
    $("#api-auth-cancel").addEventListener("click", () => dialog.close());
    dialog.addEventListener("close", () => form.reset());
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const previous = state.apiToken;
      state.apiToken = field.value.trim();
      const submit = form.querySelector('button[type="submit"]');
      submit.disabled = true;
      try {
        await apiFetch("/reports?limit=1");
        dialog.close();
        await loadReports(0);
        const reportId = new URLSearchParams(window.location.search).get("report");
        if (reportId) await selectReport(reportId);
      } catch (err) {
        state.apiToken = previous;
        error.textContent = err.message;
        error.hidden = false;
      } finally {
        submit.disabled = false;
      }
    });
  }

  // -------------------------------------------------------------------------
  // Report History List
  // -------------------------------------------------------------------------
  async function loadReports(offset = state.reportsPage.offset) {
    try {
      const data = await apiFetch(`/reports?limit=${state.reportsPage.limit}&offset=${offset}`);
      state.reportsPage = data;
      renderHistoryList();
    } catch (err) {
      const list = $("#history-list");
      list.replaceChildren(
        el("p", { className: "empty-hint", textContent: `Failed to load history: ${err.message}` })
      );
    }
  }

  function renderHistoryList() {
    const list = $("#history-list");
    const countBadge = $("#history-count");
    const filterTerm = ($("#history-filter").value || "").trim().toLowerCase();
    const { total, limit, offset, items } = state.reportsPage;

    countBadge.textContent = String(total);

    const filtered = filterTerm
      ? items.filter(
          (item) =>
            item.incident_title.toLowerCase().includes(filterTerm) ||
            item.id.toLowerCase().includes(filterTerm) ||
            item.recommended_action.toLowerCase().includes(filterTerm)
        )
      : items;

    if (!filtered.length) {
      const msg = total === 0
        ? "No investigations yet. Run one above to see reports here."
        : "No reports match your filter.";
      list.replaceChildren(el("p", { className: "empty-hint", textContent: msg }));
    } else {
      const nodes = filtered.map((item) => {
        const isCurrent = state.currentReport?.id === item.id;
        const btn = el(
          "button",
          {
            type: "button",
            className: "history-item",
            "aria-label": `Open report: ${item.incident_title}`,
            "aria-current": isCurrent ? "true" : "false",
          },
          [
            el("div", { className: "history-item-top" }, [
              badgeForSeverity(item.severity),
              el("span", { className: "mono", textContent: item.id }),
            ]),
            el("div", { className: "history-item-title", textContent: item.incident_title }),
            el("div", { className: "history-item-meta" }, [
              el("span", { textContent: `${Math.round(item.confidence * 100)}% conf` }),
              el("span", { textContent: item.recommended_action.toUpperCase() }),
              el("span", { textContent: item.approved ? "✓ Approved" : "Pending" }),
              el("span", { textContent: formatTimestamp(item.generated_at) }),
            ]),
          ]
        );
        btn.addEventListener("click", async () => {
          if (await selectReport(item.id)) {
            switchWorkbenchTab("investigate");
            $("#report-title").focus();
          }
        });
        return el("div", { role: "listitem" }, btn);
      });
      list.replaceChildren(...nodes);
    }

    const pager = $("#history-pagination");
    if (total > limit) {
      pager.hidden = false;
      const start = offset + 1;
      const end = Math.min(offset + items.length, total);
      $("#history-page-info").textContent = `${start}–${end} of ${total}`;
      $("#history-prev").disabled = offset <= 0;
      $("#history-next").disabled = offset + limit >= total;
    } else {
      pager.hidden = true;
    }
  }

  async function selectReport(reportId) {
    try {
      const report = await apiFetch(`/reports/${encodeURIComponent(reportId)}`);
      renderReport(report);
      renderHistoryList();
      return true;
    } catch (err) {
      showFormFeedback(`Could not load report ${reportId}: ${err.message}`, "error");
      return false;
    }
  }

  // -------------------------------------------------------------------------
  // Render Full Incident Report
  // -------------------------------------------------------------------------
  function citationButton(refId) {
    const button = el("button", {
      type: "button", className: "cite-chip",
      textContent: `[${refId}]`, title: `Jump to evidence ${refId}`,
    });
    button.addEventListener("click", () => {
      switchWorkbenchTab("investigate");
      $("#evidence-source-filter").value = "all";
      $("#evidence-anomalies-only").checked = false;
      renderEvidenceTable();
      const row = document.getElementById(`ev-row-${refId}`);
      if (row) {
        row.tabIndex = -1;
        row.focus({ preventScroll: true });
        row.classList.add("is-highlighted");
        const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
        row.scrollIntoView({ behavior: reduce ? "auto" : "smooth", block: "center" });
        setTimeout(() => row.classList.remove("is-highlighted"), 2000);
      }
    });
    return button;
  }

  function renderReport(report) {
    if (state.currentReport?.id !== report.id) $("#validate-progress").hidden = true;
    state.currentReport = report;
    $("#empty-state").hidden = true;
    $("#report-view").hidden = false;

    const inc = report.incident;
    const rc = report.root_cause;
    renderPaymentChallenge(report);
    renderPaymentRecovery(report.payment_demo_recovery);

    // Badges
    const origin = report.data_origin || (report.is_demo || report.payment_demo_recovery ? "demo" : report.mode || "mock");
    const synthetic = origin !== "live";
    const provStatus = report.provider_status || "mock";
    const provBadgeClass =
      provStatus === "error" || provStatus === "unconfigured"
        ? "badge badge-critical"
        : "badge badge-neutral";

    $("#report-badges").replaceChildren(
      badgeForSeverity(inc.severity),
      badgeForApproval(report),
      el("span", {
        id: synthetic ? "report-demo-badge" : null,
        className: synthetic ? "badge badge-high" : "badge badge-info",
        textContent: synthetic ? "DEMO DATA · Synthetic telemetry" : "Mode: LIVE",
      }),
      el("span", {
        className: provBadgeClass,
        textContent: `Provider: ${report.provider} (${provStatus})`,
      })
    );

    $("#report-title").textContent = inc.title;
    const descEl = $("#report-description");
    if (inc.description) {
      descEl.hidden = false;
      descEl.textContent = inc.description;
    } else {
      descEl.hidden = true;
      descEl.textContent = "";
    }

    // Metadata <dl>
    const metaItems = [
      ["Report ID", report.id, true],
      ["Generated", formatTimestamp(report.generated_at), false],
    ];
    if (report.duration_ms !== null && report.duration_ms !== undefined) {
      metaItems.push(["Duration", `${report.duration_ms} ms`, true]);
    }
    if (inc.service) metaItems.push(["Service", inc.service, true]);
    if (report.affected_services?.length) metaItems.push(["Affected services", report.affected_services.join(", "), true]);
    if (inc.incident_timestamp) metaItems.push(["Incident onset", formatTimestamp(inc.incident_timestamp), false]);
    if (inc.namespace) metaItems.push(["Namespace", inc.namespace, true]);
    const labelEntries = Object.entries(inc.labels || {});
    if (labelEntries.length) {
      metaItems.push(["Labels", labelEntries.map(([k, v]) => `${k}=${v}`).join(", "), true]);
    }
    $("#report-meta").replaceChildren(
      ...metaItems.map(([dtText, ddText, mono]) =>
        el("div", {}, [
          el("dt", { textContent: `${dtText}:` }),
          el("dd", { className: mono ? "mono" : "", textContent: ddText }),
        ])
      )
    );

    // Explicit provider error / unconfigured banner
    const provAlert = $("#provider-alert");
    if (report.provider_error) {
      provAlert.hidden = false;
      provAlert.textContent = `[!] Reasoning issue (${report.provider}): ${report.provider_error}`;
    } else {
      provAlert.hidden = true;
      provAlert.textContent = "";
    }

    // Collector statuses strip
    const collectorsPanel = $("#collector-statuses-panel");
    const statuses = report.collector_statuses || [];
    if (statuses.length) {
      collectorsPanel.hidden = false;
      const okCount = statuses.filter(
        (c) => c.status === "live" || c.status === "mock"
      ).length;
      $("#collectors-status-summary").textContent =
        `${okCount} of ${statuses.length} collectors returned data`;

      $("#collector-statuses-grid").replaceChildren(
        ...statuses.map((cs) => {
          const st = cs.status || "mock";
          const stClass =
            st === "live"
              ? "badge-ok"
              : st === "mock"
                ? "badge-neutral"
                : st === "unconfigured"
                  ? "badge-high"
                  : "badge-critical";
          const stIcon =
            st === "live" ? "✓" : st === "mock" ? "•" : st === "unconfigured" ? "○" : "✕";

          const children = [
            el("div", { className: "collector-pill-top" }, [
              el("strong", { className: "mono", textContent: cs.source }),
              el("span", { className: `badge ${stClass}` }, [
                el("span", { "aria-hidden": "true", textContent: stIcon }),
                ` ${st.toUpperCase()}`,
              ]),
            ]),
            el("span", {
              className: "panel-hint",
              textContent: `${cs.findings_count} findings · ${cs.anomalous_count} anomalous`,
            }),
          ];
          if (cs.error) {
            children.push(
              el("p", { className: "collector-pill-error", textContent: cs.error })
            );
          }
          return el("div", { className: "collector-pill" }, children);
        })
      );
    } else {
      collectorsPanel.hidden = true;
    }

    // Root cause
    const confPct = Math.round((rc.confidence || 0) * 100);
    $("#rca-summary").textContent = rc.summary;
    $("#rca-confidence-value").textContent = `${confPct}%`;
    $("#rca-confidence-bar").value = confPct;
    $("#rca-action-badge").textContent = (rc.recommended_action || "investigate").toUpperCase();
    $("#rca-recommendation-detail").textContent =
      rc.recommendation_detail || "No additional remediation notes provided.";
    $("#rca-risk").textContent = rc.risk || "Not specified.";

    // Affected services
    const affWrap = $("#affected-services-wrap");
    const affServices = rc.affected_services || [];
    if (affWrap && affServices.length) {
      affWrap.hidden = false;
      $("#rca-affected-services").replaceChildren(
        ...affServices.map((svc) =>
          el("span", { className: "badge badge-info mono", textContent: svc })
        )
      );
    } else if (affWrap) {
      affWrap.hidden = true;
    }

    // Observed Facts (backend-verified)
    const obsWrap = $("#observed-facts-wrap");
    const obsFacts = rc.observed_facts || [];
    if (obsFacts.length) {
      obsWrap.hidden = false;
      $("#rca-observed-facts").replaceChildren(
        ...obsFacts.map((fact) =>
          el("li", {}, [
            el("span", { className: "badge badge-neutral mono", textContent: fact.evidence_id }),
            ` [${fact.source}${fact.service ? "/" + fact.service : ""}] ${fact.statement}`,
          ])
        )
      );
    } else {
      obsWrap.hidden = true;
    }

    const factorsWrap = $("#factors-wrap");
    if (rc.contributing_factors && rc.contributing_factors.length) {
      factorsWrap.hidden = false;
      $("#rca-factors").replaceChildren(
        ...rc.contributing_factors.map((f) => el("li", { textContent: f }))
      );
    } else {
      factorsWrap.hidden = true;
    }

    const refsWrap = $("#evidence-refs-wrap");
    const refs = rc.evidence_refs || [];
    if (refs.length) {
      refsWrap.hidden = false;
      $("#rca-evidence-refs").replaceChildren(
        ...refs.map(citationButton)
      );
    } else {
      refsWrap.hidden = true;
    }

    const contradictions = rc.contradictory_evidence || [];
    $("#contradictory-wrap").hidden = !contradictions.length;
    $("#rca-contradictory-evidence").replaceChildren(
      ...contradictions.map((entry) => el("li", {}, [
        citationButton(entry.evidence_id), ` ${entry.explanation}`,
      ]))
    );

    // Rejected / Hallucinated refs
    const unverifiedWrap = $("#unverified-refs-wrap");
    const unverified = rc.unverified_refs || [];
    if (unverified.length) {
      unverifiedWrap.hidden = false;
      $("#rca-unverified-refs").replaceChildren(
        ...unverified.map((refId) =>
          el("span", { className: "badge badge-critical mono", textContent: `[REJECTED: ${refId}]` })
        )
      );
    } else {
      unverifiedWrap.hidden = true;
    }

    // Claim-level evidence verification
    const claimWrap = $("#claim-mappings-wrap");
    const claims = rc.claim_mappings || [];
    if (claimWrap && claims.length) {
      claimWrap.hidden = false;
      $("#rca-claim-mappings").replaceChildren(
        ...claims.map((cm) => {
          const badge = el("span", {
            className: cm.supported ? "badge badge-ok" : "badge badge-critical",
            textContent: cm.supported ? "SUPPORTED" : "UNSUPPORTED",
          });
          const supportTxt = cm.verified_support_ids?.length
            ? `support: ${cm.verified_support_ids.join(", ")}`
            : "support: none";
          const mismatchTxt = cm.weak_or_mismatch_ids?.length
            ? ` · weak/mismatch: ${cm.weak_or_mismatch_ids.join(", ")}`
            : "";
          return el("li", {}, [
            badge,
            ` [${cm.claim_type}] ${cm.claim_text} (${supportTxt}${mismatchTxt})`,
          ]);
        })
      );
    } else if (claimWrap) {
      claimWrap.hidden = true;
    }

    // Alternative hypotheses
    const altWrap = $("#alternative-hypotheses-wrap");
    const alts = rc.alternative_hypotheses || [];
    if (alts.length) {
      altWrap.hidden = false;
      $("#rca-alternative-hypotheses").replaceChildren(
        ...alts.map((alt) =>
          el("div", { className: "alt-hyp-card" }, [
            el("div", { className: "similar-item-top" }, [
              el("strong", { textContent: alt.statement }),
              el("span", {
                className: "badge badge-info",
                textContent: `${Math.round((alt.confidence || 0) * 100)}%`,
              }),
            ]),
            el("div", {
              className: "rca-detail",
              textContent:
                `${alt.rationale || "Alternative explanation"}` +
                (alt.evidence_refs?.length ? ` · refs: ${alt.evidence_refs.join(", ")}` : ""),
            }),
          ])
        )
      );
    } else {
      altWrap.hidden = true;
    }

    // Uncertainty notes
    const uncWrap = $("#uncertainty-wrap");
    const uncNotes = rc.uncertainty_notes || [];
    if (uncNotes.length || rc.insufficient_evidence) {
      uncWrap.hidden = false;
      const items = [...uncNotes];
      if (rc.insufficient_evidence && !items.length) {
        items.push("Insufficient telemetry evidence flagged for confident diagnosis.");
      }
      $("#rca-uncertainty-notes").replaceChildren(
        ...items.map((n) => el("li", { textContent: n }))
      );
    } else {
      uncWrap.hidden = true;
    }

    renderChangeAttributionPanel(report);
    renderTracePanel(report);

    // Timeline
    const timelineEl = $("#report-timeline");
    const signalTimeline = $("#signal-timeline");
    const signals = report.signal_timeline || [];
    signalTimeline.hidden = !signals.length;
    signalTimeline.replaceChildren(...signals.map((signal) => el("li", {}, [
      `${formatTimestamp(signal.timestamp)} · ${signal.label} `,
      signal.evidence_id ? citationButton(signal.evidence_id) : null,
    ])));
    if (report.timeline && report.timeline.length) {
      timelineEl.replaceChildren(
        ...report.timeline.map((line) =>
          el("li", {
            className: line.includes("human ") ? "is-human" : "",
            textContent: line,
          })
        )
      );
    } else {
      timelineEl.replaceChildren(el("li", { textContent: "No timeline entries recorded." }));
    }

    // Similar incidents
    const similarEl = $("#similar-list");
    if (report.similar_incidents && report.similar_incidents.length) {
      similarEl.replaceChildren(
        ...report.similar_incidents.map((sim) => {
          const linkBtn = el("button", {
            type: "button",
            className: "similar-link",
            textContent: sim.incident_title,
          });
          linkBtn.addEventListener("click", () => selectReport(sim.report_id));

          return el("div", { className: "similar-item" }, [
            el("div", { className: "similar-item-top" }, [
              linkBtn,
              el("span", {
                className: "badge badge-info",
                textContent: `${Math.round(sim.similarity * 100)}% match`,
              }),
            ]),
            el("div", { className: "history-item-meta" }, [
              el("span", { className: "mono", textContent: sim.report_id }),
              el("span", { textContent: sim.recommended_action.toUpperCase() }),
              el("span", { textContent: formatTimestamp(sim.generated_at) }),
            ]),
            el("div", { className: "rca-detail", textContent: sim.root_cause_summary }),
          ]);
        })
      );
    } else {
      similarEl.replaceChildren(
        el("p", {
          className: "empty-hint",
          textContent: "No similar past incidents found in memory yet.",
        })
      );
    }

    // Populate source filter options
    const sources = Array.from(new Set((report.evidence || []).map((e) => e.source))).sort();
    const sourceSelect = $("#evidence-source-filter");
    const prevSource = sourceSelect.value;
    sourceSelect.replaceChildren(
      el("option", { value: "all", textContent: "All sources" }),
      ...sources.map((src) => el("option", { value: src, textContent: src }))
    );
    sourceSelect.value = sources.includes(prevSource) ? prevSource : "all";

    renderEvidenceTable();
    renderValidationSection(report);
    renderRemediationSection(report);
    updateTabBadges(report);
    ensureRemediationLoaded(report);
  }

  function renderPaymentChallenge(report) {
    const panel = $("#payment-challenge");
    if (!panel) return;
    const attribution = report.change_attribution;
    const releases = (attribution?.changes || [])
      .filter((change) => change.source === "github" && change.deployed_at)
      .sort((a, b) => Date.parse(a.deployed_at) - Date.parse(b.deployed_at));
    panel.hidden = !report.payment_demo_recovery || releases.length < 2;
    if (panel.hidden) {
      delete panel.dataset.reportId;
      return;
    }
    if (panel.dataset.reportId === report.id) return;
    panel.dataset.reportId = report.id;

    const choices = $("#payment-challenge-releases");
    const impact = $("#payment-challenge-impact");
    const { healthy_baseline: healthy, before: degraded } = report.payment_demo_recovery;
    impact.hidden = !healthy;
    if (healthy) {
      const baseline = summarizeCheckoutLoad(healthy);
      const fault = summarizeCheckoutLoad(degraded);
      impact.textContent = `Successful checkouts · Healthy ${baseline.completed}/${baseline.attempted} → Incident ${fault.completed}/${fault.attempted}`;
    }
    const feedback = $("#payment-challenge-feedback");
    const evidence = $("#payment-challenge-evidence");
    const suspect = releases.find((release) => release.change_id === attribution.suspected_change_id);
    const databaseSpan = (report.trace_summary?.spans || [])
      .find((span) => span.operation_name === "db.pool.acquire" && span.error);
    feedback.hidden = true;
    evidence.hidden = true;
    evidence.replaceChildren();

    function releaseChoice(release) {
      const beforeAlert = Math.round(
        (Date.parse(attribution.incident_onset_at) - Date.parse(release.deployed_at)) / 60000
      );
      const service = release.affected_services.join(", ") || "Unknown service";
      const button = el("button", {
        className: "btn btn-secondary payment-challenge-choice",
        type: "button",
        "aria-pressed": "false",
      }, [
        el("strong", { textContent: service === "api" ? "API release" : `${service} release` }),
        el("span", { className: "mono", textContent: `${beforeAlert} min before alert` }),
      ]);
      button.addEventListener("click", () => {
        for (const choice of choices.querySelectorAll("button")) {
          choice.setAttribute("aria-pressed", String(choice === button));
        }
        const excluded = attribution.innocent_deployments.includes(release.change_id);
        const pool = report.payment_demo_recovery;
        feedback.textContent = release === suspect
          ? `The evidence points to this release. Its config cut the database pool from ${pool.healthy_baseline?.pool_size || 20} to ${pool.before.pool_size}.`
          : excluded
            ? "AEGIS ruled out this release. Its changed files and service are outside the failing database path."
            : release.explanation;
        feedback.hidden = false;
        evidence.hidden = false;
      });
      return button;
    }
    choices.replaceChildren(...releases.map(releaseChoice));

    function evidenceDetails(title, summary, detail) {
      return el("details", {}, [
        el("summary", { textContent: title }),
        el("p", { textContent: summary }),
        el("pre", { className: "diff-pre", textContent: detail }),
      ]);
    }
    if (suspect?.code_diff) {
      evidence.append(evidenceDetails("Inspect the database config diff", suspect.message, suspect.code_diff));
    }
    if (databaseSpan) {
      evidence.append(evidenceDetails(
        "Inspect the failed checkout trace",
        `POST /checkout → ${databaseSpan.service_name} · ${databaseSpan.operation_name} · ${databaseSpan.duration_ms} ms`,
        `${databaseSpan.error_message}\nSpan ${databaseSpan.span_id} · Trace ${databaseSpan.trace_id}`
      ));
    }
    const decoy = releases.find((release) => attribution.innocent_deployments.includes(release.change_id));
    if (decoy?.code_diff) {
      evidence.append(evidenceDetails("Inspect the frontend diff", decoy.explanation, decoy.code_diff));
    }
  }

  function summarizeCheckoutLoad(check) {
    return {
      attempted: check.windows.reduce((total, burst) => total + burst.attempted, 0),
      completed: check.windows.reduce((total, burst) => total + burst.completed, 0),
    };
  }

  function renderPaymentRecovery(recovery) {
    const panel = $("#payment-recovery");
    if (!panel) return;
    panel.hidden = !recovery;
    if (!recovery) return;

    const labels = {
      degraded: ["Degraded · awaiting fix", "badge-high"],
      recovered: ["Recovered", "badge-ok"],
      still_degraded: ["Still degraded", "badge-critical"],
      inconclusive: ["Inconclusive", "badge-high"],
    };
    const [label, style] = labels[recovery.status];
    const status = $("#payment-recovery-status");
    status.textContent = label;
    status.className = `badge ${style}`;

    function checkCard(title, check) {
      if (!check) {
        const message = recovery.status === "inconclusive"
          ? "The checkout check could not complete."
          : "Measurements appear after an approved fix is executed.";
        return el("div", {}, [el("h4", { textContent: title }), el("p", { textContent: message })]);
      }
      const { attempted, completed } = summarizeCheckoutLoad(check);
      const peak = Math.max(...check.windows.map((burst) => burst.peak_connections));
      return el("div", {}, [
        el("h4", { textContent: title }),
        el("strong", { textContent: `${completed}/${attempted} successful checkouts` }),
        el("meter", { min: 0, max: attempted, value: completed, "aria-label": `${title} successful checkouts` }),
        el("p", { textContent: `Peak pool usage ${peak}/${check.pool_size} · ${check.windows.length} bursts` }),
      ]);
    }

    $("#payment-recovery-checks").replaceChildren(
      checkCard("Before fix", recovery.before),
      checkCard("After fix", recovery.after)
    );
  }

  function updateTabBadges(report) {
    const conf = Math.round((report.root_cause?.confidence || 0) * 100);
    $("#tab-badge-investigate").textContent = `${conf}% RCA`;

    const val = report.validation_report;
    const valBadge = $("#tab-badge-validate");
    if (!val) {
      valBadge.textContent = "NOT RUN";
    } else {
      valBadge.textContent = val.status.toUpperCase();
    }

    const rem = report.remediation_plan;
    const remBadge = $("#tab-badge-remediate");
    if (rem) {
      remBadge.textContent =
        rem.execution_status === "executed"
          ? "EXECUTED"
          : rem.approval_status.toUpperCase();
    } else {
      remBadge.textContent = report.approved ? "APPROVED" : "PENDING";
    }
    if (!$("#flow").hidden) renderIncidentFlow(report);
  }

  function renderIncidentFlow(report) {
    const overview = $("#flow-steps");
    const steps = $("#incident-flow-steps");
    const replacingOverview = !overview.hidden && Boolean(report);
    overview.hidden = Boolean(report);
    steps.hidden = !report;
    $("#flow-title").textContent = report ? "Incident Flow" : "How AEGIS works";
    $("#flow-context").textContent = report
      ? `${report.incident.title} · ${report.id}${report.payment_demo_recovery ? " · Isolated payment demo" : ""}`
      : "Open or run an incident in the Workbench to follow its progress here.";
    if (!report) return overview;

    const facts = report.evidence || [];
    const cause = report.root_cause;
    const found = (cause.evidence_refs || []).map((id) => facts.find((item) => item.id === id)).filter(Boolean);
    const trace = (report.trace_summary?.spans || []).find((span) => span.error && span.db_system)
      || (report.trace_summary?.spans || []).find((span) => span.error);
    const attribution = report.change_attribution;
    const change = attribution?.changes.find((item) => item.change_id === attribution.suspected_change_id);
    const plan = report.remediation_plan;
    const validation = report.validation_report;
    const checkout = validation?.payment_checkout;
    const recovery = report.payment_demo_recovery;
    const approval = plan?.approval_status || (report.approved ? "approved" : "pending");
    const execution = plan?.execution_status || "not_executed";
    const executed = execution === "executed";
    const blocked = approval === "rejected" || execution === "failed" || execution === "blocked_not_allowlisted"
      || (approval !== "approved" && execution === "blocked_not_approved");
    const verified = recovery && recovery.status !== "degraded";
    const diagnosisReady = !cause.insufficient_evidence && !report.provider_error && found.length > 0;
    const decision = plan?.audit_records?.filter((entry) => ["approved", "rejected"].includes(entry.event)).at(-1);
    const validating = state.validatingReportId === report.id;
    const executing = state.executingReportId === report.id;
    const checkoutSummary = (check) => {
      if (!check) return "No checkout measurement";
      const { attempted, completed } = summarizeCheckoutLoad(check);
      return `${completed}/${attempted} successful checkouts across ${check.windows.length} bursts`;
    };
    const evidenceLine = (item) => `${item.source} · ${item.summary} (${item.id})`;
    const stages = [
      { id: "alert", title: "Alert received", inspection: "View alert details", status: "Recorded", tone: "ok", traversed: true,
        lines: [`${report.incident.severity.toUpperCase()} · ${report.incident.service || "Service unspecified"} · ${formatTimestamp(report.generated_at)}`, report.incident.description] },
      { id: "evidence", title: "Collect evidence", inspection: "View collected evidence", status: facts.length ? `${facts.length} findings` : "No findings",
        tone: facts.length ? "ok" : "high", traversed: true,
        lines: [
          ...(trace ? [`Trace ${trace.trace_id} · ${trace.service_name} / ${trace.operation_name} · ${trace.duration_ms} ms${trace.error_message ? ` · ${trace.error_message}` : ""}`] : []),
          ...(found.length ? found : facts).slice(0, 4).map(evidenceLine),
        ] },
      { id: "diagnosis", title: "Identify the root cause", inspection: "View diagnosis and diff", status: diagnosisReady ? "Hypothesis ready" : "Needs review",
        tone: diagnosisReady ? "ok" : "high", traversed: true,
        lines: [cause.summary, change?.message, report.provider_error], diff: change?.code_diff },
      { id: "validation", title: "Run regression checks", inspection: "View regression results", status: validating ? "Running" : validation ? { pass: "Passed", fail: "Failed", incomplete: "Incomplete" }[validation.status] : "Not run",
        tone: validating ? "info" : validation ? { pass: "ok", fail: "critical", incomplete: "high" }[validation.status] : "neutral",
        traversed: Boolean(validation), action: ["validate", "Open Aegis Validate"],
        lines: [
          validation?.summary || "Run validation to see the results of the isolated checks.",
          ...(checkout ? [`Before proposed fix · ${checkoutSummary(checkout.before)}`, `After proposed fix · ${checkoutSummary(checkout.after)}`] : []),
          ...(checkout?.frontend_rollback ? [`Frontend rollback control · ${checkoutSummary(checkout.frontend_rollback)}`] : []),
          validation?.before_after_comparison?.summary,
          ...(validation?.test_results || []).slice(0, 4).map((test) => `${test.test_id} · ${test.status}`),
        ] },
      { id: "approval", title: "Human approval", inspection: "View approval record", status: { pending: "Awaiting decision", rejected: "Rejected", approved: "Approved" }[approval],
        tone: { pending: "neutral", rejected: "critical", approved: "ok" }[approval],
        traversed: approval !== "pending", action: ["remediate", "Open Aegis Remediate"],
        lines: [plan?.title, plan?.approved_by ? `${plan.approved_by} · ${formatTimestamp(plan.approved_at)}` : "Waiting for an engineer’s decision.", decision?.details, decision ? `Audit record ${decision.audit_id}` : null, plan?.validation_warning],
        diff: plan?.config_diff },
      { id: "execution", title: "Apply approved fix", inspection: "View execution result", status: executing ? "Executing" : executed ? "Executed" : blocked ? "Blocked" : approval === "approved" ? (plan?.allowlisted_action ? "Ready to execute" : "Read-only plan") : "Waiting for approval",
        tone: executing ? "info" : executed ? "ok" : blocked ? "critical" : "neutral", traversed: executed || blocked,
        action: ["remediate", "Open Aegis Remediate"],
        lines: [plan?.execution_outcome || "Execution starts when an operator runs the approved demo action."] },
      { id: "recovery", title: "Verify recovery", inspection: "View recovery measurements", status: !recovery ? "Unavailable" : {
        degraded: "Awaiting fix", recovered: "Recovered", still_degraded: "Still degraded", inconclusive: "Inconclusive",
      }[recovery.status],
        tone: verified ? { recovered: "ok", still_degraded: "critical", inconclusive: "high" }[recovery.status] : "neutral",
        traversed: Boolean(verified),
        lines: recovery
          ? [`Before execution · ${checkoutSummary(recovery.before)}`, recovery.after ? `After execution · ${checkoutSummary(recovery.after)}` : "Recovery is checked after the fix runs in the isolated demo."]
          : ["This report has no post-fix measurements. The payment challenge includes recovery checks."] },
    ];

    const current = validating ? "validation" : executing ? "execution"
      : executed ? "recovery" : approval !== "pending" ? "execution" : validation ? "approval" : "validation";
    const key = JSON.stringify([report.id, current, stages]);
    if (steps.dataset.renderKey === key) return steps;
    const open = steps.dataset.reportId === report.id
      ? steps.querySelector("details[open]")?.closest("li").dataset.step
      : null;
    steps.dataset.renderKey = key;
    steps.dataset.reportId = report.id;
    steps.replaceChildren(...stages.map((stage, index) =>
      el("li", {
        "data-step": stage.id,
        "data-traversed": stage.traversed ? "" : null,
        "aria-current": stage.id === current ? "step" : null,
      }, [
        el("span", { className: "flow-marker", "aria-hidden": "true", textContent: String(index + 1).padStart(2, "0") }),
        el("div", { className: "flow-card" }, [
          el("div", { className: "flow-step-heading" }, [
            el("h2", { textContent: stage.title }),
            el("span", { className: `badge badge-${stage.tone}`, textContent: stage.status }),
          ]),
          el("details", { className: "flow-detail", name: "incident-flow-records", open: open === stage.id ? "" : null }, [
            el("summary", { textContent: stage.inspection }),
            el("ul", { className: "flow-records" }, stage.lines.filter(Boolean).map((line) => el("li", { textContent: line }))),
            stage.diff ? el("pre", { className: "diff-pre", textContent: stage.diff }) : null,
            stage.action ? el("a", { href: "#workbench", className: "btn btn-secondary btn-sm", "data-flow-tab": stage.action[0], textContent: stage.action[1] }) : null,
          ]),
        ]),
      ])
    ));
    if (replacingOverview && overview.classList.contains("is-playing")) {
      steps.classList.add("is-playing");
      steps.classList.toggle("is-paused", overview.classList.contains("is-paused"));
      $("#flow-pause").disabled = false;
    }
    return steps;
  }

  function switchWorkbenchTab(tabName) {
    state.activeTab = tabName;
    for (const tab of ["investigate", "validate", "remediate"]) {
      const btn = $(`#tab-${tab}`);
      const panel = $(`#workbench-${tab}`);
      const active = tab === tabName;
      if (btn) {
        btn.classList.toggle("is-active", active);
        btn.setAttribute("aria-selected", active ? "true" : "false");
      }
      if (panel) panel.hidden = !active;
    }
  }

  function initWorkbenchTabs() {
    document.querySelectorAll("[data-workbench-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        switchWorkbenchTab(btn.dataset.workbenchTab);
      });
    });
  }

  function renderChangeAttributionPanel(report) {
    const panel = $("#change-attribution-panel");
    const ca = report.change_attribution;
    if (!ca || !ca.changes || !ca.changes.length) {
      panel.hidden = true;
      return;
    }
    panel.hidden = false;
    const topoParts = [];
    if (ca.upstream_services && ca.upstream_services.length) {
      topoParts.push(`Upstream callers: ${ca.upstream_services.join(", ")}`);
    }
    if (ca.downstream_services && ca.downstream_services.length) {
      topoParts.push(`Downstream deps: ${ca.downstream_services.join(", ")}`);
    }
    $("#change-attribution-onset").textContent =
      `Onset: ${formatTimestamp(ca.incident_onset_at)}` +
      (topoParts.length ? ` · ${topoParts.join(" | ")}` : "");
    $("#change-attribution-summary").textContent = ca.summary || "";

    const tbody = $("#change-attribution-tbody");
    tbody.replaceChildren(
      ...ca.changes.map((chg) => {
        const isCulprit = chg.classification === "likely_culprit";
        const isDep = chg.classification === "possible_dependency_contributor";
        const badgeCls = isCulprit
          ? "badge-critical"
          : isDep
            ? "badge-high"
            : "badge-neutral";
        const tsText = [
          chg.commit_created_at ? `commit: ${formatTimestamp(chg.commit_created_at)}` : null,
          chg.commit_merged_at ? `merged: ${formatTimestamp(chg.commit_merged_at)}` : null,
          chg.deployed_at ? `deployed: ${formatTimestamp(chg.deployed_at)}` : "deployed: NOT DEPLOYED",
        ]
          .filter(Boolean)
          .join("\n");

        const detailParts = [el("div", { className: "evidence-summary", textContent: chg.explanation })];
        if (chg.changed_files && chg.changed_files.length) {
          detailParts.push(
            el("div", {
              className: "panel-hint mono",
              textContent: `files: ${chg.changed_files.join(", ")}`,
            })
          );
        }
        if (chg.code_diff || (chg.config_changes && chg.config_changes.length)) {
          const diffText = chg.code_diff || chg.config_changes.join("\n");
          detailParts.push(
            el("details", { className: "evidence-raw-details" }, [
              el("summary", { textContent: "Inspect code/config diff" }),
              el("pre", { className: "diff-pre", textContent: diffText }),
            ])
          );
        }

        return el("tr", { className: isCulprit ? "is-anomalous" : "" }, [
          el("th", { scope: "row", className: "mono", textContent: chg.change_id }),
          el("td", {}, el("span", { className: `badge ${badgeCls}`, textContent: chg.classification })),
          el("td", {
            className: "mono",
            textContent: `${chg.service_relation} / ${chg.dependency_direction || "unrelated"} (${chg.temporal_relation})`,
          }),
          el("td", {}, el("pre", { className: "evidence-detail-text mono", textContent: tsText })),
          el("td", {}, detailParts),
        ]);
      })
    );
  }

  function renderTracePanel(report) {
    const panel = $("#trace-summary-panel");
    const ts = report.trace_summary;
    if (!ts || (!ts.backend_available && (!ts.spans || !ts.spans.length))) {
      panel.hidden = true;
      return;
    }
    panel.hidden = false;
    const edges = (ts.observed_service_edges || []).map(([a, b]) => `${a} -> ${b}`).join(" | ");
    $("#trace-edges-label").textContent = edges || "No cross-service span edges";

    $("#trace-metrics-grid").replaceChildren(
      ...[
        ["Traces", String(ts.total_traces)],
        ["Spans", String(ts.total_spans)],
        ["Error Traces", String(ts.error_traces)],
        ["Slowest Span", `${ts.slowest_span_ms} ms`],
        ["Max DB Latency", `${ts.max_db_latency_ms} ms`],
      ].map(([lbl, val]) =>
        el("div", { className: "metric-tile" }, [
          el("span", { className: "metric-tile-label", textContent: lbl }),
          el("span", { className: "metric-tile-value mono", textContent: val }),
        ])
      )
    );

    const tbody = $("#trace-spans-tbody");
    const spans = ts.spans || [];
    if (!spans.length) {
      tbody.replaceChildren(
        el("tr", {}, [
          el("td", {
            colspan: "5",
            className: "empty-hint",
            textContent: "0 spans returned by tracing backend.",
          }),
        ])
      );
      return;
    }
    tbody.replaceChildren(
      ...spans.slice(0, 20).map((sp) =>
        el("tr", { className: sp.error ? "is-anomalous" : "" }, [
          el("th", { scope: "row", className: "mono", textContent: sp.service_name }),
          el("td", { className: "mono", textContent: sp.operation_name }),
          el("td", {
            className: "mono",
            textContent: `${sp.span_id}${sp.parent_span_id ? " <- " + sp.parent_span_id : " (root)"}`,
          }),
          el("td", {
            className: "mono",
            textContent: `${sp.duration_ms}ms${sp.db_latency_ms != null ? " (db: " + sp.db_latency_ms + "ms)" : ""}`,
          }),
          el(
            "td",
            {},
            el("span", {
              className: sp.error ? "badge badge-critical" : "badge badge-ok",
              textContent: sp.error ? sp.error_message || "ERROR" : "OK",
            })
          ),
        ])
      )
    );
  }

  function renderValidationSection(report) {
    const val = report.validation_report;
    currentPlan = null;
    checkPlanHealth();
    renderPlan(val?.selection, val?.test_results, val?.wall_time_ms);
    const emptyHint = $("#validate-empty-hint");
    const content = $("#validate-content");
    if (!val) {
      emptyHint.hidden = false;
      content.hidden = true;
      return;
    }
    emptyHint.hidden = true;
    content.hidden = false;

    const banner = $("#validate-summary-banner");
    banner.className = `validation-banner ${
      val.status === "pass" ? "is-pass" : val.status === "fail" ? "is-fail" : "is-warn"
    }`;
    banner.textContent = val.summary;
    const warnings = $("#validate-warnings");
    warnings.hidden = !val.warnings?.length;
    warnings.replaceChildren(...(val.warnings || []).map((message) => el("li", { textContent: message })));
    $("#validate-fix-title").textContent = val.proposed_fix.title;
    $("#validate-fix-diff").textContent = val.proposed_fix.config_diff || "No configuration diff available.";

    const checkout = val.payment_checkout;
    $("#validate-payment-comparison").hidden = !checkout;
    if (checkout) {
      const cases = [
        ["During incident", checkout.before],
        ...(checkout.frontend_evidence_id ? [["Rollback frontend", checkout.frontend_rollback, checkout.frontend_evidence_id]] : []),
        ["Restore database pool", checkout.after],
      ];
      $("#validate-payment-cases").replaceChildren(...cases.map(([title, check, evidenceId]) => {
        const totals = check && summarizeCheckoutLoad(check);
        const label = totals ? `${totals.completed}/${totals.attempted} successful checkouts` : "Measurement unavailable";
        return el("div", {}, [
          el("h4", { textContent: title }),
          el("strong", { textContent: label }),
          totals ? el("meter", {
            min: 0, max: totals.attempted, value: totals.completed, "aria-label": `${title} successful checkouts`,
          }) : null,
          check ? el("p", { className: "mono", textContent: `Pool size ${check.pool_size} · ${check.windows.length} bursts` }) : null,
          evidenceId ? citationButton(evidenceId) : null,
        ]);
      }));
    }

    $("#validate-services").replaceChildren(
      ...(val.affected_services || []).map((svc) =>
        el("span", { className: "badge badge-info mono", textContent: svc })
      )
    );

    const linkedEl = $("#validate-linked-evidence");
    if (linkedEl) {
      const evRefs = val.linked_evidence_refs || [];
      linkedEl.replaceChildren(
        el("span", { textContent: val.linked_change_id ? `Change ${val.linked_change_id}` : "Evidence" }),
        ...(evRefs.length ? evRefs.map(citationButton) : [el("span", { textContent: "None linked" })])
      );
    }

    const sel = val.selection || {};
    $("#validate-selection-meta").textContent =
      `Mode: ${sel.selection_mode || "deterministic_fallback"} (${sel.model_name || ""})` +
      (sel.fallback_reason ? ` · Fallback: ${sel.fallback_reason}` : "") +
      ` · Est. duration: ${sel.estimated_total_duration_ms || 0} ms`;

    const baEl = $("#validate-before-after");
    if (baEl) {
      if (val.before_after_comparison) {
        baEl.hidden = false;
        const comparison = val.before_after_comparison;
        const baseline = comparison.baseline_source === "supplied" ? "Supplied baseline" : "Previous run";
        baEl.textContent = `${baseline} · ${comparison.summary}`;
      } else {
        baEl.hidden = true;
        baEl.textContent = "";
      }
    }

    $("#validate-selected-tbody").replaceChildren(
      ...(sel.selected_tests || []).map((t) =>
        el("tr", {}, [
          el("th", { scope: "row", className: "mono", textContent: `#${t.priority_rank}` }),
          el("td", { className: "mono", textContent: t.test_id }),
          el("td", { className: "mono", textContent: t.runner }),
          el("td", {
            className: "mono",
            textContent: `${Math.round((t.relevance_score || 0) * 100)}% (${t.estimated_duration_ms}ms)`,
          }),
          el(
            "td",
            {},
            el(
              "ul",
              { className: "reason-list" },
              (t.reasons || []).map((r) => el("li", { textContent: r }))
            )
          ),
        ])
      )
    );

    $("#validate-results-tbody").replaceChildren(
      ...(val.test_results || []).map((res) => {
        const cls =
          res.status === "passed"
            ? "badge-ok"
            : res.status === "skipped" || res.status === "incomplete"
              ? "badge-high"
              : "badge-critical";
        return el("tr", { className: res.status === "failed" ? "is-anomalous" : "" }, [
          el("th", { scope: "row", className: "mono", textContent: res.test_id }),
          el("td", { className: "mono", textContent: res.runner }),
          el("td", {}, el("span", { className: `badge ${cls}`, textContent: res.status.toUpperCase() })),
          el("td", { className: "mono", textContent: `${res.duration_ms} ms` }),
          el("td", { className: "rca-detail", textContent: res.failure_detail || "—" }),
        ]);
      })
    );

    $("#validate-disclaimer").textContent = val.disclaimer || "";
  }

  async function ensureRemediationLoaded(report) {
    if (report.remediation_plan) return;
    try {
      const plan = await apiFetch(`/reports/${encodeURIComponent(report.id)}/remediation`);
      if (state.currentReport && state.currentReport.id === report.id) {
        state.currentReport.remediation_plan = plan;
        renderRemediationSection(state.currentReport);
        updateTabBadges(state.currentReport);
      }
    } catch (_) {}
  }

  function renderRemediationSection(report) {
    const plan = report.remediation_plan;
    const banner = $("#remediate-validation-banner");
    const approveBtn = $("#remediate-approve-btn");
    const execBtn = $("#remediate-execute-btn");
    const execOut = $("#remediate-exec-outcome");

    if (!plan) {
      banner.className = "validation-banner is-warn";
      banner.textContent = "Loading remediation plan and configuration diff…";
      approveBtn.disabled = true;
      execBtn.disabled = true;
      return;
    }

    const vStatus = plan.validation_status || "not_run";
    banner.className = `validation-banner ${
      vStatus === "pass" ? "is-pass" : vStatus === "fail" ? "is-fail" : "is-warn"
    }`;
    banner.textContent =
      plan.validation_warning ||
      `Validation status: ${vStatus.toUpperCase()} — regression checks passed in isolated sandbox.`;

    const handoff = plan.validation_summary;
    if (handoff) {
      banner.textContent += " · " + handoff.validation_id + " · " + handoff.scope +
        " · " + handoff.selected.length + " targets · " +
        handoff.deferred_protected.length + " protected deferred" +
        (handoff.review_required ? " · review required" : " · human approval required");
    }
    approveBtn.disabled = vStatus !== "pass" || plan.execution_status === "executed";

    $("#remediate-fix-title").textContent =
      `${plan.title} [${plan.allowlisted_action || "read-only"}] · Approval: ${plan.approval_status.toUpperCase()}`;
    $("#remediate-fix-summary").textContent = plan.summary || "";
    $("#remediate-impact").textContent = plan.impact_assessment || "";
    $("#remediate-rollback").textContent = plan.rollback_plan
      ? `Rollback: ${plan.rollback_plan}`
      : "";
    $("#remediate-config-diff").textContent = plan.config_diff || "# No diff available";

    $("#remediate-dryrun-list").replaceChildren(
      ...(plan.dry_run_preview || []).map((step) => el("li", { className: "mono", textContent: step }))
    );

    const canExecute =
      vStatus === "pass" &&
      plan.approval_status === "approved" &&
      Boolean(plan.allowlisted_action) &&
      plan.execution_status !== "executed" &&
      state.executingReportId !== report.id;
    execBtn.disabled = !canExecute;

    if (plan.execution_outcome) {
      execOut.hidden = false;
      execOut.textContent = `Execution (${plan.execution_status}): ${plan.execution_outcome}`;
    } else {
      execOut.hidden = true;
    }

    $("#remediate-audit-tbody").replaceChildren(
      ...(plan.audit_records || []).map((aud) =>
        el("tr", {}, [
          el("th", { scope: "row", className: "mono", textContent: formatTimestamp(aud.timestamp) }),
          el("td", { className: "mono", textContent: aud.actor }),
          el("td", { className: "mono", textContent: aud.event }),
          el("td", { className: "mono", textContent: aud.status }),
          el("td", { className: "rca-detail", textContent: aud.details }),
        ])
      )
    );
  }

  function renderEvidenceTable() {
    const report = state.currentReport;
    if (!report) return;
    const evidence = report.evidence || [];
    const sourceFilter = $("#evidence-source-filter").value;
    const anomaliesOnly = $("#evidence-anomalies-only").checked;

    const filtered = evidence.filter((e) => {
      if (sourceFilter !== "all" && e.source !== sourceFilter) return false;
      if (anomaliesOnly && !e.anomalous) return false;
      return true;
    });

    const anomalousCount = evidence.filter((e) => e.anomalous).length;
    $("#evidence-summary-count").textContent =
      `Showing ${filtered.length} of ${evidence.length} findings (${anomalousCount} anomalous)`;

    const tbody = $("#evidence-tbody");
    if (!filtered.length) {
      tbody.replaceChildren(
        el("tr", {}, [
          el("td", {
            colspan: "5",
            className: "empty-hint",
            textContent: "No evidence matches the current filter.",
          }),
        ])
      );
      return;
    }

    const citedSet = new Set(report.root_cause?.evidence_refs || []);

    const rows = filtered.map((item) => {
      const statusBadge = item.anomalous
        ? el("span", { className: "badge badge-critical" }, [
            el("span", { "aria-hidden": "true", textContent: "▲" }),
            " Anomaly",
          ])
        : el("span", { className: "badge badge-ok" }, [
            el("span", { "aria-hidden": "true", textContent: "✓" }),
            " Normal",
          ]);

      const idRowChildren = [];
      if (item.id) {
        idRowChildren.push(
          el("span", { className: "badge badge-neutral mono", textContent: item.id })
        );
        if (citedSet.has(item.id)) {
          idRowChildren.push(
            el("span", { className: "badge badge-action", textContent: "Cited" })
          );
        }
      }

      const findingChildren = [];
      if (idRowChildren.length) {
        findingChildren.push(el("div", { className: "evidence-id-row" }, idRowChildren));
      }
      findingChildren.push(
        el("div", { className: "evidence-summary", textContent: item.summary })
      );
      if (item.timestamp) {
        findingChildren.push(el("div", {
          className: "panel-hint mono",
          textContent: `${item.timestamp_origin === "source" ? "Observed" : "Collected"} · ${formatTimestamp(item.timestamp)}`,
        }));
      }

      const hasRaw = item.raw && Object.keys(item.raw).length > 0;
      if (item.detail || hasRaw) {
        const detailsChildren = [el("summary", { textContent: "Inspect details & raw payload" })];
        if (item.detail) {
          detailsChildren.push(el("p", { className: "evidence-detail-text", textContent: item.detail }));
        }
        if (hasRaw) {
          detailsChildren.push(
            el("pre", {
              className: "evidence-raw-json",
              textContent: JSON.stringify(item.raw, null, 2),
            })
          );
        }
        findingChildren.push(el("details", { className: "evidence-raw-details" }, detailsChildren));
      }

      return el(
        "tr",
        {
          id: item.id ? `ev-row-${item.id}` : undefined,
          className: item.anomalous ? "is-anomalous" : "",
        },
        [
          el("th", { scope: "row", className: "mono", textContent: item.source }),
          el("td", { className: "mono", textContent: item.kind }),
          el("td", {}, statusBadge),
          el("td", {}, badgeForSeverity(item.severity)),
          el("td", {}, findingChildren),
        ]
      );
    });

    tbody.replaceChildren(...rows);
  }

  // -------------------------------------------------------------------------
  // Investigation Form & Presets
  // -------------------------------------------------------------------------
  function showFormFeedback(message, kind = "success") {
    const box = $("#form-feedback");
    box.hidden = false;
    box.className = `form-feedback ${kind}`;
    box.textContent = message;
  }

  function clearFormFeedback() {
    const box = $("#form-feedback");
    box.hidden = true;
    box.textContent = "";
  }

  function createLabelRow() {
    const row = el("div", { className: "label-pair" }, [
      el("input", {
        type: "text",
        className: "label-key",
        placeholder: "key (e.g. region)",
        "aria-label": "Label key",
        autocorrect: "off",
        autocapitalize: "none",
        spellcheck: "false",
      }),
      el("input", {
        type: "text",
        className: "label-val",
        placeholder: "value (e.g. us-east-1)",
        "aria-label": "Label value",
        autocorrect: "off",
        autocapitalize: "none",
        spellcheck: "false",
      }),
      el("button", {
        type: "button",
        className: "btn btn-ghost btn-xs remove-label-btn",
        "aria-label": "Remove label row",
        textContent: "✕",
      }),
    ]);
    return row;
  }

  function collectLabels() {
    const labels = {};
    for (const row of document.querySelectorAll("#labels-list .label-pair")) {
      const k = row.querySelector(".label-key")?.value.trim();
      const v = row.querySelector(".label-val")?.value.trim();
      if (k && v) labels[k] = v;
    }
    return labels;
  }

  function initInvestigationForm() {
    const form = $("#investigate-form");
    const validator = initFormAccessibility(form);

    // Quick preset chips in Console
    document.querySelectorAll(".console-preset-btn").forEach((chip) => {
      chip.addEventListener("click", () => {
        applyPresetToForm(chip);
        $("#incident-title").focus();
      });
    });

    // Dynamic labels
    $("#add-label-btn").addEventListener("click", () => {
      $("#labels-list").append(createLabelRow());
    });

    $("#labels-list").addEventListener("click", (e) => {
      const removeBtn = e.target.closest(".remove-label-btn");
      if (!removeBtn) return;
      const rows = document.querySelectorAll("#labels-list .label-pair");
      const row = removeBtn.closest(".label-pair");
      if (rows.length > 1) {
        row.remove();
      } else {
        row.querySelector(".label-key").value = "";
        row.querySelector(".label-val").value = "";
      }
    });

    form.addEventListener("reset", () => {
      clearFormFeedback();
    });

    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      clearFormFeedback();

      if (!validator.validateAll()) return;

      const submitBtn = $("#investigate-submit");
      const submitLabel = $("#investigate-submit-label");
      const spinner = submitBtn.querySelector(".btn-spinner");

      submitBtn.disabled = true;
      spinner.hidden = false;
      submitLabel.textContent = "Investigating…";
      showFormFeedback("Collecting telemetry and checking the available evidence…", "info");

      try {
        const fd = new FormData(form);
        const localOnset = fd.get("incident_timestamp");
        const payload = {
          title: String(fd.get("title") || "").trim(),
          description: String(fd.get("description") || "").trim(),
          severity: String(fd.get("severity") || "high"),
          service: String(fd.get("service") || "").trim() || null,
          namespace: String(fd.get("namespace") || "").trim() || null,
          labels: collectLabels(),
          incident_timestamp: localOnset ? new Date(localOnset).toISOString() : null,
        };

        const report = await apiFetch("/investigate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });

        renderReport(report);
        switchWorkbenchTab("investigate");
        await loadReports(0);
        showFormFeedback(`Investigation complete (${report.id}).`, "success");
      } catch (err) {
        showFormFeedback(`Investigation failed: ${err.message}`, "error");
      } finally {
        submitBtn.disabled = false;
        spinner.hidden = true;
        submitLabel.textContent = "Run Investigation";
      }
    });
  }

  // -------------------------------------------------------------------------
  // Approval Modal (<dialog>)
  // -------------------------------------------------------------------------
  function initApprovalDialog() {
    const dialog = $("#approval-dialog");
    const form = $("#approval-form");
    const errBox = $("#approval-error");

    $("#open-approval-btn").addEventListener("click", () => {
      const report = state.currentReport;
      if (!report) return;
      $("#approval-target-id").textContent = report.id;
      $("#approval-proposed-box").replaceChildren(
        el("strong", {
          textContent: `Action: ${report.root_cause.recommended_action.toUpperCase()}`,
        }),
        el("div", {
          textContent: report.root_cause.recommendation_detail || report.root_cause.summary,
        })
      );
      errBox.hidden = true;
      errBox.textContent = "";
      const approveRadio = form.querySelector('input[name="decision"][value="approve"]');
      const rejectRadio = form.querySelector('input[name="decision"][value="reject"]');
      const canApprove = report.validation_report?.status === "pass";
      approveRadio.disabled = !canApprove;
      approveRadio.checked = canApprove;
      rejectRadio.checked = !canApprove;
      $("#approval-validation-hint").hidden = canApprove;
      $("#approval-note").value = "";
      dialog.showModal();
    });

    $("#approval-cancel-btn").addEventListener("click", () => dialog.close("cancel"));
    $("#approval-close-x").addEventListener("click", () => dialog.close("cancel"));

    dialog.addEventListener("close", () => {
      dialog.returnValue = "";
    });

    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const report = state.currentReport;
      if (!report) return;

      const decision = form.querySelector('input[name="decision"]:checked')?.value === "approve";
      const approver = ($("#approval-approver")?.value || "sre-operator").trim() || "sre-operator";
      const note = $("#approval-note").value.trim();
      const submitBtn = $("#approval-submit-btn");
      submitBtn.disabled = true;
      errBox.hidden = true;

      try {
        const updated = await apiFetch(`/reports/${encodeURIComponent(report.id)}/approval`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ approved: decision, approver, note }),
        });
        dialog.close("submitted");
        renderReport(updated);
        await loadReports(state.reportsPage.offset);
      } catch (err) {
        errBox.hidden = false;
        errBox.textContent = `Could not record decision: ${err.message}`;
      } finally {
        submitBtn.disabled = false;
      }
    });
  }

  // -------------------------------------------------------------------------
  // Markdown & Raw JSON Preview Modal (<dialog>)
  // -------------------------------------------------------------------------
  function initPreviewDialog() {
    const dialog = $("#preview-dialog");
    const copyBtn = $("#preview-copy-btn");

    const openPreview = async (mode) => {
      const report = state.currentReport;
      if (!report) return;
      state.previewMode = mode;

      if (mode === "markdown") {
        $("#preview-dialog-title").textContent = `Markdown Report — ${report.id}`;
        state.previewFilename = `${report.id}.md`;
        try {
          state.previewContent = await apiFetch(`/reports/${encodeURIComponent(report.id)}/markdown`);
        } catch (err) {
          state.previewContent = `Failed to load Markdown: ${err.message}`;
        }
      } else {
        $("#preview-dialog-title").textContent = `Raw JSON — ${report.id}`;
        state.previewFilename = `${report.id}.json`;
        state.previewContent = JSON.stringify(report, null, 2);
      }

      $("#preview-code").textContent = state.previewContent;
      copyBtn.textContent = "Copy";
      dialog.showModal();
    };

    $("#view-markdown-btn").addEventListener("click", () => openPreview("markdown"));
    $("#view-json-btn").addEventListener("click", () => openPreview("json"));
    $("#preview-close-btn").addEventListener("click", () => dialog.close("close"));

    dialog.addEventListener("close", () => {
      dialog.returnValue = "";
    });

    copyBtn.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(state.previewContent);
        copyBtn.textContent = "Copied!";
        setTimeout(() => {
          copyBtn.textContent = "Copy";
        }, 1600);
      } catch (_) {
        copyBtn.textContent = "Copy failed";
      }
    });

    $("#preview-download-btn").addEventListener("click", () => {
      const mime = state.previewMode === "markdown" ? "text/markdown;charset=utf-8" : "application/json;charset=utf-8";
      const blob = new Blob([state.previewContent], { type: mime });
      const url = URL.createObjectURL(blob);
      const a = el("a", { href: url, download: state.previewFilename });
      document.body.append(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    });
  }

  // -------------------------------------------------------------------------
  // History & Evidence Event Wiring
  // -------------------------------------------------------------------------
  function initFiltersAndHistory() {
    $("#refresh-reports-btn").addEventListener("click", () => loadReports(state.reportsPage.offset));
    $("#history-filter").addEventListener("input", renderHistoryList);
    $("#history-prev").addEventListener("click", () => {
      const nextOffset = Math.max(0, state.reportsPage.offset - state.reportsPage.limit);
      loadReports(nextOffset);
    });
    $("#history-next").addEventListener("click", () => {
      const nextOffset = state.reportsPage.offset + state.reportsPage.limit;
      if (nextOffset < state.reportsPage.total) loadReports(nextOffset);
    });

    $("#evidence-source-filter").addEventListener("change", renderEvidenceTable);
    $("#evidence-anomalies-only").addEventListener("change", renderEvidenceTable);
  }

  function initEvalRunner() {
    const buttons = Array.from(document.querySelectorAll(".chip-eval, #start-payment-demo"));
    const summaryEl = $("#eval-metrics-summary");
    if (!buttons.length || !summaryEl) return;

    buttons.forEach((btn) => {
      btn.addEventListener("click", async () => {
        const scenario = btn.dataset.evalScenario;
        const paymentDemo = btn.id === "start-payment-demo";
        buttons.forEach((b) => {
          b.disabled = true;
        });
        summaryEl.hidden = false;
        summaryEl.textContent = paymentDemo
          ? "Starting the isolated payment incident and measuring checkout failures…"
          : `Running synthetic fault-injection scenario '${scenario}'…`;
        clearFormFeedback();

        try {
          if (paymentDemo) {
            const report = await apiFetch("/eval/payment-demo", { method: "POST" });
            summaryEl.textContent = "Payment incident started. Pick a release to reveal the evidence.";
            renderReport(report);
            switchWorkbenchTab("investigate");
            $("#payment-challenge-title").focus();
            await loadReports(0);
            return;
          }
          const res = await apiFetch("/eval/run", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ scenario, allow_heuristic_baseline: true }),
          });
          const pct = Math.round((res.citation_precision || 0) * 100);
          summaryEl.textContent =
            `${res.scenario}: ${res.live_collectors}/${res.total_collectors} collectors returned demo telemetry · ` +
            `${res.duration_ms} ms · citations ${pct}% (${res.valid_citations} valid, ` +
            `${res.unverified_citations} unverified) · action=${res.recommended_action.toUpperCase()} ` +
            `(${res.action_matched ? "matched" : "unmatched"}) · human gate=${res.human_gate_preserved ? "preserved" : "bypassed"}`;
          renderReport(res.report);
          await loadReports(0);
          showFormFeedback(
            `Fault-injection benchmark complete (${res.report.id}).`,
            "success"
          );
        } catch (err) {
          const message = `${paymentDemo ? "Payment demo" : "Benchmark"} failed: ${err.message}`;
          summaryEl.textContent = message;
          showFormFeedback(message, "error");
        } finally {
          buttons.forEach((b) => {
            b.disabled = false;
          });
        }
      });
    });
  }

  let currentPlan = null;

  function planOptions() {
    const seconds = $("#plan-budget");
    const count = $("#plan-count");
    if (!seconds.reportValidity() || !count.reportValidity()) throw new Error("Check limits.");
    return {selection_strategy: $("#plan-strategy").value,
            budget_ms: Math.floor(Number(seconds.value) * 1000),
            max_tests: count.value === "" ? null : Number(count.value)};
  }

  function renderPlan(sel, results = [], wall = null) {
    const host = $("#plan-details");
    host.hidden = !sel?.plan_id;
    if (host.hidden) return;
    const seconds = v => (v / 1000).toFixed(2) + " s";
    const saved = sel.estimated_full_duration_ms && !sel.unknown_duration.length
      ? Math.round(100 * (1 - sel.estimated_total_duration_ms / sel.estimated_full_duration_ms)) + "% saved"
      : "Savings unknown";
    const line = textContent => el("p", {className:"rca-detail", textContent});
    const rows = sel.selected_tests.map(t => {
      const statuses = results.filter(r => (r.selected_test_id || r.test_id) === t.test_id).map(r => r.status);
      const reason = el("details", {}, [el("summary", {textContent:t.test_id}),line(t.reasons.join(" · "))]);
      const fields = [t.services.join(", "), t.relevance_score.toFixed(3),
        t.risk_score.toFixed(2), t.protected ? "Protected" : "Optional", seconds(t.estimated_duration_ms),
        [...new Set(statuses)].join(", ") || "Planned"];
      return el("tr", {}, [el("td", {}, [reason]), ...fields.map(textContent => el("td", {textContent}))]);
    });
    const table = el("table", {className:"plan-table"}, [
      el("thead", {}, [el("tr", {}, ["Test · explanation", "Services", sel.calibrated ? "Calibrated" : "Score", "Risk", "Policy", "Estimate", "Outcome"].map(textContent => el("th", {textContent})))]),
      el("tbody", {}, rows)]);
    host.replaceChildren(
      line([sel.model_name, sel.model_version, sel.selection_strategy, sel.history_source, sel.fallback_reason].filter(Boolean).join(" · ")),
      line(sel.total_candidates+" candidates · "+rows.length+" selected · "+sel.deferred_tests.length+" deferred · "+sel.protected_tests.length+" protected · "+sel.deferred_protected_tests.length+" protected deferred"),
      line("Estimated "+seconds(sel.estimated_total_duration_ms)+" of "+seconds(sel.estimated_full_duration_ms)+" full suite · "+saved+" · limit "+seconds(sel.budget_ms)+(wall == null ? "" : " · actual wall time "+seconds(wall))),
      ...(sel.review_required ? [el("strong",{className:"form-feedback error", textContent:"Review required. Check limits, coverage and missing estimates. "+sel.deferred_protected_tests.join(", ")})] : []),
      el("div",{className:"plan-scroll"},[table]),
      el("details",{},[el("summary",{textContent:"Deferred tests and exclusions"}),line(sel.deferred_tests.join(", ") || "None"),
        line("Outside UI scope: "+(sel.excluded_tests.join(", ") || "none")),
        line("Unknown duration: "+(sel.unknown_duration.join(", ") || "none")),
        line("Missing metadata: "+(sel.missing_metadata.join(", ") || "none"))]));
  }

  async function previewPlan(report) {
    const opts = planOptions();
    const sel = await apiFetch("/reports/"+encodeURIComponent(report.id)+"/validate/preview", {
      method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(opts)});
    if (state.currentReport?.id !== report.id || JSON.stringify(opts) !== JSON.stringify(planOptions())) {
      throw new Error("Report or limits changed. Generate the plan again.");
    }
    currentPlan = {report:report.id, opts, sel};
    renderPlan(sel);
    return currentPlan;
  }

  function initPlanControls() {
    const controls = $("#plan-controls");
    const progress = $("#validate-progress");
    controls.addEventListener("input", () => {
      currentPlan = null;
      $("#plan-details").hidden = true;
    });
    $("#preview-plan").addEventListener("click", async event => {
      if (!state.currentReport) return;
      const button = event.currentTarget;
      button.disabled = true;
      currentPlan = null;
      progress.hidden = false;
      progress.textContent = "Scoring approved tests…";
      try {
        await previewPlan(state.currentReport);
        progress.textContent = "Preview only. No tests have run for this plan.";
      } catch (e) { progress.textContent = e.message; }
      finally { button.disabled = false; }
    });
  }

  async function checkPlanHealth() {
    try {
      const info = await apiFetch("/validate/model");
      $("#plan-health").textContent = info.available ? "Model ready · "+info.version : info.reason;
      if (!$("#plan-controls").dataset.ready) {
        $("#plan-budget").value = info.budget_seconds;
        $("#plan-controls").dataset.ready = "yes";
      }
      $("#plan-controls").hidden = !info.enabled;
      $("#retrain-ml-btn").hidden = info.enabled;
      $("#validate-use-history").parentElement.hidden = info.enabled;
      if (info.enabled && !state.validatingReportId) $("#run-validate-label").textContent = "Execute selected tests";
    } catch (_) { $("#plan-health").textContent = "Model status unavailable"; }
  }

  function initValidateSection() {
    initPlanControls();
    const btn = $("#run-validate-btn");
    const retrainBtn = $("#retrain-ml-btn");
    const progress = $("#validate-progress");
    const label = $("#run-validate-label");
    if (!btn) return;

    retrainBtn?.addEventListener("click", async () => {
      retrainBtn.disabled = true;
      progress.hidden = false;
      progress.className = "form-feedback";
      progress.textContent = "Retraining Scikit-learn test selection model from feedback history…";
      try {
        const useHist = Boolean($("#validate-use-history")?.checked);
        const res = await apiFetch(
          `/validate/retrain?use_benchmark_history=${useHist ? "true" : "false"}`,
          { method: "POST" }
        );
        progress.className = "form-feedback success";
        progress.textContent =
          `Model retrain complete (${res.model_name}): ml_active=${res.ml_active}, ` +
          `samples=${res.sample_count}` +
          (res.model_path ? `, saved=${res.model_path}` : "");
      } catch (err) {
        progress.className = "form-feedback error";
        progress.textContent = `Retrain failed: ${err.message}`;
      } finally {
        retrainBtn.disabled = false;
      }
    });

    btn.addEventListener("click", async () => {
      const report = state.currentReport;
      if (!report) return;
      const spinner = btn.querySelector(".btn-spinner");
      state.validatingReportId = report.id;
      $("#plan-controls").querySelectorAll("input, select, button").forEach(node => node.disabled = true);
      btn.disabled = true;
      if (spinner) spinner.hidden = false;
      label.textContent = "Validating…";
      progress.hidden = false;
      progress.className = "form-feedback";
      progress.textContent = "Selecting regression tests and running isolated sandbox suite…";

      try {
        const useHist = Boolean($("#validate-use-history")?.checked);
        const enabled = !$("#plan-controls").hidden;
        const plan = enabled ? (currentPlan || await previewPlan(report)) : null;
        if (plan && (plan.report !== report.id || JSON.stringify(plan.opts) !== JSON.stringify(planOptions()))) {
          throw new Error("Preview the updated plan first.");
        }
        const validation = await apiFetch(
          `/reports/${encodeURIComponent(report.id)}/validate`,
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(plan ? {...plan.opts, plan_id:plan.sel.plan_id} : {
              max_tests: 3,
              budget_ms: 5000.0,
              use_benchmark_history: useHist,
            }),
          }
        );
        const stored = await apiFetch(`/reports/${encodeURIComponent(report.id)}`);
        if (state.currentReport?.id !== report.id) return;
        renderReport(stored);
        progress.className = `form-feedback ${validation.status === "pass" ? "success" : "error"}`;
        progress.textContent = validation.summary;
      } catch (err) {
        progress.className = "form-feedback error";
        progress.textContent = `Validation failed: ${err.message}`;
      } finally {
        $("#plan-controls").querySelectorAll("input, select, button").forEach(node => node.disabled = false);
        state.validatingReportId = null;
        if (state.currentReport?.id === report.id) updateTabBadges(state.currentReport);
        btn.disabled = false;
        if (spinner) spinner.hidden = true;
        label.textContent = $("#plan-controls").hidden ? "Run Fix Validation" : "Execute selected tests";
      }
    });
  }

  function initRemediateSection() {
    const feedback = $("#remediate-feedback");
    const showRemFeedback = (msg, kind = "success") => {
      if (!feedback) return;
      feedback.hidden = false;
      feedback.className = `form-feedback ${kind}`;
      feedback.textContent = msg;
    };

    $("#remediate-dryrun-btn")?.addEventListener("click", async () => {
      const report = state.currentReport;
      if (!report) return;
      const actor = ($("#remediate-approver")?.value || "sre-operator").trim() || "sre-operator";
      try {
        const plan = await apiFetch(
          `/reports/${encodeURIComponent(report.id)}/remediation/dry-run?actor=${encodeURIComponent(actor)}`,
          { method: "POST" }
        );
        state.currentReport.remediation_plan = plan;
        renderRemediationSection(state.currentReport);
        updateTabBadges(state.currentReport);
        showRemFeedback("Dry-run preview recorded; zero state mutated.", "success");
      } catch (err) {
        showRemFeedback(`Dry-run failed: ${err.message}`, "error");
      }
    });

    const submitDecision = async (approved) => {
      const report = state.currentReport;
      if (!report) return;
      const approver = ($("#remediate-approver")?.value || "sre-operator").trim() || "sre-operator";
      const note = ($("#remediate-note")?.value || "").trim();
      try {
        await apiFetch(
          `/reports/${encodeURIComponent(report.id)}/remediation/decision`,
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ approved, approver, note }),
          }
        );
        const stored = await apiFetch(`/reports/${encodeURIComponent(report.id)}`);
        if (state.currentReport?.id !== report.id) return;
        renderReport(stored);
        await loadReports(state.reportsPage.offset);
        showRemFeedback(
          `Decision recorded (${approved ? "APPROVED" : "REJECTED"}) by ${approver}.`,
          approved ? "success" : "error"
        );
      } catch (err) {
        showRemFeedback(`Decision blocked: ${err.message}`, "error");
      }
    };

    $("#remediate-approve-btn")?.addEventListener("click", () => submitDecision(true));
    $("#remediate-reject-btn")?.addEventListener("click", () => submitDecision(false));

    $("#remediate-execute-btn")?.addEventListener("click", async () => {
      const report = state.currentReport;
      if (!report) return;
      const actor = ($("#remediate-approver")?.value || "sre-operator").trim() || "sre-operator";
      state.executingReportId = report.id;
      $("#remediate-execute-btn").disabled = true;
      try {
        const plan = await apiFetch(
          `/reports/${encodeURIComponent(report.id)}/remediation/execute`,
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ actor, dry_run: false }),
          }
        );
        if (state.currentReport?.id !== report.id) return;
        report.remediation_plan = plan;
        renderRemediationSection(state.currentReport);
        updateTabBadges(state.currentReport);
        showRemFeedback("Allowlisted remediation executed in isolated demo environment.", "success");
        if (report.payment_demo_recovery) {
          try {
            const updated = await apiFetch(`/reports/${encodeURIComponent(report.id)}`);
            if (state.currentReport?.id === report.id) renderReport(updated);
          } catch (err) {
            if (state.currentReport?.id === report.id) {
              showRemFeedback(`Fix applied. Reload the report to view recovery results. ${err.message}`, "error");
            }
          }
        }
      } catch (err) {
        showRemFeedback(`Execution blocked: ${err.message}`, "error");
      } finally {
        state.executingReportId = null;
        if (state.currentReport?.id === report.id) {
          renderRemediationSection(state.currentReport);
          updateTabBadges(state.currentReport);
        }
      }
    });
  }

  // -------------------------------------------------------------------------
  // Boot
  // -------------------------------------------------------------------------
  function initFlowNavigation() {
    const consoleView = $("#console-view");
    const flowView = $("#flow");
    const consoleLink = $("#nav-console");
    const flowLink = $("#nav-flow");
    const pauseButton = $("#flow-pause");
    const visibleSteps = () => $("#incident-flow-steps").hidden ? $("#flow-steps") : $("#incident-flow-steps");
    let workbenchTab = null;

    function setPaused(paused) {
      visibleSteps().classList.toggle("is-paused", paused);
      pauseButton.textContent = paused ? "Resume animation" : "Pause animation";
    }

    function replayFlow() {
      const flowSteps = renderIncidentFlow(state.currentReport);
      flowSteps.classList.remove("is-playing");
      setPaused(false);
      pauseButton.disabled = false;
      // Flush the cleared animation so replay starts at the first step.
      void flowSteps.offsetWidth;
      flowSteps.classList.add("is-playing");
    }

    function showView(focusHeading = false) {
      const hash = window.location.hash;
      const showHistory = hash === "#history-heading";
      if (hash && hash !== "#flow" && hash !== "#workbench" && !showHistory) return;

      const showFlow = hash === "#flow";
      const changed = showFlow === flowView.hidden;
      consoleView.hidden = showFlow;
      flowView.hidden = !showFlow;
      const currentLink = showFlow ? flowLink : consoleLink;
      const otherLink = showFlow ? consoleLink : flowLink;
      currentLink.setAttribute("aria-current", "page");
      otherLink.removeAttribute("aria-current");

      if (changed && showFlow) replayFlow();
      if (changed && focusHeading) {
        const tab = !showFlow && workbenchTab;
        if (tab) switchWorkbenchTab(tab);
        const target = tab ? $(`#tab-${tab}`) : showFlow ? $("#flow-title") : showHistory ? $("#history-heading") : $("#main-content");
        workbenchTab = null;
        target.focus({ preventScroll: true });
        if (showHistory || tab) target.scrollIntoView({ block: "start" });
        else window.scrollTo(0, 0);
      }
    }

    $("#flow-replay").addEventListener("click", replayFlow);
    pauseButton.addEventListener("click", () => {
      setPaused(!visibleSteps().classList.contains("is-paused"));
    });
    flowView.addEventListener("click", (event) => {
      const link = event.target.closest("[data-flow-tab]");
      if (link && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) {
        workbenchTab = link.dataset.flowTab;
      }
    });
    flowView.addEventListener("animationend", (event) => {
      const flowSteps = visibleSteps();
      const rows = flowSteps.querySelectorAll(flowSteps.id === "incident-flow-steps" ? "[data-traversed]" : ":scope > li");
      if (event.animationName === "flow-highlight" && event.target === Array.from(rows).at(-1)?.querySelector(".flow-card")) {
        pauseButton.disabled = true;
      }
    });
    $("#flow-controls").hidden = false;
    window.addEventListener("hashchange", () => showView(true));
    showView();
  }

  document.addEventListener("DOMContentLoaded", async () => {
    initFlowNavigation();
    initApiAccess();
    initThemeToggle();
    initDialogLightDismissFallback();
    initWorkbenchTabs();
    initInvestigationForm();
    initValidateSection();
    initRemediateSection();
    initApprovalDialog();
    initPreviewDialog();
    initFiltersAndHistory();
    initEvalRunner();
    loadHealth();
    await loadReports(0);

    const params = new URLSearchParams(window.location.search);
    const reportId = params.get("report");
    if (reportId) {
      await selectReport(reportId);
    }
  });
})();
