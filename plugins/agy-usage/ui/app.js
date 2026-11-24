(function () {
  "use strict";

  const PROTOCOL_VERSION = "2026-01-26";
  const isStandalone = window.parent === window;
  const pendingRpc = new Map();
  let nextRpcId = 1, hostCapabilities = {}, displayMode = "inline", currentSnap = null;
  let activeView = "pool", activePeriod = "week", activeCurrency = "USD", includeExternal = false, exactOnly = false;
  const expandedProjects = new Set();
  const $ = (id) => document.getElementById(id);

  const postToHost = (msg) => window.parent.postMessage(msg, "*");
  const sendNotification = (method, params) => !isStandalone && postToHost({ jsonrpc: "2.0", method, params: params || {} });
  const escapeHtml = (s) =>
    String(s || "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  function sendRequest(method, params) {
    const id = nextRpcId++;
    return new Promise((resolve, reject) => {
      pendingRpc.set(id, { resolve, reject });
      postToHost({ jsonrpc: "2.0", id, method, params: params || {} });
    });
  }

  function applyHostContext(ctx) {
    if (!ctx) return;
    if (ctx.theme === "light" || ctx.theme === "dark") document.documentElement.dataset.theme = ctx.theme;
    if (ctx.displayMode) displayMode = ctx.displayMode;
    const vars = ctx.styles && ctx.styles.variables;
    if (vars && typeof vars === "object") {
      for (const [k, v] of Object.entries(vars)) {
        if (typeof v === "string" && k.startsWith("--")) document.documentElement.style.setProperty(k, v);
      }
    }
  }

  function fmtTokens(n) {
    const num = Number(n || 0);
    if (num >= 1e9) return (num / 1e9).toFixed(2) + "B";
    if (num >= 1e6) return (num / 1e6).toFixed(2) + "M";
    return num >= 1e3 ? (num / 1e3).toFixed(1) + "K" : String(Math.round(num));
  }

  function fmtMoney(usd, snap) {
    const val = Number(usd || 0);
    const rate = Number((snap && snap.settings && snap.settings.vnd_per_usd) || 25500);
    const usdStr = "$" + (val >= 100 ? val.toFixed(0) : val.toFixed(2));
    const vndVal = Math.round(val * rate);
    const vndStr = vndVal >= 1e6 ? (vndVal / 1e6).toFixed(2) + "M ₫" : vndVal.toLocaleString("en-US") + " ₫";
    if (activeCurrency === "VND") return vndStr;
    return activeCurrency === "BOTH" ? `${usdStr} · ${vndStr}` : usdStr;
  }

  function showBanner(msg, kind) {
    const el = $("banner");
    el.className = msg ? `banner ${kind || ""}` : "banner hidden";
    el.textContent = msg || "";
  }

  function setProgress(el, pct) {
    el.style.width = `${Math.max(0, Math.min(100, Number(pct || 0)))}%`;
    el.classList.remove("warn", "danger");
    if (pct >= 95) el.classList.add("danger");
    else if (pct >= 70) el.classList.add("warn");
  }

  function applyActiveView() {
    document.querySelectorAll(".view-tab").forEach((b) => {
      const on = b.dataset.view === activeView;
      b.classList.toggle("active", on);
      b.setAttribute("aria-selected", String(on));
    });
    if (!currentSnap) return;
    $("loading-skeleton").classList.add("hidden");
    $("pool-root").classList.toggle("hidden", activeView !== "pool");
    $("dashboard-body").classList.toggle("hidden", activeView !== "spend");
  }

  function renderChart(series, snap, isMonthly) {
    const host = $("daily-chart");
    $("chart-hover-info").textContent = "Hover a bar for details";
    if (!series || !series.length) { host.innerHTML = ""; return; }
    const maxCost = Math.max(0.01, ...series.map((d) => Number(d.cost_usd || 0)));
    const w = 700, step = w / series.length, barW = Math.max(10, step - 10);
    const labelEvery = isMonthly && series.length <= 10 ? 1 : 2;
    host.innerHTML =
      `<svg viewBox="0 0 ${w} 100" preserveAspectRatio="none">` +
      series.map((d, i) => {
        const cost = Number(d.cost_usd || 0), bh = Math.max(3, Math.round((cost / maxCost) * 76)), x = Math.round(i * step + (step - barW) / 2);
        const lbl = i % labelEvery === 0 ? (isMonthly ? d.date : d.date.slice(5)) : "";
        return (
          `<g class="bar-g" data-date="${escapeHtml(d.date)}" data-cost="${cost}" data-tok="${d.total_tokens}">` +
          `<rect x="${x}" y="${84 - bh}" width="${barW}" height="${bh}" rx="3" fill="var(--accent)" opacity="${cost > 0 ? "0.9" : "0.22"}"/>` +
          `<text x="${x + barW / 2}" y="97" text-anchor="middle" font-size="9" fill="var(--txt-3)">${escapeHtml(lbl)}</text></g>`
        );
      }).join("") + "</svg>";
    host.querySelectorAll(".bar-g").forEach((g) => {
      g.addEventListener("mouseenter", () => {
        $("chart-hover-info").textContent = `${g.dataset.date}: ${fmtMoney(g.dataset.cost, snap)} (${fmtTokens(g.dataset.tok)} tok)`;
      });
    });
  }

  function renderProjects(snap) {
    const q = ($("project-search").value || "").trim().toLowerCase();
    const list = (snap.projects || []).filter((p) => !q || p.name.toLowerCase().includes(q) || p.slug.includes(q));
    $("count-projects").textContent = String((snap.projects || []).length);
    const tbody = $("projects-tbody");
    $("projects-empty").classList.toggle("hidden", list.length > 0);
    if (!list.length) { tbody.innerHTML = ""; return; }
    const totalUsd = Math.max(0.0001, Number(snap.totals.cost_usd || 0));
    tbody.innerHTML = list.map((p) => {
      const share = Math.min(100, (Number(p.cost_usd) / totalUsd) * 100), isOpen = expandedProjects.has(p.slug);
      const convHtml = (p.recent_conversations || []).map((c) =>
        `<div class="conv-item"><span class="conv-title">[${escapeHtml(c.harness)}] ${escapeHtml(c.title)} · <code>${escapeHtml(c.top_model)}</code></span>` +
        `<span class="tabular">${c.share < 1 ? Math.round(c.share * 100) + "% · " : ""}${fmtMoney(c.cost_usd, snap)} (${fmtTokens(c.total_tokens)})</span></div>`
      ).join("");
      return (
        `<tr class="proj-row" data-slug="${escapeHtml(p.slug)}"><td>` +
        `<div class="proj-title">${isOpen ? "▾" : "▸"} ${escapeHtml(p.name)} <span class="badge subtle">${escapeHtml(p.harnesses.join("+"))}</span></div>` +
        `<div class="proj-path">${escapeHtml(p.path || "—")}</div><div class="mini-bar"><div style="width:${share.toFixed(1)}%"></div></div></td>` +
        `<td class="num"><b>${fmtMoney(p.cost_usd, snap)}</b><div class="muted-xs">${share.toFixed(1)}%</div></td>` +
        `<td class="num">${fmtTokens(p.total_tokens)}</td>` +
        `<td class="num hide-sm">${fmtTokens(p.uncached_input)} / ${fmtTokens(p.cache_read)} / ${fmtTokens(p.output)}</td>` +
        `<td class="num hide-xs">${p.conversations}</td></tr>` +
        (isOpen ? `<tr><td colspan="5" class="drill-cell"><div class="conv-list">${convHtml || "No conversations."}</div></td></tr>` : "")
      );
    }).join("");
    tbody.querySelectorAll("tr.proj-row").forEach((r) =>
      r.addEventListener("click", () => {
        const s = r.dataset.slug;
        expandedProjects.has(s) ? expandedProjects.delete(s) : expandedProjects.add(s);
        renderProjects(currentSnap);
      })
    );
  }

  function renderModels(snap) {
    const models = snap.models || [];
    $("count-models").textContent = String(models.length);
    $("models-tbody").innerHTML = models.map((m) =>
      `<tr><td><code>${escapeHtml(m.model)}</code></td><td class="hide-sm muted-sm">${escapeHtml(m.tier)}</td>` +
      `<td class="num">${m.steps}</td><td class="num">${fmtTokens(m.total_tokens)}</td><td class="num"><b>${fmtMoney(m.cost_usd, snap)}</b></td></tr>`
    ).join("");
  }

  function renderSnapshot(snap) {
    if (!snap || !snap.quota) return;
    currentSnap = snap;
    activePeriod = snap.period || activePeriod;
    includeExternal = Boolean(snap.include_external_harnesses);
    exactOnly = Boolean(snap.exact_only);
    if (snap.settings && snap.settings.currency && !window.__currencyChosenLocally) activeCurrency = snap.settings.currency;

    applyActiveView();
    document.querySelectorAll(".seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.period === activePeriod));
    document.querySelectorAll(".cur-btn").forEach((b) => b.classList.toggle("active", b.dataset.currency === activeCurrency));
    $("toggle-harnesses").classList.toggle("active", includeExternal);
    $("toggle-exact").classList.toggle("active", exactOnly);
    $("harness-badge").textContent = includeExternal ? "Antigravity + Claude + Codex" : "Antigravity Only";
    $("sync-meta").textContent = "Updated " + new Date((snap.generated_at || 0) * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });

    const q = snap.quota;
    $("window-badge").textContent = q.window_mode === "fixed_week" ? "Fixed Weekly" : "Rolling 7d";
    $("weekly-pct").textContent = q.weekly_pct.toFixed(1) + "%";
    $("weekly-fraction").textContent = `${fmtMoney(q.weekly_spent_usd, snap)} / ${fmtMoney(q.weekly_cap_usd, snap)}`;
    setProgress($("weekly-bar"), q.weekly_pct);
    $("weekly-remaining").textContent = "Left: " + fmtMoney(q.weekly_remaining_usd, snap);
    $("weekly-burn").textContent = "Burn: " + fmtMoney(q.burn_rate_daily_usd, snap) + "/d";
    $("weekly-projected").textContent = "Proj: " + q.projected_weekly_pct.toFixed(0) + "%/wk";
    $("calibration-note").textContent = q.calibration && q.calibration.pct
      ? `Calibrated to ${q.calibration.pct}% (cap ${fmtMoney(q.weekly_cap_usd, snap)})`
      : "Tip: enter your Antigravity % above to calibrate cap";

    $("sprint-pct-badge").textContent = q.sprint_5h_pct.toFixed(1) + "%";
    $("sprint-cost").textContent = fmtMoney(q.sprint_5h_spent_usd, snap);
    $("sprint-cap").textContent = "/ " + fmtMoney(q.sprint_5h_cap_usd, snap);
    setProgress($("sprint-bar"), q.sprint_5h_pct);
    $("sprint-tokens").textContent = fmtTokens(q.sprint_5h_tokens) + " tokens";

    const t = snap.totals, pr = snap.precision || {};
    $("total-cost").textContent = fmtMoney(t.cost_usd, snap);
    $("total-tokens").textContent = fmtTokens(t.total_tokens) + " tokens";
    const promptTot = Math.max(1, Number(t.uncached_input || 0) + Number(t.cache_read || 0));
    $("cache-ratio-badge").textContent = Math.round((Number(t.cache_read || 0) / promptTot) * 100) + "% cached";
    const tokSum = Math.max(1, Number(t.uncached_input || 0) + Number(t.cache_read || 0) + Number(t.output || 0));
    $("seg-input").style.width = ((t.uncached_input / tokSum) * 100).toFixed(1) + "%";
    $("seg-cache").style.width = ((t.cache_read / tokSum) * 100).toFixed(1) + "%";
    $("seg-output").style.width = ((t.output / tokSum) * 100).toFixed(1) + "%";
    $("tok-input").textContent = fmtTokens(t.uncached_input);
    $("tok-cache").textContent = fmtTokens(t.cache_read);
    $("tok-output").textContent = fmtTokens(t.output);
    $("precision-meta").textContent = Number(pr.estimated_tokens || 0) > 0
      ? `Exact: ${fmtTokens(pr.exact_tokens)} (${fmtMoney(pr.exact_cost_usd, snap)}) · Est: ${fmtTokens(pr.estimated_tokens)} (${fmtMoney(pr.estimated_cost_usd, snap)})`
      : `Exact logged: ${fmtTokens(pr.exact_tokens ?? t.total_tokens)} (${Number(pr.exact_conversations ?? t.conversations ?? 0)} convs)`;

    const useMonthly = activePeriod === "all" && Array.isArray(snap.monthly_series) && snap.monthly_series.length > 0;
    $("chart-title").textContent = useMonthly ? "All-Time Monthly Burn" : "14-Day Daily Burn";
    renderChart(useMonthly ? snap.monthly_series : snap.daily_series, snap, useMonthly);
    renderProjects(snap);
    renderModels(snap);
    if (window.AgyPoolView) window.AgyPoolView.render(snap);
  }

  async function callServer(name, args) {
    const reqArgs = Object.assign({}, args || {});
    if (currentSnap && reqArgs.period === undefined) reqArgs.period = activePeriod;
    if (currentSnap && name !== "app_save_settings") {
      if (reqArgs.include_external_harnesses === undefined) reqArgs.include_external_harnesses = includeExternal;
      if (reqArgs.exact_only === undefined) reqArgs.exact_only = exactOnly;
    }
    try {
      let res;
      if (isStandalone) {
        const resp = await fetch("/api/rpc", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name, arguments: reqArgs }) });
        res = await resp.json();
        if (!resp.ok) throw new Error((res && res.error) || `HTTP ${resp.status}`);
      } else {
        res = await sendRequest("tools/call", { name, arguments: reqArgs });
      }
      if (res && res.isError) {
        if ($("sync-meta").textContent === "Loading…") $("sync-meta").textContent = "Sync failed";
        showBanner((res.content && res.content[0] && res.content[0].text) || "Action failed", "error");
        return false;
      }
      if (res && res.structuredContent) renderSnapshot(res.structuredContent);
      return true;
    } catch (err) {
      if ($("sync-meta").textContent === "Loading…") $("sync-meta").textContent = "Sync failed";
      showBanner("Tool call failed: " + (err && err.message ? err.message : String(err)), "error");
      return false;
    }
  }

  async function startNewChat(prompt) {
    const text = String(prompt || "").trim() || "Start new session";
    if (!isStandalone && hostCapabilities.message) {
      try {
        await sendRequest("ui/message", { role: "user", content: [{ type: "text", text }], _meta: { "com.google.antigravity/message": { target: "new" } } });
        showBanner("Started new Antigravity chat.", "ok");
        return true;
      } catch (_) {}
    }
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) await navigator.clipboard.writeText(text);
      else {
        const ta = Object.assign(document.createElement("textarea"), { value: text });
        document.body.appendChild(ta); ta.select(); document.execCommand("copy"); ta.remove();
      }
      showBanner("Prompt copied to clipboard — paste into a new chat.", "ok");
    } catch (_) {
      showBanner("Prompt: " + text, "ok");
    }
    return false;
  }

  function syncResetVisibility() {
    const isFixed = $("set-window-mode").value === "fixed_week";
    $("wrap-reset-day").classList.toggle("hidden", !isFixed);
    $("wrap-reset-hour").classList.toggle("hidden", !isFixed);
  }

  function openSettingsModal() {
    if (!currentSnap) return;
    const s = currentSnap.settings;
    $("set-weekly-cap").value = s.weekly_cap_usd;
    $("set-sprint-cap").value = s.sprint_5h_cap_usd;
    $("set-window-mode").value = s.window_mode;
    $("set-vnd-rate").value = s.vnd_per_usd;
    $("set-reset-day").value = String(s.reset_weekday || 0);
    $("set-reset-hour").value = String(s.reset_hour || 0);
    syncResetVisibility();
    const header = `<div class="rate-row muted-xs"><span>Tier</span><span>Input</span><span>Cache Hit</span><span>Output</span></div>`;
    $("rates-editor").innerHTML = header + Object.entries(currentSnap.rate_table || {}).map(([tier, r]) =>
      `<div class="rate-row" data-tier="${escapeHtml(tier)}"><span>${escapeHtml(r.label || tier)}</span>` +
      `<input type="number" step="0.01" min="0" data-field="input" value="${r.input}">` +
      `<input type="number" step="0.001" min="0" data-field="cache_read" value="${r.cache_read}">` +
      `<input type="number" step="0.01" min="0" data-field="output" value="${r.output}"></div>`
    ).join("");
    $("settings-dialog").showModal();
  }

  function wireDomEvents() {
    document.querySelectorAll(".view-tab").forEach((b) =>
      b.addEventListener("click", () => { activeView = b.dataset.view; applyActiveView(); })
    );
    document.querySelectorAll(".seg-btn").forEach((b) =>
      b.addEventListener("click", () => {
        activePeriod = b.dataset.period;
        document.querySelectorAll(".seg-btn").forEach((btn) => btn.classList.toggle("active", btn === b));
        $("sync-meta").textContent = "Loading…";
        callServer("app_refresh_dashboard", { period: activePeriod, include_external_harnesses: includeExternal, exact_only: exactOnly });
      })
    );
    document.querySelectorAll(".cur-btn").forEach((b) =>
      b.addEventListener("click", () => {
        window.__currencyChosenLocally = true;
        activeCurrency = b.dataset.currency;
        if (currentSnap) renderSnapshot(currentSnap);
        callServer("app_save_settings", { currency: activeCurrency, period: activePeriod });
      })
    );
    $("toggle-harnesses").addEventListener("click", () => {
      includeExternal = !includeExternal;
      $("sync-meta").textContent = "Loading…";
      callServer("app_save_settings", { include_external_harnesses: includeExternal, period: activePeriod });
    });
    $("toggle-exact").addEventListener("click", () => {
      exactOnly = !exactOnly;
      $("sync-meta").textContent = "Loading…";
      callServer("app_save_settings", { exact_only: exactOnly, period: activePeriod });
    });
    $("btn-refresh").addEventListener("click", () => {
      showBanner("", "");
      $("sync-meta").textContent = "Loading…";
      callServer("app_refresh_dashboard", { period: activePeriod, include_external_harnesses: includeExternal, exact_only: exactOnly });
    });
    $("calibrate-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const val = parseFloat($("calibrate-pct").value);
      if (!val || val <= 0 || val > 100) return showBanner("Enter a percentage between 0.1 and 100.", "error");
      showBanner("Calibrating weekly cap…", "");
      if (await callServer("app_calibrate_quota", { current_quota_pct: val, period: activePeriod, include_external_harnesses: includeExternal })) {
        showBanner(`Weekly cap calibrated from ${val}% Antigravity usage.`, "ok");
      }
    });
    $("tab-projects").addEventListener("click", () => {
      $("tab-projects").classList.add("active"); $("tab-models").classList.remove("active");
      $("panel-projects").classList.remove("hidden"); $("panel-models").classList.add("hidden");
    });
    $("tab-models").addEventListener("click", () => {
      $("tab-models").classList.add("active"); $("tab-projects").classList.remove("active");
      $("panel-models").classList.remove("hidden"); $("panel-projects").classList.add("hidden");
    });
    $("project-search").addEventListener("input", () => currentSnap && renderProjects(currentSnap));
    $("btn-settings").addEventListener("click", openSettingsModal);
    $("set-window-mode").addEventListener("change", syncResetVisibility);
    $("close-settings").addEventListener("click", () => $("settings-dialog").close());
    $("cancel-settings").addEventListener("click", () => $("settings-dialog").close());
    $("settings-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const rateOverrides = {};
      $("rates-editor").querySelectorAll(".rate-row[data-tier]").forEach((row) => {
        rateOverrides[row.dataset.tier] = {
          input: parseFloat(row.querySelector('[data-field="input"]').value),
          cache_read: parseFloat(row.querySelector('[data-field="cache_read"]').value),
          output: parseFloat(row.querySelector('[data-field="output"]').value),
        };
      });
      const ok = await callServer("app_save_settings", {
        weekly_cap_usd: parseFloat($("set-weekly-cap").value), sprint_5h_cap_usd: parseFloat($("set-sprint-cap").value),
        window_mode: $("set-window-mode").value, vnd_per_usd: parseInt($("set-vnd-rate").value, 10),
        reset_weekday: parseInt($("set-reset-day").value, 10), reset_hour: parseInt($("set-reset-hour").value, 10),
        rate_overrides: rateOverrides, period: activePeriod,
      });
      if (ok) { $("settings-dialog").close(); showBanner("Settings and model rates saved.", "ok"); }
    });
  }

  window.addEventListener("message", (event) => {
    if (isStandalone) return;
    const msg = event.data;
    if (!msg || msg.jsonrpc !== "2.0") return;
    if (msg.id !== undefined && !msg.method) {
      const pending = pendingRpc.get(msg.id);
      if (pending) { pendingRpc.delete(msg.id); msg.error ? pending.reject(msg.error) : pending.resolve(msg.result); }
      return;
    }
    if (msg.method === "ping" && msg.id !== undefined) return postToHost({ jsonrpc: "2.0", id: msg.id, result: {} });
    if (msg.method === "ui/notifications/host-context-changed") applyHostContext(msg.params);
    else if (msg.method === "ui/notifications/tool-result" && msg.params && msg.params.structuredContent) renderSnapshot(msg.params.structuredContent);
    else if (msg.method === "ui/notifications/tool-cancelled") showBanner("Tool execution cancelled.", "error");
  });

  async function bootstrap() {
    wireDomEvents();
    if (window.AgyPoolView) window.AgyPoolView.init({ callServer, startNewChat, showBanner });
    if (isStandalone) { await callServer("open_usage_dashboard", { period: activePeriod }); return; }
    try {
      const initRes = await sendRequest("ui/initialize", { protocolVersion: PROTOCOL_VERSION, appInfo: { name: "Usage & Quota", version: "1.0.0" }, appCapabilities: {} });
      if (initRes) { hostCapabilities = initRes.hostCapabilities || {}; applyHostContext(initRes.hostContext); }
      sendNotification("ui/notifications/initialized", {});
      if (typeof ResizeObserver !== "undefined") {
        new ResizeObserver(() => {
          if (displayMode === "inline") sendNotification("ui/notifications/size-changed", { height: Math.min(800, Math.ceil(document.documentElement.scrollHeight)) });
        }).observe(document.body);
      }
      setTimeout(() => !currentSnap && callServer("app_refresh_dashboard", { period: activePeriod }), 450);
    } catch (err) {
      showBanner("Host handshake failed: " + String(err), "error");
    }
  }

  bootstrap();
})();
