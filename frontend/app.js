/* AEGIS — SRE Incident Workbench Logic */

(() => {
  "use strict";

  // -------------------------------------------------------------------------
  // State
  // -------------------------------------------------------------------------
  const state = {
    currentReport: null,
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
    const resp = await fetch(url, options);
    if (!resp.ok) {
      let msg = `Request failed (${resp.status})`;
      try {
        const body = await resp.json();
        if (body.detail) msg = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail);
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
      const mode = data.mock_mode ? "Mock Mode" : "Live Mode";
      const issueNote = data.provider_issue ? " (unconfigured)" : "";
      text.textContent = `${mode} · ${data.llm_provider}${issueNote}`;
    } catch (_) {
      pill.classList.remove("is-online");
      pill.classList.add("is-offline");
      text.textContent = "Agent unreachable";
    }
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
            role: "listitem",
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
        btn.addEventListener("click", () => selectReport(item.id));
        return btn;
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
    } catch (err) {
      showFormFeedback(`Could not load report ${reportId}: ${err.message}`, "error");
    }
  }

  // -------------------------------------------------------------------------
  // Render Full Incident Report
  // -------------------------------------------------------------------------
  function renderReport(report) {
    state.currentReport = report;
    $("#empty-state").hidden = true;
    $("#report-view").hidden = false;

    const inc = report.incident;
    const rc = report.root_cause;

    // Badges
    const modeLabel = (report.mode || "mock").toUpperCase();
    const provStatus = report.provider_status || "mock";
    const provBadgeClass =
      provStatus === "error" || provStatus === "unconfigured"
        ? "badge badge-critical"
        : "badge badge-neutral";

    $("#report-badges").replaceChildren(
      badgeForSeverity(inc.severity),
      badgeForApproval(report),
      el("span", {
        className: report.mode === "live" ? "badge badge-info" : "badge badge-neutral",
        textContent: `Mode: ${modeLabel}`,
      }),
      report.is_demo || report.mode === "mock"
        ? el("span", {
            id: "report-demo-badge",
            className: "badge badge-high",
            textContent: "DEMO DATA (SYNTHETIC)",
          })
        : null,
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
        ...refs.map((refId) => {
          const btn = el("button", {
            type: "button",
            className: "cite-chip",
            textContent: `[${refId}]`,
            title: `Jump to evidence ${refId}`,
          });
          btn.addEventListener("click", () => {
            switchWorkbenchTab("investigate");
            $("#evidence-source-filter").value = "all";
            $("#evidence-anomalies-only").checked = false;
            renderEvidenceTable();
            const targetRow = document.getElementById(`ev-row-${refId}`);
            if (targetRow) {
              targetRow.classList.add("is-highlighted");
              targetRow.scrollIntoView({ behavior: "smooth", block: "center" });
              setTimeout(() => targetRow.classList.remove("is-highlighted"), 2000);
            }
          });
          return btn;
        })
      );
    } else {
      refsWrap.hidden = true;
    }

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

    // Contradictory / Non-Supporting Evidence
    const contraWrap = $("#contradictory-wrap");
    const contraItems = rc.contradictory_evidence || [];
    if (contraWrap && contraItems.length) {
      contraWrap.hidden = false;
      $("#rca-contradictory-evidence").replaceChildren(
        ...contraItems.map((item) => el("li", { textContent: item }))
      );
    } else if (contraWrap) {
      contraWrap.hidden = true;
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

    $("#validate-services").replaceChildren(
      ...(val.affected_services || []).map((svc) =>
        el("span", { className: "badge badge-info mono", textContent: svc })
      )
    );

    const linkedEl = $("#validate-linked-evidence");
    if (linkedEl) {
      const evRefs = val.linked_evidence_refs || [];
      linkedEl.textContent =
        `Evidence: ${evRefs.length ? evRefs.join(", ") : "none"}` +
        (val.linked_change_id ? ` · Change: ${val.linked_change_id}` : "");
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
        baEl.textContent = `Before/After Fix: ${val.before_after_comparison.summary}`;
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
    const ackWrap = $("#remediate-ack-wrap");
    const execBtn = $("#remediate-execute-btn");
    const execOut = $("#remediate-exec-outcome");

    if (!plan) {
      banner.className = "validation-banner is-warn";
      banner.textContent = "Loading remediation plan and configuration diff…";
      ackWrap.hidden = true;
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

    ackWrap.hidden = vStatus !== "fail";
    if (vStatus !== "fail") $("#remediate-ack-fail").checked = false;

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
      plan.approval_status === "approved" &&
      Boolean(plan.allowlisted_action) &&
      plan.execution_status !== "executed";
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

      try {
        const fd = new FormData(form);
        const rawTs = String(fd.get("timestamp") || "").trim();
        let parsedTs = null;
        if (rawTs) {
          const dt = new Date(rawTs);
          if (!Number.isNaN(dt.getTime())) parsedTs = dt.toISOString();
        }
        const payload = {
          title: String(fd.get("title") || "").trim(),
          description: String(fd.get("description") || "").trim(),
          severity: String(fd.get("severity") || "high"),
          service: String(fd.get("service") || "").trim() || null,
          namespace: String(fd.get("namespace") || "").trim() || null,
          timestamp: parsedTs,
          labels: collectLabels(),
        };

        const report = await apiFetch("/investigate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });

        renderReport(report);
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
      if (approveRadio) approveRadio.checked = true;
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
    const buttons = Array.from(document.querySelectorAll(".chip-eval"));
    const summaryEl = $("#eval-metrics-summary");
    if (!buttons.length || !summaryEl) return;

    buttons.forEach((btn) => {
      btn.addEventListener("click", async () => {
        const scenario = btn.dataset.evalScenario;
        if (!scenario) return;
        buttons.forEach((b) => {
          b.disabled = true;
        });
        summaryEl.hidden = false;
        summaryEl.textContent = `Running live fault-injection scenario '${scenario}'…`;
        clearFormFeedback();

        try {
          const res = await apiFetch("/eval/run", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ scenario, allow_heuristic_baseline: true }),
          });
          const pct = Math.round((res.citation_precision || 0) * 100);
          summaryEl.textContent =
            `${res.scenario}: ${res.live_collectors}/${res.total_collectors} live collectors · ` +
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
          summaryEl.textContent = `Benchmark failed: ${err.message}`;
          showFormFeedback(`Benchmark failed: ${err.message}`, "error");
        } finally {
          buttons.forEach((b) => {
            b.disabled = false;
          });
        }
      });
    });
  }

  function initValidateSection() {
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
      btn.disabled = true;
      if (spinner) spinner.hidden = false;
      label.textContent = "Validating…";
      progress.hidden = false;
      progress.className = "form-feedback";
      progress.textContent = "Selecting regression tests and running isolated sandbox suite…";

      try {
        const useHist = Boolean($("#validate-use-history")?.checked);
        const validation = await apiFetch(
          `/reports/${encodeURIComponent(report.id)}/validate`,
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              max_tests: 3,
              budget_ms: 5000.0,
              use_benchmark_history: useHist,
            }),
          }
        );
        state.currentReport.validation_report = validation;
        state.currentReport.remediation_plan = null;
        renderValidationSection(state.currentReport);
        await ensureRemediationLoaded(state.currentReport);
        updateTabBadges(state.currentReport);
        progress.className = `form-feedback ${validation.status === "pass" ? "success" : "error"}`;
        progress.textContent = validation.summary;
      } catch (err) {
        progress.className = "form-feedback error";
        progress.textContent = `Validation failed: ${err.message}`;
      } finally {
        btn.disabled = false;
        if (spinner) spinner.hidden = true;
        label.textContent = "Run Fix Validation";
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
      const ack = Boolean($("#remediate-ack-fail")?.checked);
      try {
        const plan = await apiFetch(
          `/reports/${encodeURIComponent(report.id)}/remediation/decision`,
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              approved,
              approver,
              note,
              acknowledge_validation_failure: ack,
            }),
          }
        );
        state.currentReport.approved = approved;
        state.currentReport.remediation_plan = plan;
        renderReport(state.currentReport);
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
      try {
        const plan = await apiFetch(
          `/reports/${encodeURIComponent(report.id)}/remediation/execute`,
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ actor, dry_run: false }),
          }
        );
        state.currentReport.remediation_plan = plan;
        renderRemediationSection(state.currentReport);
        updateTabBadges(state.currentReport);
        showRemFeedback("Allowlisted remediation executed in isolated demo environment.", "success");
      } catch (err) {
        showRemFeedback(`Execution blocked: ${err.message}`, "error");
      }
    });
  }

  // -------------------------------------------------------------------------
  // Boot
  // -------------------------------------------------------------------------
  document.addEventListener("DOMContentLoaded", async () => {
    const consoleView = $("#console-view");
    if (consoleView) consoleView.hidden = false;
    const homeView = $("#home-view");
    if (homeView) homeView.hidden = true;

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
