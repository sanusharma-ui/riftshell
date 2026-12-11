/* temp_monitor/web/app.js - Live SSE client & diagnostic renderer (pure vanilla JS) */
(() => {
  "use strict";

  const state = {
    runs: [],
    selectedRunId: null,
    currentRun: null,
    categoryFilter: "all",
    searchQuery: "",
    openEventIds: new Set(),
    liveTimerId: null,
  };

  const els = {
    connBadge: document.getElementById("conn-badge"),
    runSelect: document.getElementById("run-select"),
    downloadPdfLink: document.getElementById("download-pdf-link"),
    downloadJsonLink: document.getElementById("download-json-link"),
    clearRunsBtn: document.getElementById("clear-runs-btn"),
    reportBanner: document.getElementById("report-ready-banner"),
    reportBannerTitle: document.getElementById("report-banner-title"),
    reportBannerMeta: document.getElementById("report-banner-meta"),
    bannerPdfLink: document.getElementById("banner-pdf-link"),
    promptText: document.getElementById("prompt-text"),
    activityLine: document.getElementById("current-activity-line"),
    statusPill: document.getElementById("run-status-pill"),
    modePill: document.getElementById("run-mode-pill"),
    runIdPill: document.getElementById("run-id-pill"),
    failureCard: document.getElementById("failure-diag-card"),
    failureSeverityPill: document.getElementById("failure-severity-pill"),
    failureHeading: document.getElementById("failure-diag-heading"),
    failureCategoryTag: document.getElementById("failure-category-tag"),
    jumpCulpritBtn: document.getElementById("jump-culprit-btn"),
    failureWhyText: document.getElementById("failure-why-text"),
    failureWhereText: document.getElementById("failure-where-text"),
    failureFixText: document.getElementById("failure-fix-text"),
    failureEvidenceWrap: document.getElementById("failure-evidence-wrap"),
    failureEvidenceList: document.getElementById("failure-evidence-list"),
    thinkingCountBadge: document.getElementById("thinking-count-badge"),
    liveThinkingBox: document.getElementById("live-thinking-box"),
    liveThinkingPre: document.getElementById("live-thinking-pre"),
    llmThoughtsList: document.getElementById("llm-thoughts-list"),
    kpiDuration: document.getElementById("kpi-duration"),
    kpiTimestamps: document.getElementById("kpi-timestamps"),
    kpiModel: document.getElementById("kpi-model"),
    kpiProviderOrder: document.getElementById("kpi-provider-order"),
    kpiPhase: document.getElementById("kpi-phase"),
    kpiLlmCalls: document.getElementById("kpi-llm-calls"),
    kpiTools: document.getElementById("kpi-tools"),
    kpiToolHealth: document.getElementById("kpi-tool-health"),
    timelineAccordion: document.getElementById("timeline-accordion"),
    timelineHeading: document.getElementById("timeline-heading"),
    timelineCounter: document.getElementById("timeline-counter"),
    timelineList: document.getElementById("timeline-list"),
    filterInput: document.getElementById("timeline-filter-input"),
    toggleAllBtn: document.getElementById("toggle-all-btn"),
    toolsTotalBadge: document.getElementById("tools-total-badge"),
    toolChips: document.getElementById("tool-chips"),
    toolTableBody: document.getElementById("tool-table-body"),
    routingDl: document.getElementById("routing-dl"),
    fileEditPill: document.getElementById("file-edit-pill"),
    fileEditReason: document.getElementById("file-edit-reason"),
    fileEditDl: document.getElementById("file-edit-dl"),
    llmTotalBadge: document.getElementById("llm-total-badge"),
    providerTableBody: document.getElementById("provider-table-body"),
    planBlock: document.getElementById("plan-block"),
    planList: document.getElementById("plan-list"),
    filesBlock: document.getElementById("files-block"),
    filesInspected: document.getElementById("files-inspected-line"),
    filesModified: document.getElementById("files-modified-line"),
    finalOutputPre: document.getElementById("final-output-pre"),
  };

  function formatDuration(ms) {
    if (ms == null || Number.isNaN(ms)) return "0ms";
    const total = Math.max(0, Number(ms));
    if (total < 1000) return `${Math.round(total)}ms`;
    const secs = total / 1000;
    if (secs < 60) return secs < 10 ? `${secs.toFixed(1)}s` : `${Math.round(secs)}s`;
    let m = Math.floor(secs / 60);
    let s = Math.round(secs % 60);
    if (s === 60) { m += 1; s = 0; }
    return `${m}m ${s}s`;
  }

  function statusClass(status) {
    const low = String(status || "").toLowerCase();
    if (low === "completed" || low === "ok") return "pill-ok";
    if (low === "running") return "pill-info";
    if (low === "awaiting_approval" || low === "stopped" || low === "warn") return "pill-warn";
    if (low === "failed" || low === "error") return "pill-error";
    return "pill-muted";
  }

  function iconGlyph(ev) {
    const st = String(ev.status || "info").toLowerCase();
    if (st === "error") return "✕";
    if (ev.category === "shell") return ">_";
    if (ev.category === "provider" || ev.kind === "model_select") return "◈";
    if (ev.category === "thinking" || ev.kind === "evaluating") return "◌";
    if (ev.category === "routing") return "⇢";
    if (ev.category === "file") return "✎";
    if (ev.category === "approval") return "!";
    if (ev.category === "tool") return "⚙";
    if (st === "ok") return "✓";
    return "•";
  }

  function matchesFilter(ev) {
    const cat = state.categoryFilter;
    if (cat === "thinking") {
      const d = ev.details || {};
      if (!["thinking", "provider"].includes(ev.category) && !d.thinking_text && !d.decision_summary) {
        return false;
      }
    } else if (cat === "decisions") {
      if (!["routing", "provider", "thinking", "decision", "approval", "summary"].includes(ev.category)) {
        return false;
      }
    } else if (cat === "tools") {
      if (!["tool", "shell", "file"].includes(ev.category)) {
        return false;
      }
    } else if (cat === "errors") {
      if (ev.status !== "error" && ev.status !== "warn" && ev.category !== "error") {
        return false;
      }
    }

    const q = state.searchQuery.trim().toLowerCase();
    if (!q) return true;
    const hay = [
      ev.title,
      ev.badge,
      ev.tool_name,
      ev.provider,
      ev.model,
      ev.category,
      ev.status,
      JSON.stringify(ev.details || {}),
    ].join(" ").toLowerCase();
    return hay.includes(q);
  }

  function setConnBadge(text, cls) {
    els.connBadge.textContent = text;
    els.connBadge.className = `pill ${cls}`;
  }

  function syncToggleAllButton() {
    const items = els.timelineList.querySelectorAll("details.step-item");
    const allOpen = items.length > 0 && Array.prototype.every.call(items, (d) => d.open);
    els.toggleAllBtn.setAttribute("aria-expanded", String(allOpen));
  }

  function toggleAllTimeline(expand) {
    for (const d of els.timelineList.querySelectorAll("details.step-item")) {
      d.open = expand;
      const eid = d.dataset.eventId;
      if (eid) {
        if (expand) state.openEventIds.add(eid);
        else state.openEventIds.delete(eid);
      }
    }
    syncToggleAllButton();
  }

  function renderRunSelector() {
    const select = els.runSelect;
    select.textContent = "";
    if (!state.runs.length) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = "No runs yet";
      select.appendChild(opt);
      return;
    }
    for (const item of state.runs) {
      const opt = document.createElement("option");
      opt.value = item.run_id;
      const shortPrompt = (item.prompt || "(empty)").slice(0, 46);
      opt.textContent = `${item.status.toUpperCase()} · ${shortPrompt} (${item.duration_text || "0ms"})`;
      if (item.run_id === state.selectedRunId) opt.selected = true;
      select.appendChild(opt);
    }
  }

  function updateDownloadLinks(run) {
    if (!run) {
      els.downloadPdfLink.setAttribute("aria-disabled", "true");
      els.downloadJsonLink.setAttribute("aria-disabled", "true");
      els.reportBanner.hidden = true;
      return;
    }
    const rid = encodeURIComponent(run.run_id);
    const pdfHref = `/api/runs/${rid}/report.pdf`;
    const jsonHref = `/api/runs/${rid}/report.json`;
    els.downloadPdfLink.href = pdfHref;
    els.downloadPdfLink.download = `report-${run.run_id}.pdf`;
    els.downloadPdfLink.setAttribute("aria-disabled", "false");

    els.downloadJsonLink.href = jsonHref;
    els.downloadJsonLink.download = `report-${run.run_id}.json`;
    els.downloadJsonLink.setAttribute("aria-disabled", "false");

    const finished = run.status && run.status !== "running";
    if (finished) {
      els.reportBanner.hidden = false;
      els.reportBannerTitle.textContent = `Task ${run.status} — report.pdf ready for direct download`;
      els.reportBannerMeta.textContent = `${run.step_count || 0} steps · ${run.llm_call_count || 0} LLM turns · ${run.total_tool_calls || 0} tool calls · ${run.duration_text || "0ms"}`;
      els.bannerPdfLink.href = pdfHref;
      els.bannerPdfLink.download = `report-${run.run_id}.pdf`;
    } else {
      els.reportBanner.hidden = true;
    }
  }

  function renderToolStats(run) {
    const stats = (run && run.tool_stats) || {};
    const names = Object.keys(stats);
    els.toolsTotalBadge.textContent = `${(run && run.total_tool_calls) || 0} calls`;

    els.toolChips.textContent = "";
    for (const name of names) {
      const st = stats[name];
      const chip = document.createElement("span");
      chip.className = "tool-chip";
      const nm = document.createElement("span");
      nm.textContent = name;
      const cnt = document.createElement("span");
      cnt.className = "tool-chip-count";
      cnt.textContent = `×${st.calls}`;
      chip.append(nm, cnt);
      els.toolChips.appendChild(chip);
    }

    els.toolTableBody.textContent = "";
    if (!names.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 4;
      td.className = "muted-cell";
      td.textContent = "No tools called yet.";
      tr.appendChild(td);
      els.toolTableBody.appendChild(tr);
      return;
    }
    for (const name of names) {
      const st = stats[name];
      const tr = document.createElement("tr");
      const c1 = document.createElement("td");
      c1.className = "mono";
      c1.textContent = name;
      const c2 = document.createElement("td");
      c2.className = "mono";
      c2.textContent = String(st.calls || 0);
      const c3 = document.createElement("td");
      c3.className = "mono";
      c3.textContent = `${st.succeeded || 0} / ${st.failed || 0}`;
      const c4 = document.createElement("td");
      c4.className = "mono";
      c4.textContent = `${st.total_text || "0ms"} (avg ${st.avg_text || "0ms"})`;
      tr.append(c1, c2, c3, c4);
      els.toolTableBody.appendChild(tr);
    }
  }

  function renderRouting(run) {
    const dl = els.routingDl;
    dl.textContent = "";
    const routing = (run && run.routing) || {};
    const rows = [
      ["Selected Path", routing.selected_path || "—"],
      ["Reason", routing.reason || "—"],
      ["Query Intent", routing.query_kind ? `${routing.query_kind} (score=${routing.score ?? "—"}, margin=${routing.margin ?? "—"})` : "—"],
      ["Workspace Edit", String(Boolean(routing.workspace_action))],
      ["Working Dir", (run && run.cwd) || "—"],
      ["Workspace Root", (run && run.workspace_root) || "—"],
    ];
    for (const [k, v] of rows) {
      const dt = document.createElement("dt");
      dt.textContent = k;
      const dd = document.createElement("dd");
      dd.textContent = v;
      dl.append(dt, dd);
    }
  }

  function renderFileEditStatus(run) {
    const fe = run && run.file_edit_report;
    els.fileEditDl.textContent = "";
    if (!fe) {
      els.fileEditPill.textContent = "N/A";
      els.fileEditPill.className = "pill pill-muted";
      els.fileEditReason.textContent = "Waiting for run…";
      return;
    }
    const code = fe.status_code || "not_edited";
    els.fileEditPill.textContent = code === "applied" ? "EDITED" : (code === "staged" ? "STAGED" : "NOT EDITED");
    els.fileEditPill.className = `pill ${code === "applied" ? "pill-ok" : (code === "staged" ? "pill-warn" : "pill-error")}`;
    els.fileEditReason.textContent = fe.reason || fe.status_label || "";

    const rows = [
      ["Verdict", fe.status_label || "—"],
      ["Edit Attempts", `${fe.edit_attempts || 0} total (${fe.edit_succeeded || 0} ok / ${fe.edit_failed || 0} failed)`],
      ["Files Staged", (fe.files_staged || []).join(", ") || "none"],
      ["Applied to Disk", (fe.files_applied || []).join(", ") || "none"],
    ];
    for (const [k, v] of rows) {
      const dt = document.createElement("dt");
      dt.textContent = k;
      const dd = document.createElement("dd");
      dd.textContent = v;
      els.fileEditDl.append(dt, dd);
    }
  }

  function renderProviders(run) {
    const calls = (run && run.provider_calls) || [];
    els.llmTotalBadge.textContent = `${calls.length} turn${calls.length === 1 ? "" : "s"}`;
    els.providerTableBody.textContent = "";
    if (!calls.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 4;
      td.className = "muted-cell";
      td.textContent = "No LLM turns yet.";
      tr.appendChild(td);
      els.providerTableBody.appendChild(tr);
      return;
    }
    for (const pc of calls) {
      const tr = document.createElement("tr");
      const c1 = document.createElement("td");
      c1.className = "mono";
      c1.textContent = `#${pc.index}`;
      const c2 = document.createElement("td");
      c2.className = "mono";
      c2.textContent = `${pc.provider} / ${pc.model}`;
      const c3 = document.createElement("td");
      c3.className = "mono";
      c3.textContent = `${pc.duration_text || "0ms"} (~${pc.estimated_prompt_tokens || 0}t)`;
      const c4 = document.createElement("td");
      c4.className = "mono";
      const toolsStr = (pc.tool_calls_returned || []).length ? ` -> ${pc.tool_calls_returned.join(", ")}` : "";
      c4.textContent = `${pc.outcome || ""}${toolsStr}${pc.error ? ` | ERR: ${pc.error.slice(0, 60)}` : ""}`;
      tr.append(c1, c2, c3, c4);
      els.providerTableBody.appendChild(tr);
    }
  }

  function renderPlanAndOutput(run) {
    const planItems = (run && run.plan_items) || [];
    if (planItems.length) {
      els.planBlock.hidden = false;
      els.planList.textContent = "";
      for (const item of planItems) {
        const li = document.createElement("li");
        if (typeof item === "object" && item !== null) {
          const st = String(item.status || "pending").toUpperCase();
          li.textContent = `[${st}] ${item.title || item.step || item.description || JSON.stringify(item)}`;
        } else {
          li.textContent = String(item);
        }
        els.planList.appendChild(li);
      }
    } else {
      els.planBlock.hidden = true;
    }

    const inspected = (run && run.files_inspected) || [];
    const modified = (run && run.files_modified) || [];
    if (inspected.length || modified.length) {
      els.filesBlock.hidden = false;
      els.filesInspected.textContent = inspected.length ? `Inspected (${inspected.length}): ${inspected.join(", ")}` : "";
      els.filesModified.textContent = modified.length ? `Staged / Modified (${modified.length}): ${modified.join(", ")}` : "";
    } else {
      els.filesBlock.hidden = true;
    }

    const codeEl = els.finalOutputPre.querySelector("code");
    if (!run || (!run.final_message && !run.final_command)) {
      codeEl.textContent = run && run.status === "running" ? "Execution in progress…" : "No completed output yet.";
    } else {
      const parts = [];
      if (run.final_action) parts.push(`Action: ${run.final_action}`);
      if (run.final_command) parts.push(`Command: ${run.final_command}`);
      if (run.final_message) parts.push(run.final_message);
      codeEl.textContent = parts.join("\n\n");
    }
  }

  function appendCodeSection(parent, heading, text, variant = "") {
    const lbl = document.createElement("p");
    lbl.className = "detail-label";
    lbl.textContent = heading;
    const pre = document.createElement("pre");
    const cls = variant === true || variant === "error"
      ? " is-error"
      : (variant === "thinking" ? " is-thinking" : "");
    pre.className = `code-box${cls}`;
    pre.setAttribute("role", "region");
    pre.setAttribute("aria-label", heading);
    pre.tabIndex = 0;
    const code = document.createElement("code");
    code.textContent = text;
    pre.appendChild(code);
    parent.append(lbl, pre);
  }

  function renderFailureDiagnosis(run) {
    const diag = run && run.failure_diagnosis;
    if (!diag || (!diag.failed && diag.severity === "ok")) {
      els.failureCard.hidden = true;
      els.jumpCulpritBtn.hidden = true;
      els.jumpCulpritBtn.dataset.seq = "";
      return;
    }
    els.failureCard.hidden = false;
    const isErr = diag.severity === "error" || diag.failed;
    els.failureCard.classList.toggle("is-warn", !isErr);
    els.failureSeverityPill.textContent = isErr ? "FAILURE ROOT CAUSE" : "WARNING";
    els.failureSeverityPill.className = `pill ${isErr ? "pill-error" : "pill-warn"}`;
    els.failureHeading.textContent = diag.headline || "Execution Issue Detected";
    els.failureCategoryTag.textContent = diag.category || "diagnostic";
    els.failureWhyText.textContent = diag.why || "—";
    els.failureWhereText.textContent = diag.where || "—";
    els.failureFixText.textContent = diag.suggested_fix || "Inspect the timeline step details below.";

    if (diag.culprit_event_seq != null) {
      els.jumpCulpritBtn.hidden = false;
      els.jumpCulpritBtn.dataset.seq = String(diag.culprit_event_seq);
      els.jumpCulpritBtn.textContent = `Jump to Step #${diag.culprit_event_seq}`;
    } else {
      els.jumpCulpritBtn.hidden = true;
      els.jumpCulpritBtn.dataset.seq = "";
    }

    const evList = diag.evidence || [];
    els.failureEvidenceList.textContent = "";
    if (evList.length) {
      els.failureEvidenceWrap.hidden = false;
      for (const item of evList) {
        const li = document.createElement("li");
        li.textContent = String(item);
        els.failureEvidenceList.appendChild(li);
      }
    } else {
      els.failureEvidenceWrap.hidden = true;
    }
  }

  function renderLlmThoughts(run) {
    const live = (run && run.live_thinking) || "";
    if (live.trim()) {
      els.liveThinkingBox.hidden = false;
      els.liveThinkingPre.querySelector("code").textContent = live;
    } else {
      els.liveThinkingBox.hidden = true;
      els.liveThinkingPre.querySelector("code").textContent = "";
    }

    const thoughts = (run && run.llm_thoughts) || [];
    els.thinkingCountBadge.textContent = `${thoughts.length} turn${thoughts.length === 1 ? "" : "s"}`;
    els.llmThoughtsList.textContent = "";
    if (!thoughts.length) {
      const p = document.createElement("p");
      p.className = "meta-line";
      p.textContent = run && run.status === "running"
        ? "Waiting for model turn response…"
        : "No LLM turns recorded in this run.";
      els.llmThoughtsList.appendChild(p);
      return;
    }

    for (let i = thoughts.length - 1; i >= 0; i -= 1) {
      const t = thoughts[i];
      const details = document.createElement("details");
      details.className = "thought-item";
      const tid = `thought-${run.run_id}-${t.turn}`;
      details.dataset.thoughtId = tid;
      if (state.openEventIds.has(tid) || i === thoughts.length - 1) {
        details.open = true;
      }

      const summary = document.createElement("summary");
      const turnTag = document.createElement("span");
      turnTag.className = "mono-tag";
      turnTag.textContent = `Turn #${t.turn}`;
      const modelSpan = document.createElement("span");
      modelSpan.textContent = `${t.provider || ""}/${t.model || ""}`;
      const actPill = document.createElement("span");
      actPill.className = `pill ${t.error ? "pill-error" : ((t.tool_calls || []).length ? "pill-ok" : "pill-info")}`;
      actPill.textContent = (t.tool_calls || []).length ? `${t.tool_calls.length} tools` : (t.parsed_action || t.outcome || "reply");
      const dur = document.createElement("span");
      dur.className = "step-duration";
      dur.textContent = t.duration_text || "";
      summary.append(turnTag, modelSpan, actPill, dur);

      const body = document.createElement("div");
      body.className = "thought-body";

      if (t.decision_summary) {
        const callout = document.createElement("p");
        callout.className = "decision-callout";
        callout.textContent = t.decision_summary;
        body.appendChild(callout);
      }
      if (t.thinking_text) {
        appendCodeSection(body, "Internal Thinking (<think> / Reasoning)", t.thinking_text, "thinking");
      } else {
        const note = document.createElement("p");
        note.className = "meta-line";
        note.textContent = "No hidden <think> tokens emitted on this turn (reasoning disabled or model returned direct output).";
        body.appendChild(note);
      }
      if ((t.tool_calls || []).length) {
        appendCodeSection(body, "Planned Tool Calls", JSON.stringify(t.tool_calls, null, 2));
      }
      if (t.assistant_text) {
        appendCodeSection(body, "Raw Model Output", t.assistant_text);
      }
      if (t.diagnostics && Object.keys(t.diagnostics).length) {
        appendCodeSection(body, "Provider Diagnostics", JSON.stringify(t.diagnostics, null, 2));
      }
      if (t.error) {
        appendCodeSection(body, "Turn Error", t.error, "error");
      }

      details.append(summary, body);
      els.llmThoughtsList.appendChild(details);
    }
  }

  function renderTimeline(run) {
    const events = (run && run.events) || [];
    const filtered = events.filter(matchesFilter);

    if (!run) {
      els.timelineHeading.textContent = "No steps recorded yet";
      els.timelineCounter.textContent = "0 events";
    } else if (run.status === "running") {
      els.timelineHeading.textContent = `Running · ${events.length} step${events.length === 1 ? "" : "s"} in ${run.duration_text || "0ms"}`;
      els.timelineCounter.textContent = `${filtered.length} / ${events.length} events`;
    } else {
      els.timelineHeading.textContent = `${run.status.charAt(0).toUpperCase() + run.status.slice(1)} ${events.length} step${events.length === 1 ? "" : "s"} in ${run.duration_text || "0ms"}`;
      els.timelineCounter.textContent = `${filtered.length} / ${events.length} events`;
    }

    els.timelineList.textContent = "";
    if (!filtered.length) {
      const div = document.createElement("div");
      div.className = "empty-state";
      div.textContent = events.length
        ? "No events match the current filter."
        : "Run an @orbit prompt in RiftShell to watch every routing decision, model call, tool invocation, argument, output, and timing live.";
      els.timelineList.appendChild(div);
      syncToggleAllButton();
      return;
    }

    const culpritSeq = run && run.failure_diagnosis ? run.failure_diagnosis.culprit_event_seq : null;
    for (const ev of filtered) {
      const details = document.createElement("details");
      const isCulprit = culpritSeq != null && Number(ev.seq) === Number(culpritSeq);
      details.className = `step-item status-${ev.status || "info"}${isCulprit ? " is-culprit" : ""}`;
      details.dataset.eventId = ev.id;
      details.dataset.seq = String(ev.seq);
      details.setAttribute("role", "listitem");
      if (state.openEventIds.has(ev.id)) {
        details.open = true;
      }

      const summary = document.createElement("summary");

      const icon = document.createElement("span");
      icon.className = `step-icon st-${ev.status || "info"}`;
      icon.setAttribute("aria-hidden", "true");
      icon.textContent = iconGlyph(ev);

      const title = document.createElement("span");
      title.className = "step-title";
      title.textContent = ev.title || "(event)";

      summary.append(icon, title);

      if (ev.badge) {
        const badge = document.createElement("code");
        badge.className = "step-badge";
        badge.textContent = ev.badge;
        summary.appendChild(badge);
      }

      if (ev.tool_name && ev.tool_call_index) {
        const cnt = document.createElement("span");
        cnt.className = "step-tool-count";
        cnt.textContent = `${ev.tool_name} #${ev.tool_call_index}`;
        summary.appendChild(cnt);
      }

      const dur = document.createElement("span");
      dur.className = "step-duration";
      if (ev.duration_text) {
        dur.textContent = `- ${ev.duration_text}`;
      } else if (ev.status === "running") {
        dur.textContent = "running…";
      } else {
        dur.textContent = `+${formatDuration(ev.offset_ms || 0)}`;
      }
      summary.appendChild(dur);

      const body = document.createElement("div");
      body.className = "step-body";

      const meta = document.createElement("div");
      meta.className = "step-meta-row";
      const metaItems = [
        `#${ev.seq}`,
        `Time: ${ev.timestamp || "-"}`,
        `Offset: +${formatDuration(ev.offset_ms || 0)}`,
        `Category: ${ev.category || "-"}`,
        `Status: ${ev.status || "-"}`,
      ];
      if (ev.provider || ev.model) {
        metaItems.push(`Model: ${ev.provider || ""}${ev.model ? `/${ev.model}` : ""}`);
      }
      for (const m of metaItems) {
        const span = document.createElement("span");
        span.textContent = m;
        meta.appendChild(span);
      }
      body.appendChild(meta);

      const d = ev.details || {};
      if (d.decision_summary) {
        const callout = document.createElement("p");
        callout.className = "decision-callout";
        callout.textContent = String(d.decision_summary);
        body.appendChild(callout);
      }
      if (d.thinking_text) {
        appendCodeSection(body, "LLM Internal Thinking (<think> / Reasoning)", String(d.thinking_text), "thinking");
      }
      if (d.arguments && Object.keys(d.arguments).length) {
        appendCodeSection(body, "Tool Arguments", JSON.stringify(d.arguments, null, 2));
      }
      if (d.assistant_text) {
        appendCodeSection(body, "AI Raw Output / Decision Payload", String(d.assistant_text));
      }
      if (d.output) {
        appendCodeSection(body, "Output / Observation", String(d.output));
      }
      if (d.error) {
        appendCodeSection(body, "Error Details", String(d.error), "error");
      }
      if (d.provider_diagnostics && Object.keys(d.provider_diagnostics).length) {
        appendCodeSection(body, "Provider & Context Diagnostics", JSON.stringify(d.provider_diagnostics, null, 2));
      }
      if (d.prompt_preview) {
        appendCodeSection(body, "Prompt Tail Sent to Model", String(d.prompt_preview));
      }

      const rest = {};
      for (const [k, v] of Object.entries(d)) {
        if (
          ![
            "arguments", "assistant_text", "output", "error",
            "thinking_text", "decision_summary", "provider_diagnostics", "prompt_preview",
          ].includes(k)
          && v !== ""
          && v != null
        ) {
          rest[k] = v;
        }
      }
      if (Object.keys(rest).length) {
        appendCodeSection(body, "Diagnostic Metadata", JSON.stringify(rest, null, 2));
      }

      details.append(summary, body);
      els.timelineList.appendChild(details);
    }

    syncToggleAllButton();
  }

  function renderAll() {
    renderRunSelector();
    const run = state.currentRun;
    updateDownloadLinks(run);

    if (!run) {
      els.promptText.textContent = "Waiting for an @orbit command from RiftShell…";
      els.activityLine.textContent = "Run any @orbit command in RiftShell to stream live decisions, tool calls, timings, and diagnostics here.";
      els.statusPill.textContent = "IDLE";
      els.statusPill.className = "pill pill-muted";
      els.modePill.hidden = true;
      els.runIdPill.hidden = true;
      els.kpiDuration.textContent = "0ms";
      els.kpiTimestamps.textContent = "Waiting…";
      els.kpiModel.textContent = "—";
      els.kpiProviderOrder.textContent = "Order: —";
      els.kpiPhase.textContent = "Idle";
      els.kpiLlmCalls.textContent = "0 LLM call(s)";
      els.kpiTools.textContent = "0";
      els.kpiToolHealth.textContent = "0 failed · 0 events";
      renderFailureDiagnosis(null);
      renderLlmThoughts(null);
      renderToolStats(null);
      renderRouting(null);
      renderFileEditStatus(null);
      renderProviders(null);
      renderPlanAndOutput(null);
      renderTimeline(null);
      return;
    }

    els.promptText.textContent = run.prompt || "(empty prompt)";
    els.activityLine.textContent = run.current_activity || "";
    els.statusPill.textContent = String(run.status || "running").toUpperCase();
    els.statusPill.className = `pill ${statusClass(run.status)}`;

    if (run.orbit_mode) {
      els.modePill.hidden = false;
      els.modePill.textContent = `Mode: ${run.orbit_mode}`;
    } else {
      els.modePill.hidden = true;
    }
    els.runIdPill.hidden = false;
    els.runIdPill.textContent = run.run_id;

    els.kpiDuration.textContent = run.duration_text || formatDuration(run.duration_ms);
    els.kpiTimestamps.textContent = run.ended_at ? `${run.started_at} -> ${run.ended_at}` : `Started ${run.started_at}`;

    const activeLabel = run.active_provider || run.active_model
      ? `${run.active_provider || "local"} · ${run.active_model || "—"}`
      : "Local / Rule Router";
    els.kpiModel.textContent = activeLabel;
    els.kpiProviderOrder.textContent = `Order: ${(run.provider_order || []).join(" -> ") || "—"}`;

    els.kpiPhase.textContent = run.current_phase || "Running";
    els.kpiLlmCalls.textContent = `${run.llm_call_count || 0} LLM call(s)`;
    els.kpiTools.textContent = String(run.total_tool_calls || 0);
    els.kpiToolHealth.textContent = `${run.total_tool_failures || 0} failed · ${run.step_count || 0} events`;

    renderFailureDiagnosis(run);
    renderLlmThoughts(run);
    renderToolStats(run);
    renderRouting(run);
    renderFileEditStatus(run);
    renderProviders(run);
    renderPlanAndOutput(run);
    renderTimeline(run);
  }

  async function fetchRun(runId) {
    if (!runId) return;
    try {
      const resp = await fetch(`/api/runs/${encodeURIComponent(runId)}`, { cache: "no-store" });
      if (!resp.ok) return;
      const run = await resp.json();
      state.selectedRunId = run.run_id;
      state.currentRun = run;
      renderAll();
    } catch {
      // ignore transient network errors
    }
  }

  async function fetchState() {
    try {
      const resp = await fetch("/api/state", { cache: "no-store" });
      if (!resp.ok) return;
      applyStateSnapshot(await resp.json());
    } catch {
      // ignore
    }
  }

  function applyStateSnapshot(snap) {
    state.runs = snap.runs || [];
    if (snap.current_run) {
      if (!state.selectedRunId || state.selectedRunId === snap.current_run.run_id) {
        state.selectedRunId = snap.current_run.run_id;
        state.currentRun = snap.current_run;
      }
    } else if (!state.runs.length) {
      state.selectedRunId = null;
      state.currentRun = null;
    }
    renderAll();
  }

  function applyIncrementalEvent(payload) {
    const rid = payload.run_id;
    const summary = payload.summary;
    if (summary) {
      const idx = state.runs.findIndex((r) => r.run_id === rid);
      if (idx >= 0) state.runs[idx] = summary;
      else state.runs.unshift(summary);
    }

    // Automatically follow the latest active run if user hasn't pinned an older run
    if (!state.currentRun || state.selectedRunId === rid) {
      if (!state.currentRun || state.currentRun.run_id !== rid) {
        fetchRun(rid);
        return;
      }
      const run = state.currentRun;
      if (summary) {
        run.status = summary.status;
        run.duration_ms = summary.duration_ms;
        run.duration_text = summary.duration_text;
        run.active_provider = summary.active_provider;
        run.active_model = summary.active_model;
        run.current_phase = summary.current_phase;
        run.current_activity = summary.current_activity;
        run.step_count = summary.step_count;
        run.llm_call_count = summary.llm_call_count;
        run.total_tool_calls = summary.tool_call_count;
        run.total_tool_failures = summary.tool_failure_count;
        run.report_ready = summary.report_ready;
      }
      if (payload.tool_stats) run.tool_stats = payload.tool_stats;
      if (payload.routing) run.routing = payload.routing;
      if (payload.plan_items) run.plan_items = payload.plan_items;
      if (payload.provider_call) {
        run.provider_calls = run.provider_calls || [];
        run.provider_calls.push(payload.provider_call);
      }
      if (payload.llm_thought) {
        run.llm_thoughts = run.llm_thoughts || [];
        run.llm_thoughts.push(payload.llm_thought);
      }
      if (typeof payload.live_thinking === "string") {
        run.live_thinking = payload.live_thinking;
      }
      if (payload.event) {
        run.events = run.events || [];
        const ev = payload.event;
        const pos = run.events.findIndex((x) => x.id === ev.id);
        if (pos >= 0) run.events[pos] = ev;
        else run.events.push(ev);
      }
      renderAll();
    } else {
      renderRunSelector();
    }
  }

  function connectSSE() {
    const source = new EventSource("/api/events");
    source.addEventListener("open", () => setConnBadge("Live Stream", "pill-ok"));
    source.addEventListener("init", (e) => {
      setConnBadge("Live Stream", "pill-ok");
      try {
        applyStateSnapshot(JSON.parse(e.data));
      } catch { /* ignore */ }
    });
    source.addEventListener("run_started", (e) => {
      try {
        const run = JSON.parse(e.data);
        state.selectedRunId = run.run_id;
        state.currentRun = run;
        state.openEventIds.clear();
        const summary = {
          run_id: run.run_id,
          prompt: run.prompt,
          status: run.status,
          duration_text: run.duration_text,
          duration_ms: run.duration_ms,
        };
        state.runs = [summary, ...state.runs.filter((r) => r.run_id !== run.run_id)];
        renderAll();
      } catch { /* ignore */ }
    });
    source.addEventListener("event", (e) => {
      try {
        applyIncrementalEvent(JSON.parse(e.data));
      } catch { /* ignore */ }
    });
    source.addEventListener("run_finished", (e) => {
      try {
        const run = JSON.parse(e.data);
        if (!state.selectedRunId || state.selectedRunId === run.run_id) {
          state.selectedRunId = run.run_id;
          state.currentRun = run;
        }
        fetchState();
      } catch { /* ignore */ }
    });
    source.addEventListener("reset", () => {
      state.runs = [];
      state.selectedRunId = null;
      state.currentRun = null;
      state.openEventIds.clear();
      renderAll();
    });
    source.addEventListener("error", () => {
      setConnBadge("Reconnecting…", "pill-warn");
    });
  }

  // Event listeners (zero inline onclick handlers)
  els.runSelect.addEventListener("change", () => {
    const rid = els.runSelect.value;
    if (rid) fetchRun(rid);
  });

  els.filterInput.addEventListener("input", () => {
    state.searchQuery = els.filterInput.value;
    renderTimeline(state.currentRun);
  });

  for (const chip of document.querySelectorAll(".filter-chips .chip")) {
    chip.addEventListener("click", () => {
      state.categoryFilter = chip.dataset.filter || "all";
      for (const other of document.querySelectorAll(".filter-chips .chip")) {
        const active = other === chip;
        other.classList.toggle("is-active", active);
        other.setAttribute("aria-pressed", String(active));
      }
      renderTimeline(state.currentRun);
    });
  }

  // Native Invoker Command support + graceful click fallback for older browsers
  document.addEventListener("command", (event) => {
    if (event.command !== "--toggle-all" || event.target !== els.timelineAccordion) return;
    const expand = event.source.getAttribute("aria-expanded") !== "true";
    toggleAllTimeline(expand);
  }, { capture: true });

  if (!Object.hasOwn(HTMLButtonElement.prototype, "commandForElement")) {
    els.toggleAllBtn.addEventListener("click", () => {
      const expand = els.toggleAllBtn.getAttribute("aria-expanded") !== "true";
      toggleAllTimeline(expand);
    });
  }

  // Track user's open/closed details across live re-renders (toggle does not bubble -> capture)
  document.addEventListener("toggle", (event) => {
    const target = event.target;
    if (!(target instanceof HTMLDetailsElement)) return;
    if (target.matches("#timeline-list > details.step-item")) {
      const eid = target.dataset.eventId;
      if (eid) {
        if (target.open) state.openEventIds.add(eid);
        else state.openEventIds.delete(eid);
      }
      syncToggleAllButton();
    } else if (target.matches("#llm-thoughts-list > details.thought-item")) {
      const tid = target.dataset.thoughtId;
      if (tid) {
        if (target.open) state.openEventIds.add(tid);
        else state.openEventIds.delete(tid);
      }
    }
  }, { capture: true });

  els.jumpCulpritBtn.addEventListener("click", () => {
    const seq = els.jumpCulpritBtn.dataset.seq;
    if (!seq) return;
    // Reset category filter to All if the culprit step is filtered out
    let target = els.timelineList.querySelector(`details.step-item[data-seq="${CSS.escape(seq)}"]`);
    if (!target) {
      state.categoryFilter = "all";
      state.searchQuery = "";
      els.filterInput.value = "";
      for (const chip of document.querySelectorAll(".filter-chips .chip")) {
        const active = chip.dataset.filter === "all";
        chip.classList.toggle("is-active", active);
        chip.setAttribute("aria-pressed", String(active));
      }
      renderTimeline(state.currentRun);
      target = els.timelineList.querySelector(`details.step-item[data-seq="${CSS.escape(seq)}"]`);
    }
    if (target instanceof HTMLDetailsElement) {
      target.open = true;
      if (target.dataset.eventId) state.openEventIds.add(target.dataset.eventId);
      target.scrollIntoView({ behavior: "smooth", block: "center" });
      const sum = target.querySelector("summary");
      if (sum instanceof HTMLElement) sum.focus();
      syncToggleAllButton();
    }
  });

  els.clearRunsBtn.addEventListener("click", async () => {
    try {
      await fetch("/api/clear", { method: "POST" });
    } catch { /* ignore */ }
  });

  // Periodic light refresh while a run is actively running so elapsed time ticks smoothly
  state.liveTimerId = window.setInterval(() => {
    if (state.currentRun && state.currentRun.status === "running") {
      fetchRun(state.currentRun.run_id);
    }
  }, 1500);

  connectSSE();
  fetchState();
})();
