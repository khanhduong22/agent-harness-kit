(function () {
  "use strict";

  let bridge = null;
  let currentSnap = null;
  let localLang = "vi";
  let confirmDeleteId = "";
  let confirmTimer = null;
  let activeLaunchAcct = null;

  const $ = (id) => document.getElementById(id);
  const escapeHtml = (s) =>
    String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  const TXT = {
    title: ["Bảng Điều Khiển Quota & Mô Hình AI", "AI Quota & Model Control Plane"],
    refresh: ["Làm Mới", "Refresh"], addAcct: ["+ Thêm Tài Khoản", "+ Add Account"],
    kRouting: ["Chính Sách Điều Phối", "Routing Policy"], kTokens: ["Tokens Xử Lý", "Tokens Processed"],
    kCatalog: ["Model Catalog", "Model Catalog"], kPool: ["Trạng Thái Pool", "Pool Status"],
    stickyDesc: ["Định tuyến cố định theo tài khoản đã ghim", "Sticky routing locked to pinned accounts"],
    failDesc: ["Tự động chuyển ưu tiên kế tiếp khi 429", "Auto-failover to lowest priority on 429"],
    pinned: ["đã ghim", "pinned"], ready: ["SẴN SÀNG", "READY"], coolSub: ["tài khoản cooldown", "accounts on cooldown"],
    inUse: ["ĐANG DÙNG", "IN USE"], week: ["Tuần", "Week"], day: ["Ngày", "Day"], left: ["Còn", "Left"],
    prio: ["Ưu tiên", "Priority"], pin: ["Ghim", "Pin"], pinnedBtn: ["Đã ghim", "Pinned"],
    probe: ["Tải lại", "Probe"], newChat: ["Chat mới", "New Chat"], edit: ["Sửa", "Edit"],
    del: ["Xóa", "Del"], confirmDel: ["Xác nhận?", "Confirm?"],
    emptyLane: ["Chưa có tài khoản cho nhà cung cấp này.", "No accounts configured for this provider yet."],
    addHere: ["+ Thêm nhanh", "+ Quick Add"], noQuota: ["Chưa đồng bộ quota — nhấn ↻ Tải lại", "Not probed yet — click ↻ Probe"],
    keepKey: ["để trống để giữ key cũ", "leave blank to keep existing"], enterKey: ["Nhập API key / token...", "Enter API key / token..."],
    viewQuotas: ["Xem Live Quotas →", "Inspect Live Quotas →"], modelsLive: ["models live", "live models"],
    modeLbl: ["Chế độ", "Mode"], pinnedLbl: ["Đang ghim", "Pinned"],
    addTitle: ["Thêm Tài Khoản AI", "Add AI Account"], editTitle: ["Chỉnh Sửa Tài Khoản", "Edit AI Account"],
    saveBtn: ["Lưu Tài Khoản", "Save Account"], cancelBtn: ["Hủy", "Cancel"],
    quotasTitle: ["Live Model Quotas", "Live Model Quotas"], searchModel: ["Tìm model (gemini, claude, gpt)...", "Filter models (gemini, claude, gpt)..."],
    noQuotas: ["Chưa có dữ liệu live_quotas. Hãy đồng bộ qua /agy-usage.", "No live_quotas available yet. Sync via /agy-usage."],
    launchTitle: ["Khởi Chạy & Đăng Nhập CLI", "Launch & CLI Login"], startChat: ["Start Antigravity Chat", "Start Antigravity Chat"],
    copy: ["Copy", "Copy"], copied: ["Đã copy", "Copied"], soon: ["Sắp reset", "Reset soon"],
    savedOk: ["Đã lưu cấu hình tài khoản.", "Account saved."], pinnedOk: ["Đã ghim tài khoản hoạt động.", "Active account pinned."], deletedOk: ["Đã xóa tài khoản.", "Account deleted."],
  };

  const LANES = [
    { id: "gemini", badge: "GEMINI", cls: "sky", title: "Google Gemini Cloud" },
    { id: "claude", badge: "CLAUDE", cls: "warn", title: "Anthropic Claude Suite" },
    { id: "openai", badge: "OPENAI", cls: "ok", title: "OpenAI Chat GPT Suite" },
  ];
  const KIND_SURFACE = { antigravity_live: "IDE", cli_profile: "CLI", newapi_proxy: "Proxy", openrouter: "API", direct_api: "API" };

  const t = (k) => (TXT[k] ? TXT[k][localLang === "en" ? 1 : 0] : k);
  const optHtml = (arr) => arr.map((v) => `<option value="${escapeHtml(v)}">${escapeHtml(v)}</option>`).join("");
  const banner = (msg, kind) => bridge && typeof bridge.showBanner === "function" && bridge.showBanner(msg, kind);
  const callRpc = async (name, args) => (bridge && typeof bridge.callServer === "function" ? await bridge.callServer(name, args || {}) : false);

  function fmtTokens(n) {
    const num = Number(n || 0);
    if (num >= 1e9) return (num / 1e9).toFixed(2) + "B";
    if (num >= 1e6) return (num / 1e6).toFixed(2) + "M";
    return num >= 1e3 ? (num / 1e3).toFixed(1) + "K" : String(Math.round(num));
  }

  function parsePct(v) {
    if (v === null || v === undefined || v === "") return null;
    const n = typeof v === "number" ? v : parseFloat(String(v).replace("%", "").trim());
    return Number.isFinite(n) ? Math.max(0, Math.min(100, n)) : null;
  }

  function pctTone(pct) {
    if (pct === null || Number.isNaN(pct)) return "mut";
    return pct >= 50 ? "ok" : pct >= 20 ? "warn" : "danger";
  }

  function formatReset(iso) {
    if (!iso) return "—";
    const ts = Date.parse(String(iso));
    if (!Number.isFinite(ts)) return String(iso);
    const diff = Math.floor((ts - Date.now()) / 1000);
    if (diff <= 0) return t("soon");
    const d = Math.floor(diff / 86400), h = Math.floor((diff % 86400) / 3600), m = Math.floor((diff % 3600) / 60);
    return d > 0 ? `${d}d ${h}h` : h > 0 ? `${h}h ${m}m` : `${m}m`;
  }

  function renderRing(pct, label) {
    const r = 17, c = 2 * Math.PI * r, val = pct === null ? 0 : Math.max(0, Math.min(100, pct));
    const dash = ((val / 100) * c).toFixed(1), txt = pct === null ? "—" : `${Math.round(val)}%`;
    return (
      `<div class="pool-ring-item"><svg viewBox="0 0 44 44" aria-label="${escapeHtml(label)} ${txt}">` +
      `<circle class="pool-ring-bg" cx="22" cy="22" r="${r}"/>` +
      `<circle class="pool-ring-fg ${pctTone(pct)}" cx="22" cy="22" r="${r}" stroke-dasharray="${dash} ${c.toFixed(1)}" transform="rotate(-90 22 22)"/>` +
      `<text class="pool-ring-txt pool-tab" x="22" y="22" text-anchor="middle" dominant-baseline="central">${txt}</text></svg>` +
      `<span>${escapeHtml(label)}</span></div>`
    );
  }

  function renderSpendRow(label, used, cap) {
    const u = Number(used || 0), c = Number(cap || 0);
    const usedPct = c > 0 ? Math.min(100, (u / c) * 100) : 0;
    const tone = c > 0 ? pctTone(100 - usedPct) : "mut";
    return (
      `<div class="pool-bar-head"><span>${escapeHtml(label)}</span><span class="pool-tab tone-${tone}">${c > 0 ? `$${u.toFixed(2)} / $${c.toFixed(2)}` : `$${u.toFixed(2)}`}</span></div>` +
      `<div class="pool-track"><div class="pool-fill ${tone}" style="width:${usedPct.toFixed(1)}%"></div></div>`
    );
  }

  function renderQuotaBody(acct) {
    const lq = acct.last_quota;
    if (!lq) return `<div class="pool-qbox"><span class="muted-xs">${t("noQuota")}</span></div>`;
    if (lq.mode === "window_rings") {
      const p5 = parsePct(lq.pct_5h_remaining), pw = parsePct(lq.pct_week_remaining);
      const msg = p5 === null && pw === null && lq.message ? `<div class="muted-xs">${escapeHtml(lq.message)}</div>` : "";
      return (
        `<div class="pool-qbox"><div class="pool-rings-wrap"><div class="pool-ring-meta">` +
        `<div class="pool-ring-row">⏱ <span>${escapeHtml(lq.reset_5h_label || "5h")}</span> <b class="pool-tab">${p5 === null ? "—" : Math.round(p5) + "%"}</b></div>` +
        `<div class="pool-ring-row">📅 <span>${escapeHtml(lq.reset_week_label || t("week"))}</span> <b class="pool-tab">${pw === null ? "—" : Math.round(pw) + "%"}</b></div>` +
        `${msg}</div><div class="pool-rings">${renderRing(p5, "5h")}${renderRing(pw, t("week"))}</div></div></div>`
      );
    }
    if (lq.mode === "balance_bar") {
      const bp = parsePct(lq.balance_pct_remaining), tone = pctTone(bp);
      const bal = lq.balance_text ? ` (${escapeHtml(lq.balance_text)})` : "";
      const txt = bp === null ? escapeHtml(lq.balance_text || lq.message || "—") : `${t("left")} ${Math.round(bp)}%${bal}`;
      const w = bp === null ? (lq.status === "active" ? 100 : 0) : bp;
      return `<div class="pool-qbox"><div class="pool-bar-head"><span>Quota</span><span class="pool-tab tone-${tone}">${txt}</span></div><div class="pool-track"><div class="pool-fill ${tone}" style="width:${w.toFixed(1)}%"></div></div></div>`;
    }
    if (lq.mode === "spend_caps") {
      const lim = acct.limits || {}, cnt = Number(lq.models_count || 0);
      const info = cnt > 0 || lq.message ? `<div class="muted-xs">${cnt > 0 ? cnt + " models" : ""}${cnt > 0 && lq.message ? " · " : ""}${escapeHtml(lq.message || "")}</div>` : "";
      return `<div class="pool-qbox">${renderSpendRow("5h", lq.used_5h_usd, lim.cap_5h_usd)}${renderSpendRow(t("day"), lq.used_daily_usd, lim.cap_daily_usd)}${info}</div>`;
    }
    return `<div class="pool-qbox"><span class="muted-xs">${escapeHtml(lq.message || t("noQuota"))}</span></div>`;
  }

  function renderAccountCard(acct, pool) {
    const byProv = pool.pinned_by_provider || {};
    const isPinned = acct.id === pool.pinned_account_id || byProv[acct.provider] === acct.id;
    const lq = acct.last_quota || null;
    const isCooldown = Number(acct.cooldown_until || 0) > Date.now() / 1000 || (lq && lq.status === "cooldown");
    const badge = isPinned ? `<span class="pool-pill teal">${t("inUse")}</span>` : isCooldown ? `<span class="pool-pill danger">COOLDOWN</span>` : `<span class="pool-pill ok">ACTIVE</span>`;
    const meta = acct.masked_key || acct.profile_dir || acct.base_url || "";
    const idEsc = escapeHtml(acct.id), isConf = confirmDeleteId === acct.id;
    return (
      `<article class="pool-acct${isPinned ? " is-pinned" : ""}${isCooldown ? " is-cooldown" : ""}">` +
      `<div class="pool-acct-head"><div class="pool-acct-title"><span class="pool-acct-name" title="${escapeHtml(acct.name)}">${escapeHtml(acct.name)}</span>` +
      `<span class="pool-pill sky">${escapeHtml(acct.tier || "PRO")}</span><span class="pool-pill mut">${escapeHtml(acct.surface || "IDE")}</span></div>${badge}</div>` +
      `<div class="pool-acct-sub">ID: ${idEsc}${meta ? " · " + escapeHtml(meta) : ""}</div>${renderQuotaBody(acct)}` +
      `<div class="pool-acct-foot"><span class="pool-prio pool-tab">${t("prio")}: ${Number(acct.priority || 1)}</span><div class="pool-foot-btns">` +
      `<button type="button" class="pool-btn sm${isPinned ? " pin-active" : ""}" data-action="pin" data-id="${idEsc}">📌 ${isPinned ? t("pinnedBtn") : t("pin")}</button>` +
      `<button type="button" class="pool-btn sm" data-action="probe" data-id="${idEsc}">↻ ${t("probe")}</button>` +
      `<button type="button" class="pool-btn sm" data-action="chat" data-id="${idEsc}">💬 ${t("newChat")}</button>` +
      `<button type="button" class="pool-btn sm" data-action="edit" data-id="${idEsc}">✎ ${t("edit")}</button>` +
      `<button type="button" class="pool-btn sm${isConf ? " danger-confirm" : ""}" data-action="delete" data-id="${idEsc}">🗑 ${isConf ? t("confirmDel") : t("del")}</button>` +
      `</div></div></article>`
    );
  }

  function render(snap) {
    ensureShell();
    if (!snap) return;
    currentSnap = snap;
    const pool = snap.pool || {}, accounts = Array.isArray(pool.accounts) ? pool.accounts : [], summary = pool.pool_summary || {}, totals = snap.totals || {}, lqData = pool.live_quotas || {};
    if (pool.ui_lang === "vi" || pool.ui_lang === "en") localLang = pool.ui_lang;
    const quotaKeys = new Set([...(lqData.models || []), ...Object.keys(lqData.quotas || {})]);
    const mode = pool.routing_mode === "priority_failover" ? "priority_failover" : "global_sticky";
    const pinnedAcct = accounts.find((a) => a.id === pool.pinned_account_id);
    const pinnedCount = summary.pinned_count ?? new Set([pool.pinned_account_id, ...Object.values(pool.pinned_by_provider || {})].filter(Boolean)).size;
    const readyCount = summary.ready_count ?? accounts.filter((a) => Number(a.cooldown_until || 0) <= Date.now() / 1000).length;
    const totalCount = summary.total_accounts ?? accounts.length;
    const coolCount = summary.cooldown_count ?? Math.max(0, totalCount - readyCount);
    const inTok = Number(totals.uncached_input || 0) + Number(totals.cache_read || 0);
    const modeLabel = mode === "priority_failover" ? "PRIORITY FAILOVER" : "GLOBAL STICKY";
    const kpiCard = (lbl, pill, val, sub, valCls = "", tag = "article", attr = "") =>
      `<${tag} class="pool-kpi${tag === "button" ? " clickable" : ""}" ${attr}><div class="pool-kpi-top"><span class="pool-kpi-lbl">${lbl}</span>${pill}</div>` +
      `<div class="pool-kpi-val pool-tab ${valCls}">${val}</div><div class="pool-kpi-sub pool-tab">${sub}</div></${tag}>`;

    $("pool-view").innerHTML =
      `<section class="pool-head"><div><h2 class="pool-title">${t("title")}</h2>` +
      `<div class="pool-sub">${t("modeLbl")}: <b>${modeLabel}</b> · ${t("pinnedLbl")}: <b>${escapeHtml((pinnedAcct && pinnedAcct.name) || pool.pinned_account_id || "—")}</b></div></div>` +
      `<div class="pool-actions"><button type="button" class="pool-lang-pill" data-action="toggle-lang" aria-label="Language">` +
      `<span class="${localLang === "vi" ? "on" : ""}">VI</span><span class="${localLang === "en" ? "on" : ""}">EN</span></button>` +
      `<button type="button" class="pool-btn" data-action="refresh-pool">↻ ${t("refresh")}</button>` +
      `<button type="button" class="pool-btn primary" data-action="add-account">${t("addAcct")}</button></div></section><section class="pool-kpis">` +
      kpiCard(t("kRouting"), `<button type="button" class="pool-pill btn sky" data-action="toggle-mode">${modeLabel}</button>`, `${pinnedCount} ${t("pinned")}`, mode === "global_sticky" ? t("stickyDesc") : t("failDesc")) +
      kpiCard(t("kTokens"), `<span class="pool-pill mut pool-tab">${Number(totals.steps || totals.conversations || 0)} REQS</span>`, fmtTokens(totals.total_tokens || 0), `${fmtTokens(inTok)} in / ${fmtTokens(totals.output || 0)} out`) +
      kpiCard(t("kCatalog"), `<span class="pool-pill violet">BLEEDING EDGE</span>`, "Gemini • Claude • GPT", `${quotaKeys.size} ${t("modelsLive")} · ${t("viewQuotas")}`, "sm", "button", `type="button" data-action="open-quotas"`) +
      kpiCard(t("kPool"), `<span class="pool-pill ${coolCount > 0 || readyCount === 0 ? "warn" : "ok"} pool-tab">${readyCount} ${t("ready")}</span>`, String(totalCount), `${coolCount} ${t("coolSub")}`) +
      `</section>` +
      LANES.map((lane) => {
        const list = accounts.filter((a) => a.provider === lane.id);
        const body = list.length
          ? `<div class="pool-cards">${list.map((a) => renderAccountCard(a, pool)).join("")}</div>`
          : `<div class="pool-empty"><span>${t("emptyLane")}</span><button type="button" class="pool-btn sm" data-action="add-account" data-provider="${lane.id}">${t("addHere")}</button></div>`;
        return (
          `<section class="pool-lane"><div class="pool-lane-head"><div class="pool-lane-title">` +
          `<span class="pool-pill ${lane.cls}">${lane.badge}</span><span>${lane.title}</span><span class="pool-pill mut pool-tab">${list.length}</span></div>` +
          `<button type="button" class="pool-btn sm" data-action="add-account" data-provider="${lane.id}" title="${t("addAcct")}">+</button></div>${body}</section>`
        );
      }).join("");
    if ($("pool-quotas-dlg") && $("pool-quotas-dlg").open) renderQuotasList();
  }

  function syncFormKind(fromKindChange) {
    const kind = $("pf-kind").value;
    if (fromKindChange && KIND_SURFACE[kind]) $("pf-surface").value = KIND_SURFACE[kind];
    const surf = $("pf-surface").value;
    $("pf-wrap-base").classList.toggle("hidden", !(kind === "newapi_proxy" || kind === "direct_api" || kind === "openrouter" || surf === "Proxy" || surf === "API"));
    $("pf-wrap-prof").classList.toggle("hidden", !(kind === "cli_profile" || surf === "CLI"));
  }

  function openAccountModal(acct, defaultProvider) {
    const lim = (acct && acct.limits) || {};
    const mq = (acct && acct.manual_quota) || {};
    $("pool-acct-title").textContent = acct ? t("editTitle") : t("addTitle");
    $("pf-save").textContent = t("saveBtn");
    $("pf-cancel").textContent = t("cancelBtn");
    const vals = {
      id: acct ? acct.id : "", name: acct ? acct.name : "", provider: (acct && acct.provider) || defaultProvider || "gemini",
      kind: (acct && acct.kind) || "newapi_proxy", tier: (acct && acct.tier) || "PRO", surface: (acct && acct.surface) || "Proxy",
      priority: String((acct && acct.priority) || 1), "base-url": (acct && acct.base_url) || "",
      "profile-dir": (acct && acct.profile_dir) || "", "api-key": "",
      "cap-5h": String(lim.cap_5h_usd ?? 12), "cap-day": String(lim.cap_daily_usd ?? 25), "cap-week": String(lim.cap_weekly_usd ?? 50),
      "mq-5h": mq.pct_5h_remaining != null ? String(mq.pct_5h_remaining) : "",
      "mq-week": mq.pct_week_remaining != null ? String(mq.pct_week_remaining) : "",
      "mq-reset": mq.reset_week_label || "",
    };
    for (const [k, v] of Object.entries(vals)) $("pf-" + k).value = v;
    $("pf-api-key").placeholder = acct && acct.has_secret ? `${acct.masked_key || "••••"} — ${t("keepKey")}` : t("enterKey");
    syncFormKind(false);
    $("pool-acct-dlg").showModal();
  }

  function renderQuotasList() {
    const lqData = (currentSnap && currentSnap.pool && currentSnap.pool.live_quotas) || {}, quotas = lqData.quotas || {}, names = lqData.display_names || {};
    const q = ($("pool-mq-search").value || "").trim().toLowerCase();
    const ids = Array.from(new Set([...(lqData.models || []), ...Object.keys(quotas)])).filter((id) => !q || id.toLowerCase().includes(q) || String(names[id] || "").toLowerCase().includes(q));
    const gem = ids.filter((id) => /gemini/i.test(id) && !/claude|gpt/i.test(id)), cg = ids.filter((id) => !gem.includes(id));
    const rowHtml = (id) => {
      const info = quotas[id] || {}, pct = parsePct(info.quota_remaining), tone = pctTone(pct);
      const pctTxt = pct === null ? escapeHtml(info.quota_remaining || "—") : `${Math.round(pct)}%`;
      return (
        `<div class="pool-mq-row"><div class="pool-mq-top"><div><b>${escapeHtml(names[id] || id)}</b> <span class="pool-mq-id">${escapeHtml(id)}</span></div>` +
        `<span class="pool-tab tone-${tone}" title="${escapeHtml(info.quota_resets || "")}">${pctTxt} · ⏱ ${escapeHtml(formatReset(info.quota_resets))}</span></div>` +
        `<div class="pool-track"><div class="pool-fill ${tone}" style="width:${pct === null ? 0 : pct}%"></div></div></div>`
      );
    };
    const parts = [];
    if (gem.length) parts.push(`<div class="pool-mq-group">Gemini Models (${gem.length})</div>` + gem.map(rowHtml).join(""));
    if (cg.length) parts.push(`<div class="pool-mq-group">Claude &amp; GPT Models (${cg.length})</div>` + cg.map(rowHtml).join(""));
    $("pool-mq-list").innerHTML = parts.join("") || `<div class="muted-xs">${t("noQuotas")}</div>`;
  }

  function openLaunchModal(acct) {
    activeLaunchAcct = acct;
    const cmd = acct.commands || {};
    const rows = [["Active Env", cmd.env_source_cmd || "source ~/.agent-accounts/active.env"], ["CLI Login", cmd.login_cmd || ""], ["Launch CLI", cmd.launch_cmd || ""]].filter((r) => r[1]);
    $("pool-launch-title").textContent = `${t("launchTitle")} — ${acct.name}`;
    $("pool-start-chat").textContent = `💬 ${t("startChat")}`;
    $("pool-launch-cmds").innerHTML = rows.map(([lbl, val]) =>
      `<div class="pool-field full"><span>${escapeHtml(lbl)}</span><div class="pool-cmd-box"><code class="pool-cmd-code">${escapeHtml(val)}</code>` +
      `<button type="button" class="pool-btn sm" data-action="copy-cmd" data-cmd="${escapeHtml(val)}">${t("copy")}</button></div></div>`
    ).join("");
    $("pool-chat-prompt").value = `Start session using ${acct.name} (${acct.provider}/${acct.surface})`;
    $("pool-launch-dlg").showModal();
  }

  async function copyText(btn, text) {
    try {
      if (navigator.clipboard?.writeText) await navigator.clipboard.writeText(text);
      else {
        const ta = Object.assign(document.createElement("textarea"), { value: text });
        document.body.appendChild(ta); ta.select(); document.execCommand("copy"); ta.remove();
      }
      btn.textContent = t("copied");
      setTimeout(() => { btn.textContent = t("copy"); }, 1400);
    } catch (_) { banner("Copy failed", "error"); }
  }

  async function handleAction(btn) {
    const act = btn.dataset.action, id = btn.dataset.id || "";
    const acct = ((currentSnap?.pool?.accounts) || []).find((a) => a.id === id) || null;
    const map = {
      "toggle-lang": async () => { localLang = localLang === "vi" ? "en" : "vi"; if (currentSnap?.pool) currentSnap.pool.ui_lang = localLang; render(currentSnap); await callRpc("app_set_pool_prefs", { ui_lang: localLang }); },
      "toggle-mode": async () => callRpc("app_set_pool_prefs", { routing_mode: currentSnap?.pool?.routing_mode === "priority_failover" ? "global_sticky" : "priority_failover" }),
      "refresh-pool": async () => { btn.disabled = true; await callRpc("app_refresh_pool", {}); btn.disabled = false; },
      "probe": async () => { btn.disabled = true; await callRpc("app_refresh_pool", { account_id: id }); btn.disabled = false; },
      "pin": async () => { if (await callRpc("app_pin_account", { account_id: id })) banner(t("pinnedOk"), "ok"); },
      "add-account": () => openAccountModal(null, btn.dataset.provider || "gemini"),
      "edit": () => acct && openAccountModal(acct),
      "chat": () => acct && openLaunchModal(acct),
      "open-quotas": () => { $("pool-quotas-title").textContent = t("quotasTitle"); $("pool-mq-search").placeholder = t("searchModel"); $("pool-mq-search").value = ""; renderQuotasList(); $("pool-quotas-dlg").showModal(); },
      "copy-cmd": () => copyText(btn, btn.dataset.cmd || ""),
      "close-dlg": () => btn.closest("dialog")?.close(),
      "delete": async () => {
        if (confirmDeleteId !== id) {
          confirmDeleteId = id; clearTimeout(confirmTimer);
          confirmTimer = setTimeout(() => { confirmDeleteId = ""; if (currentSnap) render(currentSnap); }, 4000);
          return render(currentSnap);
        }
        confirmDeleteId = ""; clearTimeout(confirmTimer);
        if (await callRpc("app_delete_account", { account_id: id })) banner(t("deletedOk"), "ok");
      },
    };
    if (map[act]) await map[act]();
  }

  function ensureShell() {
    const root = $("pool-root");
    if (!root || $("pool-view")) return;
    const fld = (w, l, c, cls = "") => `<label class="pool-field ${cls}"${w ? ` id="${w}"` : ""}>${l}${c}</label>`;
    const head = (tid, txt) => `<div class="pool-modal-head"><h3 id="${tid}">${txt}</h3><button type="button" class="pool-btn sm" data-action="close-dlg">✕</button></div>`;
    root.innerHTML =
      `<div id="pool-view"></div><div id="pool-dialogs">` +
      `<dialog id="pool-acct-dlg" class="pool-modal"><form id="pool-acct-form" class="pool-modal-box">${head("pool-acct-title", "Account")}` +
      `<div class="pool-modal-body"><input type="hidden" id="pf-id"><div class="pool-form-grid">` +
      fld("", "Name", `<input id="pf-name" type="text" required placeholder="e.g. Claude Proxy Main">`, "full") +
      fld("", "Provider", `<select id="pf-provider"><option value="gemini">Gemini</option><option value="claude">Claude</option><option value="openai">OpenAI</option></select>`) +
      fld("", "Kind", `<select id="pf-kind">${optHtml(["antigravity_live", "cli_profile", "newapi_proxy", "openrouter", "direct_api"])}</select>`) +
      fld("", "Tier", `<select id="pf-tier">${optHtml(["PRO", "ULTRA", "PAYG", "PLUS", "FREE", "K12"])}</select>`) +
      fld("", "Surface", `<select id="pf-surface">${optHtml(["IDE", "Proxy", "CLI", "API", "WEB", "ADC"])}</select>`) +
      fld("", "Priority (1-99)", `<input id="pf-priority" type="number" min="1" max="99" value="1">`) +
      fld("pf-wrap-base", "Base URL", `<input id="pf-base-url" type="url" placeholder="https://proxy.example.com">`) +
      fld("pf-wrap-prof", "Profile Dir", `<input id="pf-profile-dir" type="text" placeholder="~/.claude">`) +
      fld("", "API Key / Secret", `<input id="pf-api-key" type="password" autocomplete="off">`, "full") +
      fld("", "5h Cap (USD)", `<input id="pf-cap-5h" type="number" min="0" step="0.5" value="12">`) +
      fld("", "Daily Cap (USD)", `<input id="pf-cap-day" type="number" min="0" step="0.5" value="25">`) +
      fld("", "Weekly Cap (USD)", `<input id="pf-cap-week" type="number" min="0" step="1" value="50">`) +
      fld("", "5h % Left (optional)", `<input id="pf-mq-5h" type="number" min="0" max="100" step="0.1" placeholder="e.g. 100">`) +
      fld("", "Weekly % Left (optional)", `<input id="pf-mq-week" type="number" min="0" max="100" step="0.1" placeholder="e.g. 94">`) +
      fld("", "Reset Note (optional)", `<input id="pf-mq-reset" type="text" placeholder="e.g. Fri 17:00">`) +
      `</div></div><div class="pool-modal-foot"><button type="button" id="pf-cancel" class="pool-btn" data-action="close-dlg">Cancel</button>` +
      `<button type="submit" id="pf-save" class="pool-btn primary">Save</button></div></form></dialog>` +
      `<dialog id="pool-quotas-dlg" class="pool-modal"><div class="pool-modal-box">${head("pool-quotas-title", "Live Model Quotas")}` +
      `<div class="pool-modal-body"><input id="pool-mq-search" class="pool-search" type="search"><div id="pool-mq-list"></div></div></div></dialog>` +
      `<dialog id="pool-launch-dlg" class="pool-modal"><div class="pool-modal-box">${head("pool-launch-title", "Launch &amp; CLI Login")}` +
      `<div class="pool-modal-body"><div id="pool-launch-cmds" class="pool-form-grid"></div>${fld("", "Prompt", `<input id="pool-chat-prompt" type="text">`, "full")}</div>` +
      `<div class="pool-modal-foot"><button type="button" class="pool-btn" data-action="close-dlg">Close</button>` +
      `<button type="button" id="pool-start-chat" class="pool-btn primary"></button></div></div></dialog></div>`;

    root.addEventListener("click", (e) => {
      if (e.target.tagName === "DIALOG") return e.target.close();
      const btn = e.target.closest("[data-action]");
      if (btn) handleAction(btn);
    });
    $("pf-kind").addEventListener("change", () => syncFormKind(true));
    $("pf-surface").addEventListener("change", () => syncFormKind(false));
    $("pool-mq-search").addEventListener("input", renderQuotasList);
    $("pool-start-chat").addEventListener("click", () => {
      if (bridge?.startNewChat) bridge.startNewChat($("pool-chat-prompt").value.trim() || (activeLaunchAcct ? `Use ${activeLaunchAcct.name}` : ""));
      $("pool-launch-dlg").close();
    });
    $("pool-acct-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const saveBtn = $("pf-save");
      saveBtn.disabled = true;
      const payload = {
        name: $("pf-name").value.trim(), provider: $("pf-provider").value, kind: $("pf-kind").value,
        tier: $("pf-tier").value, surface: $("pf-surface").value, priority: parseInt($("pf-priority").value, 10) || 1,
        base_url: $("pf-base-url").value.trim(), profile_dir: $("pf-profile-dir").value.trim(),
        limits: { cap_5h_usd: parseFloat($("pf-cap-5h").value) || 0, cap_daily_usd: parseFloat($("pf-cap-day").value) || 0, cap_weekly_usd: parseFloat($("pf-cap-week").value) || 0 },
      };
      if ($("pf-id").value.trim()) payload.id = $("pf-id").value.trim();
      if ($("pf-api-key").value.trim()) payload.api_key = $("pf-api-key").value.trim();
      const mq = {};
      if ($("pf-mq-5h").value !== "") mq.pct_5h_remaining = parseFloat($("pf-mq-5h").value);
      if ($("pf-mq-week").value !== "") mq.pct_week_remaining = parseFloat($("pf-mq-week").value);
      if ($("pf-mq-reset").value.trim()) mq.reset_week_label = $("pf-mq-reset").value.trim();
      payload.manual_quota = Object.keys(mq).length ? mq : null;
      const ok = await callRpc("app_upsert_account", payload);
      saveBtn.disabled = false;
      if (ok) { $("pool-acct-dlg").close(); banner(t("savedOk"), "ok"); }
    });
  }

  window.AgyPoolView = { init(b) { bridge = b || null; ensureShell(); }, render };
})();
