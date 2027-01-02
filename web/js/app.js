/**
 * 分时通知系统前端主逻辑（原生 ES6，零构建，极低内存与请求数）
 */
import { renderMinuteChart, renderPulseChart } from "./charts.js?v=1.0.4";

const state = {
    activeView: "live",
    selectedPulseSym: "sh000001",
    selectedStockCode: null,
    pulseData: null,
    breadthData: null,
    globalData: null,
    watchlist: [],
    radar: { items: [], hit_count: 0 },
    events: [],
    rules: {},
    rulesDirty: false,
    rulesInitialized: false,
    channels: [],
    minutePayload: null,
    soundEnabled: true,
    sse: null,
    audioCtx: null,
    minuteReqSeq: 0,
    seenAlertIds: new Set(),
};

function esc(str) {
    return String(str ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
}

function fmtNum(val, digits = 2, fallback = "—") {
    if (val === null || val === undefined || Number.isNaN(Number(val))) return fallback;
    return Number(val).toFixed(digits);
}

function fmtPct(val, fallback = "—") {
    if (val === null || val === undefined || Number.isNaN(Number(val))) return fallback;
    const n = Number(val);
    return `${n >= 0 ? "+" : ""}${n.toFixed(2)}%`;
}

function fmtRatio(val, fallback = "—") {
    if (val === null || val === undefined || Number.isNaN(Number(val))) return fallback;
    return `${Number(val).toFixed(2)}x`;
}

function showAuthModal(errMsg = "") {
    const modal = document.getElementById("authModal");
    if (!modal) return;
    modal.hidden = false;
    const errEl = document.getElementById("authError");
    if (errEl) {
        errEl.textContent = errMsg;
        errEl.hidden = !errMsg;
    }
    document.getElementById("authTokenInput")?.focus();
}

function hideAuthModal() {
    const modal = document.getElementById("authModal");
    if (modal) modal.hidden = true;
    const errEl = document.getElementById("authError");
    if (errEl) {
        errEl.textContent = "";
        errEl.hidden = true;
    }
}

async function apiJson(url, options = {}) {
    const res = await fetch(url, {
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", ...(options.headers || {}) },
        ...options,
    });
    const text = await res.text();
    let data = {};
    try {
        data = text ? JSON.parse(text) : {};
    } catch (_) {
        data = { message: text };
    }
    if (res.status === 401) {
        showAuthModal(data.detail || data.message || "访问口令无效或已过期，请重新解锁");
        throw new Error(data.detail || data.message || "Unauthorized");
    }
    if (!res.ok) {
        throw new Error(data.detail || data.message || `HTTP ${res.status}`);
    }
    return data;
}

// ---------------------------------------------------------------------------
// 声音合成与桌面通知（零音频文件，Web Audio API）
// ---------------------------------------------------------------------------
function playAlertTone(direction = "up") {
    if (!state.soundEnabled) return;
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return;
    try {
        if (!state.audioCtx) state.audioCtx = new AudioCtx();
        const ctx = state.audioCtx;
        if (ctx.state === "suspended") ctx.resume();
        const now = ctx.currentTime;
        const freqs = direction === "down" ? [440, 330] : direction === "up" ? [587, 880] : [523, 659];
        freqs.forEach((f, idx) => {
            const osc = ctx.createOscillator();
            const gain = ctx.createGain();
            osc.type = "sine";
            osc.frequency.setValueAtTime(f, now + idx * 0.11);
            gain.gain.setValueAtTime(0.001, now + idx * 0.11);
            gain.gain.exponentialRampToValueAtTime(0.08, now + idx * 0.11 + 0.02);
            gain.gain.exponentialRampToValueAtTime(0.001, now + idx * 0.11 + 0.12);
            osc.connect(gain);
            gain.connect(ctx.destination);
            osc.start(now + idx * 0.11);
            osc.stop(now + idx * 0.11 + 0.13);
        });
    } catch (_) {}
}

function sendBrowserNotification(ev) {
    if (typeof Notification === "undefined" || Notification.permission !== "granted") return;
    try {
        new Notification(ev.title || "分时量能异动", {
            body: ev.summary || "",
            tag: ev.event_key || String(ev.id || Date.now()),
        });
    } catch (_) {}
}

function showToast(title, body, direction = "neutral") {
    const stack = document.getElementById("toastStack");
    if (!stack) return;
    const el = document.createElement("div");
    el.className = `toast dir-${direction}`;
    el.innerHTML = `<div class="toast-title">${esc(title)}</div><div class="toast-body">${esc(body)}</div>`;
    stack.prepend(el);
    while (stack.children.length > 4) {
        stack.lastElementChild?.remove();
    }
    setTimeout(() => el.remove(), 6500);
}

// ---------------------------------------------------------------------------
// 头部状态更新
// ---------------------------------------------------------------------------
function updateSessionStatus(session, rssMb, monitor) {
    if (session) {
        const dot = document.getElementById("sessionDot");
        const lbl = document.getElementById("sessionLabel");
        if (lbl) lbl.textContent = session.label || "休市";
        if (dot) {
            dot.className = "status-dot " + (session.is_trading ? "trading" : session.is_monitor_active ? "online" : "");
        }
    }
    if (rssMb !== undefined && rssMb !== null) {
        const chip = document.getElementById("rssChip");
        if (chip) chip.textContent = `RSS ${Number(rssMb).toFixed(1)} MiB`;
    }
    if (monitor && monitor.last_scan_at) {
        const foot = document.getElementById("footerSyncInfo");
        if (foot) {
            foot.textContent = `最近巡检：${monitor.last_scan_at}（耗时 ${monitor.last_scan_elapsed_sec ?? "--"}s · 第 ${monitor.cycle_count ?? 0} 轮）`;
        }
    }
}

// ---------------------------------------------------------------------------
// 视图 1：外围风向小卡片（白天时段：纳指期货 / VIX / 韩国KOSPI / 恒生科技）
// ---------------------------------------------------------------------------
function buildSparklineSvg(values, colorHex) {
    const nums = (values || []).map(Number).filter((n) => Number.isFinite(n));
    if (nums.length < 2) {
        return `<svg class="global-spark" viewBox="0 0 68 22" aria-hidden="true"><line x1="2" y1="11" x2="66" y2="11" stroke="#cbd5e1" stroke-width="1.2" stroke-dasharray="2 2"/></svg>`;
    }
    const minV = Math.min(...nums);
    const maxV = Math.max(...nums);
    const span = maxV - minV || 1;
    const pts = nums
        .map((v, i) => {
            const x = (2 + (i / (nums.length - 1)) * 64).toFixed(1);
            const y = (19 - ((v - minV) / span) * 16).toFixed(1);
            return `${x},${y}`;
        })
        .join(" ");
    return `<svg class="global-spark" viewBox="0 0 68 22" aria-hidden="true"><polyline points="${pts}" fill="none" stroke="${colorHex}" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
}

function renderGlobalSection() {
    const data = state.globalData;
    const lineEl = document.getElementById("globalSummaryLine");
    const moodEl = document.getElementById("globalMoodBadge");
    const metaEl = document.getElementById("globalMetaSubtitle");
    const grid = document.getElementById("globalOverviewGrid");
    if (!grid) return;

    if (!data || !Array.isArray(data.items) || !data.items.length) {
        if (lineEl) lineEl.textContent = "外围风向：纳指期 -- · 富时A50 -- · VIX -- · 离岸RMB -- · 韩国KOSPI -- · 恒生科技 --";
        if (moodEl) {
            moodEl.textContent = "待采集";
            moodEl.className = "pulse-verdict-tag tone-neutral";
        }
        grid.innerHTML = `<div class="empty-state" style="grid-column:1 / -1;padding:12px;">等待外围行情数据加载…</div>`;
        return;
    }

    const summ = data.summary || {};
    if (lineEl) lineEl.textContent = `外围风向：${summ.parts_text || "--"}`;
    if (moodEl) {
        moodEl.textContent = summ.mood_label || "外围中性";
        moodEl.className = `pulse-verdict-tag tone-${esc(summ.mood_tone || "neutral")}`;
    }
    if (metaEl) {
        const winTxt = data.is_daytime_window ? "白天监测中" : "盘后/非白天";
        const staleTxt = data.stale ? " · 缓存" : "";
        const timeTxt = (data.generated_at || "").slice(11, 16) || "--";
        metaEl.textContent = `${winTxt} · ${timeTxt}${staleTxt}`;
    }

    grid.innerHTML = data.items
        .map((it) => {
            const isVix = !!it.is_inverse;
            const chg = it.change_pct;
            const pctCls = chg == null ? "muted" : (isVix ? (chg <= 0 ? "down" : "up") : (chg >= 0 ? "up" : "down"));
            const strokeHex = chg == null ? "#94a3b8" : (isVix ? (chg >= 0 ? "#dc2626" : "#16a34a") : (chg >= 0 ? "#dc2626" : "#16a34a"));
            const sig = it.signal || {};
            const isAlert = ["surge_up", "surge_down", "vix_spike", "vix_cool", "fx_weaken", "fx_strengthen"].includes(sig.code);
            const alertCls = isAlert ? (sig.tone === "bull" ? "is-alert-up" : "is-alert-down") : "";
            const pxTxt = it.price != null ? fmtNum(it.price, Number(it.decimals || 2)) : "—";
            const moveTxt = it.bar_ret_pct || it.move_15m_pct
                ? `5m ${fmtPct(it.bar_ret_pct)} · 15m ${fmtPct(it.move_15m_pct)}`
                : (it.quote_time ? `${it.quote_time.slice(0, 5)} 快照` : "—");
            const volHint = it.has_volume && it.latest_vol_ratio != null ? `量${fmtRatio(it.latest_vol_ratio)}` : "";
            const sigTxt = `${sig.label || "平稳"}${volHint ? `·${volHint}` : ""}`;
            return `
                <div class="global-item ${alertCls}" title="${esc(it.name)}（${esc(it.role || "")}）· 来源: ${esc(it.quote_source || "")}">
                    <div class="global-item-top">
                        <span class="global-item-name">${esc(it.short || it.name)}</span>
                        <span class="global-item-pct mono ${pctCls}">${fmtPct(chg)}</span>
                    </div>
                    <div class="global-item-mid">
                        <span class="global-item-price mono">${pxTxt}</span>
                        ${buildSparklineSvg(it.spark, strokeHex)}
                    </div>
                    <div class="global-item-foot mono">
                        <span>${esc(moveTxt)}</span>
                        <span class="global-sig-pill tone-${esc(sig.tone || "neutral")}">${esc(sigTxt)}</span>
                    </div>
                </div>`;
        })
        .join("");
}

// ---------------------------------------------------------------------------
// 视图 1：五指数 5m 去 U 脉搏
// ---------------------------------------------------------------------------
function renderBreadthBar() {
    const el = document.getElementById("breadthBar");
    if (!el) return;
    const b = state.breadthData;
    if (!b || !b.total) {
        el.style.display = "none";
        return;
    }
    const tot = Math.max(1, Number(b.total));
    const upW = ((Number(b.up || 0) / tot) * 100).toFixed(1);
    const flatW = ((Number(b.flat || 0) / tot) * 100).toFixed(1);
    const downW = ((Number(b.down || 0) / tot) * 100).toFixed(1);
    const limTxt = (b.limit_up != null && b.limit_down != null)
        ? ` · 涨停 <b class="up">${b.limit_up}</b> / 跌停 <b class="down">${b.limit_down}</b>`
        : "";
    el.style.display = "flex";
    el.innerHTML = `
        <div class="breadth-meta mono">
            <span>全A宽度：<b class="up">涨 ${b.up}</b> · 平 ${b.flat} · <b class="down">跌 ${b.down}</b>（上涨占比 ${fmtNum(b.up_ratio_pct, 1)}%）${limTxt}</span>
            <span class="muted">${esc(b.updated_at || "")}</span>
        </div>
        <div class="breadth-track" aria-label="全市场涨跌家数比例条">
            <div class="breadth-up" style="width:${upW}%"></div>
            <div class="breadth-flat" style="width:${flatW}%"></div>
            <div class="breadth-down" style="width:${downW}%"></div>
        </div>`;
}

function renderPulseSection() {
    const data = state.pulseData;
    const grid = document.getElementById("pulseOverviewGrid");
    const head = document.getElementById("pulseHeadline");
    const meta = document.getElementById("pulseMetaSubtitle");
    const upd = document.getElementById("pulseUpdatedAt");
    const readout = document.getElementById("pulseReadout");
    const segStrip = document.getElementById("pulseSegmentsStrip");
    const canvas = document.getElementById("pulseCanvas");

    if (!data || !data.indices) {
        if (grid) grid.innerHTML = `<div class="empty-state">五指数数据加载中…</div>`;
        return;
    }

    const cross = data.cross_summary || {};
    if (head) head.textContent = cross.headline || "五指数 5 分钟量价总览";
    if (upd) upd.textContent = `${data.trade_date || "--"} ${data.asof_time || "--"}`;
    if (meta) {
        meta.textContent = `去 U 型基准：近 ${data.base_day_count || 0} 个完整交易日同时段中位量${data.stale ? "（缓存兜底）" : ""}`;
    }

    const overview = cross.overview || [];
    if (grid) {
        grid.innerHTML = overview
            .map((ov) => {
                const active = ov.symbol === state.selectedPulseSym ? "active" : "";
                const pctCls = ov.today_cum_pct == null ? "muted" : ov.today_cum_pct >= 0 ? "up" : "down";
                const verd = ov.verdict || {};
                const leadTxt = ov.symbol === cross.lead_symbol ? " · 领跑" : "";
                return `
                    <button type="button" class="pulse-card ${active}" data-pulse-sym="${esc(ov.symbol)}">
                        <div class="pulse-card-top">
                            <span class="pulse-name">${esc(ov.name)}</span>
                            <span class="pulse-pct mono ${pctCls}">${fmtPct(ov.today_cum_pct)}</span>
                        </div>
                        <div class="pulse-metrics mono">
                            <span>涨 ${fmtRatio(ov.up_avg_ratio)}</span>
                            <span>跌 ${fmtRatio(ov.down_avg_ratio)}</span>
                            <span>质 ${fmtRatio(ov.quality_ratio)}</span>
                        </div>
                        <span class="pulse-verdict-tag tone-${esc(verd.tone || "neutral")}">${esc(verd.label || "待诊断")}${leadTxt}</span>
                    </button>`;
            })
            .join("");

        grid.querySelectorAll("[data-pulse-sym]").forEach((btn) => {
            btn.addEventListener("click", () => {
                state.selectedPulseSym = btn.dataset.pulseSym;
                renderPulseSection();
            });
        });
    }

    const cur = data.indices[state.selectedPulseSym] || data.indices[data.default_symbol];
    const formatPulseBar = (b) => {
        if (!b || !readout) return;
        const cap = b.capped ? " (封顶3.5x)" : "";
        const note = b.forming_note ? ` · ${b.forming_note}` : "";
        readout.innerHTML = `<span>${esc(cur.name)} · ${esc(b.time)} · 点位 ${fmtNum(b.close)} (本根 ${fmtPct(b.bar_ret_pct)} / 累计 ${fmtPct(b.cum_pct)}) · 同时段量比 <b>${fmtRatio(b.vol_ratio)}</b>${cap} · ${esc(b.style_label || "")}${esc(note)}</span>`;
    };

    if (cur && cur.bars && cur.bars.length) {
        formatPulseBar(cur.bars[cur.bars.length - 1]);
    } else if (readout) {
        readout.textContent = "该指数暂无有效 5m 分时序列";
    }

    renderPulseChart(canvas, cur, formatPulseBar);

    if (segStrip) {
        const segs = (cur && cur.segments) || [];
        segStrip.innerHTML = segs.length
            ? segs
                  .slice(-8)
                  .map(
                      (s) =>
                          `<span class="seg-pill ${esc(s.tag_tone || "")} mono">${esc(s.time_range)} ${esc(s.tag)} ${fmtPct(s.ret_pct)} (${fmtRatio(s.avg_ratio)})</span>`
                  )
                  .join("")
            : `<span class="muted">暂无连续波段切分</span>`;
    }
}

// ---------------------------------------------------------------------------
// 视图 1 右栏：实时异动通知流
// ---------------------------------------------------------------------------
function renderEventsFeed() {
    const feed = document.getElementById("eventsFeed");
    const badge = document.getElementById("badgeEventCount");
    const scope = document.getElementById("filterScope")?.value || "all";
    const dir = document.getElementById("filterDirection")?.value || "all";
    const sev = document.getElementById("filterSeverity")?.value || "all";

    const filtered = state.events.filter((ev) => {
        if (scope !== "all" && ev.scope !== scope) return false;
        if (dir !== "all" && ev.direction !== dir) return false;
        if (sev !== "all" && ev.severity !== sev) return false;
        return true;
    });

    if (badge) badge.textContent = String(state.events.length);

    if (!feed) return;
    if (!filtered.length) {
        feed.innerHTML = `<div class="empty-state">当前筛选条件下暂无异动通知。点击「演练拉升」可立即测试提醒链路。</div>`;
        return;
    }

    const sevMap = { critical: "强异动", warn: "关注", info: "常规" };
    const watchSet = new Set(state.watchlist.map((w) => w.code));
    feed.innerHTML = filtered
        .map((ev) => {
            const isStock = ev.scope === "stock" || ev.scope === "radar";
            const isSixDigit = /^\d{6}$/.test(String(ev.symbol || ""));
            const titleNode = isStock
                ? `<button type="button" class="event-title-btn" data-jump-code="${esc(ev.symbol)}">${esc(ev.title)}</button>`
                : `<span class="event-title">${esc(ev.title)}</span>`;
            const chTags = (ev.notified_channels || [])
                .map((c) => `<span class="channel-tag">已推 ${esc(c)}</span>`)
                .join(" ");

            const outcomes = (ev.metrics && ev.metrics.outcomes) || {};
            const outPills = [
                ["ret_5m", "+5m"],
                ["ret_15m", "+15m"],
                ["ret_30m", "+30m"],
            ]
                .filter(([k]) => outcomes[k] !== undefined && outcomes[k] !== null)
                .map(([k, lbl]) => {
                    const v = Number(outcomes[k]);
                    const cls = v > 0 ? "up" : v < 0 ? "down" : "";
                    return `<span class="outcome-pill ${cls} mono">${lbl} ${fmtPct(v)}</span>`;
                })
                .join("");
            const outcomeRow = outPills ? `<div class="outcome-tags">${outPills}</div>` : "";

            const quickBtns = [];
            if (isSixDigit && !watchSet.has(ev.symbol)) {
                quickBtns.push(`<button type="button" class="btn btn-soft btn-xs" data-ev-watch="${esc(ev.symbol)}" data-ev-name="${esc(ev.name || "")}">+ 盯盘</button>`);
            }
            if (ev.scope !== "digest" && ev.symbol) {
                quickBtns.push(`<button type="button" class="btn btn-xs" data-ev-mute="${esc(ev.symbol)}">静音1h</button>`);
            }
            const quickHtml = quickBtns.length ? `<span class="event-quick-actions">${quickBtns.join("")}</span>` : "";

            return `
                <article class="event-item dir-${esc(ev.direction || "neutral")}">
                    <div class="event-top">
                        <div class="event-title-wrap">
                            <span class="sev-badge sev-${esc(ev.severity || "warn")}">${sevMap[ev.severity] || "关注"}</span>
                            ${titleNode}
                        </div>
                        <span class="mono muted">${esc(ev.event_time || "")}</span>
                    </div>
                    <p class="event-summary">${esc(ev.summary || "")}</p>
                    ${outcomeRow}
                    <div class="event-foot mono">
                        <span>${esc(ev.trade_date || "")} · 现价 ${fmtNum(ev.price)} (${fmtPct(ev.change_pct)}) · 量比 ${fmtRatio(ev.vol_ratio)}</span>
                        <span style="display:inline-flex;align-items:center;gap:6px;flex-wrap:wrap;">${chTags}${quickHtml}</span>
                    </div>
                </article>`;
        })
        .join("");

    feed.querySelectorAll("[data-jump-code]").forEach((btn) => {
        btn.addEventListener("click", () => {
            const code = btn.dataset.jumpCode;
            switchView("watchlist");
            loadStockMinute(code);
        });
    });

    feed.querySelectorAll("[data-ev-watch]").forEach((btn) => {
        btn.addEventListener("click", async () => {
            btn.disabled = true;
            try {
                await apiJson("/api/watchlist", {
                    method: "POST",
                    body: JSON.stringify({ code: btn.dataset.evWatch, name: btn.dataset.evName || undefined, group_name: "异动捕获" }),
                });
                showToast("已加入盯盘", `${btn.dataset.evName || btn.dataset.evWatch}(${btn.dataset.evWatch}) 已加入自选监控`, "up");
                await refreshWatchlist();
                renderEventsFeed();
                renderRadarTable();
            } catch (err) {
                btn.disabled = false;
                showToast("添加失败", err.message, "down");
            }
        });
    });

    feed.querySelectorAll("[data-ev-mute]").forEach((btn) => {
        btn.addEventListener("click", async () => {
            btn.disabled = true;
            const sym = btn.dataset.evMute;
            try {
                const res = await apiJson("/api/alerts/mute", {
                    method: "POST",
                    body: JSON.stringify({ symbol: sym, minutes: 60 }),
                });
                showToast("已静音 1 小时", `${sym} 至 ${res.data?.until_time || ""} 前不再触发新告警`, "neutral");
                btn.textContent = "已静音";
            } catch (err) {
                btn.disabled = false;
                showToast("静音失败", err.message, "down");
            }
        });
    });
}

// ---------------------------------------------------------------------------
// 视图 2：自选分时盯盘
// ---------------------------------------------------------------------------
function renderWatchlistTable() {
    const tbody = document.getElementById("watchlistTableBody");
    if (!tbody) return;
    if (!state.watchlist.length) {
        tbody.innerHTML = `<tr><td colspan="9" class="empty-state">暂无盯盘标的，请在上方输入 6 位代码添加。</td></tr>`;
        return;
    }

    tbody.innerHTML = state.watchlist
        .map((item) => {
            const selected = item.code === state.selectedStockCode ? "selected" : "";
            const chgCls = item.change_pct == null ? "muted" : item.change_pct >= 0 ? "up" : "down";
            const dRatioCls =
                item.projected_daily_ratio >= 2.0 ? "ratio-hot" : item.projected_daily_ratio >= 1.3 ? "ratio-warm" : "ratio-cool";
            const mRatioCls =
                item.latest_1m_ratio >= 3.0 ? "ratio-hot" : item.latest_1m_ratio >= 1.8 ? "ratio-warm" : "ratio-cool";
            const statusText = !item.enabled
                ? `<span class="muted">已暂停</span>`
                : item.has_anomaly
                ? `<span class="sev-badge sev-critical">异动触发</span>`
                : `<span class="down">监控中</span>`;
            const vwapCls = item.vwap_bias_pct == null ? "muted" : item.vwap_bias_pct >= 0 ? "up" : "down";
            return `
                <tr class="${selected}" data-stock-code="${esc(item.code)}">
                    <td>
                        <strong>${esc(item.name || item.code)}</strong>
                        <span class="mono muted" style="display:block;font-size:11px;">${esc(item.code)} · ${esc(item.group_name || "")}</span>
                    </td>
                    <td class="num mono">${fmtNum(item.price)}</td>
                    <td class="num mono ${chgCls}">${fmtPct(item.change_pct)}</td>
                    <td class="num mono"><span class="ratio-badge ${dRatioCls}">${fmtRatio(item.projected_daily_ratio)}</span></td>
                    <td class="num mono"><span class="ratio-badge ${mRatioCls}">${fmtRatio(item.latest_1m_ratio)}</span></td>
                    <td class="num mono ${vwapCls}">${fmtPct(item.vwap_bias_pct)}</td>
                    <td class="num mono">${item.spike_count_today ?? 0} 次</td>
                    <td>${statusText}</td>
                    <td>
                        <button type="button" class="btn btn-sm" data-toggle-code="${esc(item.code)}" data-enabled="${item.enabled ? "1" : "0"}">${item.enabled ? "暂停" : "恢复"}</button>
                        <button type="button" class="btn btn-danger btn-sm" data-del-code="${esc(item.code)}">删除</button>
                    </td>
                </tr>`;
        })
        .join("");

    tbody.querySelectorAll("tr[data-stock-code]").forEach((row) => {
        row.addEventListener("click", (e) => {
            if (e.target.closest("button")) return;
            loadStockMinute(row.dataset.stockCode);
        });
    });

    tbody.querySelectorAll("[data-toggle-code]").forEach((btn) => {
        btn.addEventListener("click", async (e) => {
            e.stopPropagation();
            const code = btn.dataset.toggleCode;
            const nextEnabled = btn.dataset.enabled !== "1";
            try {
                await apiJson("/api/watchlist", {
                    method: "POST",
                    body: JSON.stringify({ code, enabled: nextEnabled }),
                });
                await refreshWatchlist();
            } catch (err) {
                showToast("更新失败", err.message, "down");
            }
        });
    });

    tbody.querySelectorAll("[data-del-code]").forEach((btn) => {
        btn.addEventListener("click", async (e) => {
            e.stopPropagation();
            const code = btn.dataset.delCode;
            btn.disabled = true;
            try {
                await apiJson(`/api/watchlist/${encodeURIComponent(code)}`, { method: "DELETE" });
                showToast("已移除盯盘", `标的 ${code} 已从列表移除`, "neutral");
                await refreshWatchlist();
                renderRadarTable();
                if (state.selectedStockCode === code) {
                    state.selectedStockCode = state.watchlist[0]?.code || null;
                    if (state.selectedStockCode) {
                        loadStockMinute(state.selectedStockCode);
                    } else {
                        state.minutePayload = null;
                        const titleEl = document.getElementById("minuteChartTitle");
                        const readoutEl = document.getElementById("minuteReadout");
                        if (titleEl) titleEl.textContent = "个股 1m 分时量能图";
                        if (readoutEl) readoutEl.textContent = "点击左侧任意自选股加载 1 分钟分时详情";
                        renderMinuteChart(document.getElementById("minuteCanvas"), null);
                    }
                }
            } catch (err) {
                btn.disabled = false;
                showToast("删除失败", err.message, "down");
            }
        });
    });
}

async function loadStockMinute(code, force = false) {
    if (!code) return;
    const reqId = ++state.minuteReqSeq;
    state.selectedStockCode = code;
    renderWatchlistTable();
    const titleEl = document.getElementById("minuteChartTitle");
    const readoutEl = document.getElementById("minuteReadout");
    if (readoutEl) readoutEl.textContent = `正在加载 ${code} 的 1 分钟分时序列…`;

    try {
        const res = await apiJson(`/api/stock/${encodeURIComponent(code)}/minute${force ? "?force=true" : ""}`);
        if (reqId !== state.minuteReqSeq) return;
        const payload = res.data;
        state.minutePayload = payload;
        if (titleEl) {
            titleEl.textContent = `${payload.name || code} (${code}) · 1m 分时量能（日内脉冲 ${payload.spike_count || 0} 次）`;
        }
        const fmtBar = (b) => {
            if (!b || !readoutEl) return;
            const anomMap = { spike_up: "▲ 放量拉升脉冲", spike_down: "▼ 放量下杀脉冲", spike_flat: "◆ 放量滞涨" };
            const anomTxt = b.anomaly ? ` · ${anomMap[b.anomaly]}` : "";
            readoutEl.textContent = `${b.time} · 现价 ${fmtNum(b.price)} (${fmtPct(b.pct)}) · VWAP ${fmtNum(b.vwap)} · 1m量 ${fmtNum(b.vol_hands, 0)}手 / ${fmtNum(b.amount_wan, 0)}万 · 1m量比 ${fmtRatio(b.vol_ratio_1m)}${anomTxt}`;
        };
        const bars = payload.bars || [];
        if (bars.length) fmtBar(bars[bars.length - 1]);
        renderMinuteChart(document.getElementById("minuteCanvas"), payload, fmtBar);
    } catch (err) {
        if (reqId !== state.minuteReqSeq) return;
        if (readoutEl) readoutEl.textContent = `加载失败：${err.message}`;
    }
}

// ---------------------------------------------------------------------------
// 视图 3：活跃 TOP 60 放量雷达
// ---------------------------------------------------------------------------
function renderRadarTable() {
    const tbody = document.getElementById("radarTableBody");
    const sub = document.getElementById("radarMetaSubtitle");
    const onlyHits = document.getElementById("radarOnlyHits")?.checked;
    const radar = state.radar || {};
    const items = (radar.items || []).filter((x) => !onlyHits || x.is_hit);

    if (sub) {
        sub.textContent = `扫描 ${radar.total || 0} 只活跃股 · 命中 ${radar.hit_count || 0} 只（量比 ≥ ${radar.min_ratio || 2.2}x 且成交额 ≥ ${radar.min_amount_yi || 3} 亿）· 更新于 ${radar.updated_at || "--"}`;
    }
    if (!tbody) return;
    if (!items.length) {
        tbody.innerHTML = `<tr><td colspan="9" class="empty-state">暂无雷达数据，可点击「立即刷新」或「立即巡检」采集。</td></tr>`;
        return;
    }

    const watchSet = new Set(state.watchlist.map((w) => w.code));
    tbody.innerHTML = items
        .map((row) => {
            const chgCls = row.change_pct >= 0 ? "up" : "down";
            const tagCls = row.tone === "up" ? "tone-bull" : row.tone === "down" ? "tone-bear" : row.tone === "warn" ? "tone-warn" : "tone-neutral";
            const inWl = watchSet.has(row.code);
            return `
                <tr>
                    <td><strong>${esc(row.name)}</strong> <span class="mono muted">${esc(row.code)}</span></td>
                    <td><span class="pulse-verdict-tag ${tagCls}" style="margin:0;">${esc(row.tag)}</span></td>
                    <td class="num mono">${fmtNum(row.price)}</td>
                    <td class="num mono ${chgCls}">${fmtPct(row.change_pct)}</td>
                    <td class="num mono"><span class="ratio-badge ${row.is_hit ? "ratio-hot" : "ratio-cool"}">${fmtRatio(row.vol_ratio)}</span></td>
                    <td class="num mono">${fmtNum(row.amount_yi)}</td>
                    <td class="num mono">${fmtNum(row.turnover)}%</td>
                    <td class="num mono">${fmtNum(row.amplitude_pct)}%</td>
                    <td>
                        <button type="button" class="btn btn-sm" data-radar-minute="${esc(row.code)}">看分时</button>
                        <button type="button" class="btn btn-soft btn-sm" data-radar-add="${esc(row.code)}" data-radar-name="${esc(row.name)}" ${inWl ? "disabled" : ""}>${inWl ? "已盯盘" : "+ 盯盘"}</button>
                    </td>
                </tr>`;
        })
        .join("");

    tbody.querySelectorAll("[data-radar-minute]").forEach((btn) => {
        btn.addEventListener("click", () => {
            switchView("watchlist");
            loadStockMinute(btn.dataset.radarMinute);
        });
    });

    tbody.querySelectorAll("[data-radar-add]").forEach((btn) => {
        btn.addEventListener("click", async () => {
            btn.disabled = true;
            try {
                await apiJson("/api/watchlist", {
                    method: "POST",
                    body: JSON.stringify({ code: btn.dataset.radarAdd, name: btn.dataset.radarName, group_name: "雷达捕获" }),
                });
                showToast("已加入盯盘", `${btn.dataset.radarName}(${btn.dataset.radarAdd}) 已纳入 1m 异动监控`, "up");
                await refreshWatchlist();
                renderRadarTable();
            } catch (err) {
                btn.disabled = false;
                showToast("添加失败", err.message, "down");
            }
        });
    });
}

// ---------------------------------------------------------------------------
// 视图 4：规则、多通道通知与健康面板
// ---------------------------------------------------------------------------
function fillRulesForm(r) {
    if (!r) return;
    const setCheck = (id, v) => { const el = document.getElementById(id); if (el) el.checked = !!v; };
    const setVal = (id, v) => { const el = document.getElementById(id); if (el && v !== undefined) el.value = v; };
    setCheck("ruleIndexEnabled", r.index_pulse_enabled);
    setVal("ruleIndexRatio", r.index_pulse_ratio);
    setVal("ruleIndexMinRet", r.index_pulse_min_ret_pct);
    setCheck("ruleIndexCumEnabled", r.index_cum_enabled ?? true);
    setVal("ruleIndexCumStep", r.index_cum_step_pct ?? 1.0);
    setCheck("ruleMinEnabled", r.minute_spike_enabled);
    setVal("ruleMinRatio", r.minute_spike_ratio);
    setVal("ruleMinAmtWan", r.minute_min_amount_wan);
    setCheck("ruleRapidEnabled", r.rapid_move_enabled);
    setVal("ruleRapidPct", r.rapid_move_pct);
    setVal("ruleRapidVol", r.rapid_move_vol_ratio);
    setCheck("ruleDailyEnabled", r.daily_surge_enabled);
    setVal("ruleDailyRatio", r.daily_proj_ratio);
    setCheck("ruleVwapEnabled", r.vwap_cross_enabled);
    setVal("ruleVwapRatio", r.vwap_cross_vol_ratio);
    setCheck("ruleRadarEnabled", r.radar_enabled);
    setVal("ruleRadarRatio", r.radar_min_ratio);
    setVal("ruleRadarAmtYi", r.radar_min_amount_yi);
    setCheck("ruleQuietNonTrading", r.quiet_non_trading);
    setVal("ruleCooldown", r.cooldown_minutes);
    setVal("rulePollSec", r.poll_interval_sec);
    setCheck("ruleGlobalEnabled", r.global_enabled ?? true);
    setVal("ruleGlobalMovePct", r.global_move_pct ?? 0.45);
    setVal("ruleGlobalVixMovePct", r.global_vix_move_pct ?? 3.0);
    setCheck("ruleDigestEnabled", r.digest_enabled ?? true);
    setCheck("ruleMergeAlerts", r.merge_same_symbol_alerts ?? true);
}

function renderChannelsList() {
    const box = document.getElementById("channelList");
    if (!box) return;
    if (!state.channels.length) {
        box.innerHTML = `<div class="empty-state">尚未配置外部推送通道。可添加飞书、钉钉、企业微信、Server酱、Bark 或 Telegram 机器人。</div>`;
        return;
    }

    box.innerHTML = state.channels
        .map((ch) => {
            const stTxt = ch.last_status || "";
            const stCls = !stTxt ? "muted" : stTxt.startsWith("OK") ? "down" : "up";
            return `
            <div class="channel-card">
                <div class="channel-meta">
                    <div class="channel-name">
                        <span>${esc(ch.name)}</span>
                        <span class="channel-type-pill">${esc(ch.channel_type)}</span>
                        <span class="sev-badge sev-${esc(ch.min_severity)}">${esc(ch.min_severity)}+</span>
                        ${ch.enabled ? `<span class="down" style="font-size:11.5px;">启用</span>` : `<span class="muted" style="font-size:11.5px;">已停用</span>`}
                    </div>
                    <div class="mono muted" style="font-size:11.5px;">
                        目标：${esc(ch.target_masked || "****")}${ch.has_secret ? " · 已配置签名密钥" : ""}
                    </div>
                    <div class="${stCls}" style="font-size:11.5px;">
                        最近投递：${esc(ch.last_sent_at || "尚未发送")} ${stTxt ? `（${esc(stTxt)}）` : ""}
                    </div>
                </div>
                <div style="display:flex;gap:6px;flex-wrap:wrap;">
                    <button type="button" class="btn btn-soft btn-sm" data-ch-test="${ch.id}">测试发送</button>
                    <button type="button" class="btn btn-sm" data-ch-toggle="${ch.id}" data-enabled="${ch.enabled ? "1" : "0"}">${ch.enabled ? "停用" : "启用"}</button>
                    <button type="button" class="btn btn-danger btn-sm" data-ch-del="${ch.id}">删除</button>
                </div>
            </div>`;
        })
        .join("");

    box.querySelectorAll("[data-ch-test]").forEach((btn) => {
        btn.addEventListener("click", async () => {
            btn.disabled = true;
            try {
                const res = await apiJson(`/api/channels/${btn.dataset.chTest}/test`, { method: "POST" });
                showToast(res.ok ? "测试推送成功" : "测试推送失败", res.message || "", res.ok ? "up" : "down");
                await refreshChannels();
            } catch (err) {
                showToast("测试失败", err.message, "down");
            } finally {
                btn.disabled = false;
            }
        });
    });

    box.querySelectorAll("[data-ch-toggle]").forEach((btn) => {
        btn.addEventListener("click", async () => {
            btn.disabled = true;
            try {
                await apiJson(`/api/channels/${btn.dataset.chToggle}`, {
                    method: "PUT",
                    body: JSON.stringify({ enabled: btn.dataset.enabled !== "1" }),
                });
                await refreshChannels();
            } catch (err) {
                btn.disabled = false;
                showToast("更新失败", err.message, "down");
            }
        });
    });

    box.querySelectorAll("[data-ch-del]").forEach((btn) => {
        btn.addEventListener("click", async () => {
            btn.disabled = true;
            try {
                await apiJson(`/api/channels/${btn.dataset.chDel}`, { method: "DELETE" });
                showToast("已删除通道", "外部通知通道已移除", "neutral");
                await refreshChannels();
            } catch (err) {
                btn.disabled = false;
                showToast("删除失败", err.message, "down");
            }
        });
    });
}

async function refreshHealthPanel() {
    try {
        const h = await apiJson("/api/health");
        updateSessionStatus(h.session, h.rss_mb, h.monitor);
        const kpi = document.getElementById("healthKpiGrid");
        if (kpi) {
            const backendLbl = h.db?.backend === "firestore+sqlite"
                ? (h.db?.firestore?.hydrated ? "Firestore 云端" : "Firestore 待同步")
                : `SQLite ${h.db?.db_size_kb ?? 0} KB`;
            kpi.innerHTML = `
                <div class="kpi-box"><div class="kpi-label">进程常驻内存</div><div class="kpi-val mono">${h.rss_mb ?? "--"} MiB</div></div>
                <div class="kpi-box"><div class="kpi-label">连续运行 / 巡检轮次</div><div class="kpi-val mono">${Math.round(h.uptime_seconds || 0)}s / ${h.monitor?.cycle_count ?? 0}</div></div>
                <div class="kpi-box"><div class="kpi-label">存储模式 / 今日告警</div><div class="kpi-val mono">${esc(backendLbl)} / ${h.db?.events_today ?? 0}</div></div>
                <div class="kpi-box"><div class="kpi-label">在线 SSE / 启用通道</div><div class="kpi-val mono">${h.monitor?.sse_subscribers ?? 0} / ${h.db?.channels_enabled ?? 0}</div></div>
            `;
        }
        const tbody = document.getElementById("httpHealthBody");
        if (tbody) {
            const entries = Object.entries(h.http_health || {});
            tbody.innerHTML = entries.length
                ? entries
                      .map(
                          ([host, info]) => `
                          <tr>
                              <td class="mono">${esc(host)}</td>
                              <td><span class="sev-badge ${info.status === "healthy" ? "sev-info" : "sev-warn"}">${esc(info.status)}</span></td>
                              <td class="num mono">${fmtNum(info.success_rate_pct, 1)}%</td>
                              <td class="num mono">${info.samples}</td>
                              <td class="num mono">${fmtNum(info.p95_ms, 0)} ms</td>
                              <td class="muted">${esc(info.last_error || "—")}</td>
                          </tr>`
                      )
                      .join("")
                : `<tr><td colspan="6" class="empty-state">尚未产生外部行情请求</td></tr>`;
        }
    } catch (_) {}
}

// ---------------------------------------------------------------------------
// 数据刷新与 SSE 实时订阅
// ---------------------------------------------------------------------------
async function refreshOverview() {
    try {
        const res = await apiJson("/api/overview");
        const d = res.data || {};
        updateSessionStatus(d.session, d.monitor?.rss_mb, d.monitor);
        state.pulseData = d.pulse;
        state.breadthData = d.breadth || null;
        state.globalData = d.global;
        state.watchlist = d.watchlist || [];
        state.radar = d.radar || { items: [] };
        state.events = d.recent_events || [];
        state.rules = d.rules || {};
        renderGlobalSection();
        renderBreadthBar();
        renderPulseSection();
        renderEventsFeed();
        renderWatchlistTable();
        renderRadarTable();
        const rulesForm = document.getElementById("rulesForm");
        const isEditingRules = state.rulesDirty || (rulesForm && rulesForm.contains(document.activeElement));
        if (!state.rulesInitialized || !isEditingRules) {
            fillRulesForm(state.rules);
            state.rulesInitialized = true;
        }
        if (!state.selectedStockCode && state.watchlist.length) {
            state.selectedStockCode = state.watchlist[0].code;
        }
    } catch (err) {
        showToast("加载概览失败", err.message, "down");
    }
}

async function refreshWatchlist() {
    const res = await apiJson("/api/watchlist");
    state.watchlist = res.data || [];
    renderWatchlistTable();
}

async function refreshChannels() {
    const res = await apiJson("/api/channels");
    state.channels = res.data || [];
    renderChannelsList();
}

function handleIncomingAlert(ev) {
    if (!ev) return;
    if (ev.id != null) {
        if (state.seenAlertIds.has(ev.id)) return;
        state.seenAlertIds.add(ev.id);
        if (state.seenAlertIds.size > 300) {
            const first = state.seenAlertIds.values().next().value;
            state.seenAlertIds.delete(first);
        }
    }
    state.events = [ev, ...state.events.filter((x) => x.id !== ev.id)].slice(0, 200);
    renderEventsFeed();
    showToast(ev.title, ev.summary, ev.direction);
    playAlertTone(ev.direction);
    sendBrowserNotification(ev);
}

function connectSSE() {
    if (typeof EventSource !== "function") return;
    if (state.sse) {
        try { state.sse.close(); } catch (_) {}
    }
    const dot = document.getElementById("sseDot");
    const lbl = document.getElementById("sseLabel");
    const es = new EventSource("/api/stream");
    state.sse = es;

    es.addEventListener("hello", (e) => {
        if (dot) dot.className = "status-dot online";
        if (lbl) lbl.textContent = "SSE 实时已连";
        try {
            const payload = JSON.parse(e.data);
            updateSessionStatus(payload.session, payload.rss_mb, null);
        } catch (_) {}
    });

    es.addEventListener("alert", (e) => {
        try {
            const payload = JSON.parse(e.data);
            handleIncomingAlert(payload.event);
        } catch (_) {}
    });

    es.addEventListener("tick", async (e) => {
        try {
            const payload = JSON.parse(e.data);
            updateSessionStatus(payload.session, payload.rss_mb, null);
            await refreshOverview();
            if (state.activeView === "watchlist" && state.selectedStockCode) {
                loadStockMinute(state.selectedStockCode, false);
            }
        } catch (_) {}
    });

    es.onerror = () => {
        if (dot) dot.className = "status-dot offline";
        if (lbl) lbl.textContent = "SSE 重连中";
    };
}

function switchView(viewName) {
    state.activeView = viewName;
    document.querySelectorAll(".nav-tab").forEach((b) => {
        b.classList.toggle("active", b.dataset.view === viewName);
    });
    document.querySelectorAll(".view-panel").forEach((p) => {
        p.classList.toggle("active", p.id === `view-${viewName}`);
    });
    if (viewName === "live") {
        setTimeout(() => renderPulseSection(), 20);
    } else if (viewName === "watchlist") {
        if (!state.minutePayload && state.selectedStockCode) {
            loadStockMinute(state.selectedStockCode);
        } else if (state.minutePayload) {
            setTimeout(() => renderMinuteChart(document.getElementById("minuteCanvas"), state.minutePayload), 20);
        }
    } else if (viewName === "radar") {
        renderRadarTable();
    } else if (viewName === "settings") {
        refreshChannels();
        refreshHealthPanel();
    }
}

const CHANNEL_HINTS = {
    feishu: { target: "https://open.feishu.cn/open-apis/bot/v2/hook/...", secret: "飞书签名校验 Secret（可选）" },
    dingtalk: { target: "https://oapi.dingtalk.com/robot/send?access_token=...", secret: "钉钉加签密钥 SEC...（可选）" },
    wecom: { target: "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...", secret: "企业微信无需签名（留空）" },
    serverchan: { target: "SCT... SendKey 或完整 ftqq.com 链接", secret: "无需填写（留空）" },
    bark: { target: "https://api.day.app/<你的DeviceKey>", secret: "无需填写（留空）" },
    telegram: { target: "BotToken（格式 123456:ABC...）", secret: "必填：Telegram chat_id（如 -100xxx）" },
    webhook: { target: "https://your-server.example.com/webhook", secret: "HMAC-SHA256 签名密钥（可选）" },
};

function updateChannelPlaceholders() {
    const typeEl = document.getElementById("chType");
    const tgtEl = document.getElementById("chTarget");
    const secEl = document.getElementById("chSecret");
    const hint = CHANNEL_HINTS[typeEl?.value] || CHANNEL_HINTS.webhook;
    if (tgtEl) tgtEl.placeholder = hint.target;
    if (secEl) secEl.placeholder = hint.secret;
}

// ---------------------------------------------------------------------------
// 交互绑定与启动
// ---------------------------------------------------------------------------
function bindEvents() {
    document.querySelectorAll(".nav-tab").forEach((btn) => {
        btn.addEventListener("click", () => switchView(btn.dataset.view));
    });

    document.getElementById("btnSoundToggle")?.addEventListener("click", (e) => {
        state.soundEnabled = !state.soundEnabled;
        e.currentTarget.classList.toggle("active", state.soundEnabled);
        e.currentTarget.textContent = `声音: ${state.soundEnabled ? "开" : "关"}`;
        if (state.soundEnabled) playAlertTone("up");
    });

    document.getElementById("btnDesktopNotify")?.addEventListener("click", async (e) => {
        if (typeof Notification === "undefined") {
            showToast("浏览器不支持", "当前环境不支持桌面通知 API", "neutral");
            return;
        }
        const perm = await Notification.requestPermission();
        e.currentTarget.classList.toggle("active", perm === "granted");
        e.currentTarget.textContent = perm === "granted" ? "桌面通知: 开" : "桌面通知";
        showToast("桌面通知状态", perm === "granted" ? "已授权，盘中异动将弹出桌面提醒" : "未获得浏览器通知授权", perm === "granted" ? "up" : "neutral");
    });

    document.getElementById("btnScanNow")?.addEventListener("click", async (e) => {
        const btn = e.currentTarget;
        btn.disabled = true;
        btn.textContent = "巡检中…";
        try {
            const res = await apiJson("/api/scan/now?notify=false", { method: "POST" });
            await refreshOverview();
            if (res.data?.status === "busy") {
                showToast("巡检进行中", "后台已有巡检轮次在运行，稍后自动刷新", "neutral");
            } else {
                showToast("巡检完成", `耗时 ${res.data?.elapsed_sec ?? "--"}s · RSS ${res.data?.rss_mb ?? "--"} MiB`, "up");
            }
        } catch (err) {
            showToast("巡检失败", err.message, "down");
        } finally {
            btn.disabled = false;
            btn.textContent = "立即巡检";
        }
    });

    document.getElementById("btnRefreshGlobal")?.addEventListener("click", async (e) => {
        const btn = e.currentTarget;
        btn.disabled = true;
        try {
            const res = await apiJson("/api/global?force=true");
            state.globalData = res.data;
            renderGlobalSection();
        } catch (err) {
            showToast("刷新外围失败", err.message, "down");
        } finally {
            btn.disabled = false;
        }
    });

    document.getElementById("btnRefreshPulse")?.addEventListener("click", async () => {
        try {
            const res = await apiJson("/api/pulse?force=true");
            state.pulseData = res.data;
            renderPulseSection();
        } catch (err) {
            showToast("刷新指数失败", err.message, "down");
        }
    });

    const triggerSim = async (dir) => {
        try {
            const res = await apiJson("/api/alerts/simulate", {
                method: "POST",
                body: JSON.stringify({ symbol: "300750", name: "宁德时代", direction: dir, dispatch_external: false }),
            });
            handleIncomingAlert(res.data);
        } catch (err) {
            showToast("演练失败", err.message, "down");
        }
    };
    document.getElementById("btnSendDigest")?.addEventListener("click", async (e) => {
        const btn = e.currentTarget;
        btn.disabled = true;
        try {
            const res = await apiJson("/api/digest/send", {
                method: "POST",
                body: JSON.stringify({ dispatch_external: true }),
            });
            handleIncomingAlert(res.data);
        } catch (err) {
            showToast("简报生成失败", err.message, "down");
        } finally {
            btn.disabled = false;
        }
    });
    document.getElementById("btnSimulateUp")?.addEventListener("click", () => triggerSim("up"));
    document.getElementById("btnSimulateDown")?.addEventListener("click", () => triggerSim("down"));

    document.getElementById("btnClearSim")?.addEventListener("click", async () => {
        try {
            const delRes = await apiJson("/api/events?simulated_only=true", { method: "DELETE" });
            const res = await apiJson("/api/events?limit=80");
            state.events = res.data || [];
            renderEventsFeed();
            showToast("已清空演练", `移除 ${delRes.deleted ?? 0} 条演练记录`, "neutral");
        } catch (err) {
            showToast("清空失败", err.message, "down");
        }
    });

    ["filterScope", "filterDirection", "filterSeverity"].forEach((id) => {
        document.getElementById(id)?.addEventListener("change", renderEventsFeed);
    });

    document.getElementById("addWatchForm")?.addEventListener("submit", async (e) => {
        e.preventDefault();
        const code = document.getElementById("addCode").value.trim();
        const name = document.getElementById("addName").value.trim();
        const group_name = document.getElementById("addGroup").value.trim() || "默认自选";
        const minute_spike_ratio = document.getElementById("addSpikeRatio").value;
        const defense_price = document.getElementById("addDefense").value;
        const target_price = document.getElementById("addTarget").value;
        try {
            const res = await apiJson("/api/watchlist", {
                method: "POST",
                body: JSON.stringify({
                    code,
                    name: name || undefined,
                    group_name,
                    minute_spike_ratio: minute_spike_ratio ? Number(minute_spike_ratio) : null,
                    defense_price: defense_price ? Number(defense_price) : null,
                    target_price: target_price ? Number(target_price) : null,
                }),
            });
            e.target.reset();
            showToast("已加入盯盘", `${res.data.name || res.data.code} (${res.data.code})`, "up");
            await refreshWatchlist();
            renderRadarTable();
            loadStockMinute(res.data.code);
        } catch (err) {
            showToast("添加失败", err.message, "down");
        }
    });

    document.getElementById("btnRefreshMinute")?.addEventListener("click", () => {
        if (state.selectedStockCode) loadStockMinute(state.selectedStockCode, true);
    });

    document.getElementById("radarOnlyHits")?.addEventListener("change", renderRadarTable);
    document.getElementById("btnRefreshRadar")?.addEventListener("click", async (e) => {
        const btn = e.currentTarget;
        btn.disabled = true;
        try {
            const res = await apiJson("/api/scan/now?notify=false", { method: "POST" });
            await refreshOverview();
            showToast(res.data?.status === "busy" ? "巡检进行中" : "雷达已刷新", `耗时 ${res.data?.elapsed_sec ?? "--"}s`, "up");
        } catch (err) {
            showToast("刷新雷达失败", err.message, "down");
        } finally {
            btn.disabled = false;
        }
    });

    const rulesForm = document.getElementById("rulesForm");
    if (rulesForm) {
        ["input", "change"].forEach((evtName) => {
            rulesForm.addEventListener(evtName, () => {
                state.rulesDirty = true;
                const hint = document.getElementById("rulesSaveHint");
                if (hint) hint.textContent = "有未保存更改";
            });
        });
    }

    rulesForm?.addEventListener("submit", async (e) => {
        e.preventDefault();
        const hint = document.getElementById("rulesSaveHint");
        try {
            const num = (id) => {
                const raw = document.getElementById(id).value.trim();
                if (!raw) throw new Error("存在未填写的数值参数，请检查后再保存");
                const v = Number(raw);
                if (!Number.isFinite(v)) throw new Error("存在无效数值，请输入合法数字");
                return v;
            };
            const chk = (id) => !!document.getElementById(id).checked;
            const res = await apiJson("/api/rules", {
                method: "PUT",
                body: JSON.stringify({
                    index_pulse_enabled: chk("ruleIndexEnabled"),
                    index_pulse_ratio: num("ruleIndexRatio"),
                    index_pulse_min_ret_pct: num("ruleIndexMinRet"),
                    index_cum_enabled: chk("ruleIndexCumEnabled"),
                    index_cum_step_pct: num("ruleIndexCumStep"),
                    minute_spike_enabled: chk("ruleMinEnabled"),
                    minute_spike_ratio: num("ruleMinRatio"),
                    minute_min_amount_wan: num("ruleMinAmtWan"),
                    rapid_move_enabled: chk("ruleRapidEnabled"),
                    rapid_move_pct: num("ruleRapidPct"),
                    rapid_move_vol_ratio: num("ruleRapidVol"),
                    daily_surge_enabled: chk("ruleDailyEnabled"),
                    daily_proj_ratio: num("ruleDailyRatio"),
                    vwap_cross_enabled: chk("ruleVwapEnabled"),
                    vwap_cross_vol_ratio: num("ruleVwapRatio"),
                    radar_enabled: chk("ruleRadarEnabled"),
                    radar_min_ratio: num("ruleRadarRatio"),
                    radar_min_amount_yi: num("ruleRadarAmtYi"),
                    quiet_non_trading: chk("ruleQuietNonTrading"),
                    cooldown_minutes: num("ruleCooldown"),
                    poll_interval_sec: num("rulePollSec"),
                    global_enabled: chk("ruleGlobalEnabled"),
                    global_move_pct: num("ruleGlobalMovePct"),
                    global_vix_move_pct: num("ruleGlobalVixMovePct"),
                    digest_enabled: chk("ruleDigestEnabled"),
                    merge_same_symbol_alerts: chk("ruleMergeAlerts"),
                }),
            });
            state.rules = res.data;
            state.rulesDirty = false;
            if (hint) hint.textContent = "已保存并实时生效";
            showToast("规则已更新", "新阈值将在下一轮巡检立即生效", "up");
        } catch (err) {
            showToast("保存失败", err.message, "down");
        }
    });

    document.getElementById("chType")?.addEventListener("change", updateChannelPlaceholders);
    updateChannelPlaceholders();

    document.getElementById("channelForm")?.addEventListener("submit", async (e) => {
        e.preventDefault();
        try {
            await apiJson("/api/channels", {
                method: "POST",
                body: JSON.stringify({
                    name: document.getElementById("chName").value.trim(),
                    channel_type: document.getElementById("chType").value,
                    min_severity: document.getElementById("chSeverity").value,
                    target: document.getElementById("chTarget").value.trim(),
                    secret: document.getElementById("chSecret").value.trim(),
                }),
            });
            e.target.reset();
            updateChannelPlaceholders();
            showToast("已新增通道", "可点击「测试发送」验证连通性", "up");
            await refreshChannels();
        } catch (err) {
            showToast("新增失败", err.message, "down");
        }
    });

    document.getElementById("btnRefreshHealth")?.addEventListener("click", async () => {
        await refreshHealthPanel();
        showToast("状态已刷新", "已读取最新内存与数据源健康指标", "neutral");
    });

    window.addEventListener("resize", () => {
        if (state.activeView === "live" && state.pulseData) renderPulseSection();
        if (state.activeView === "watchlist" && state.minutePayload) {
            const canvas = document.getElementById("minuteCanvas");
            renderMinuteChart(canvas, state.minutePayload, canvas?._minuteState?.onHoverBar);
        }
    });
}

function bindAuthModal() {
    document.getElementById("authForm")?.addEventListener("submit", async (e) => {
        e.preventDefault();
        const input = document.getElementById("authTokenInput");
        const btn = document.getElementById("authSubmitBtn");
        const token = (input?.value || "").trim();
        if (!token) return;
        if (btn) btn.disabled = true;
        try {
            const res = await fetch("/api/auth/login", {
                method: "POST",
                credentials: "same-origin",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ token }),
            });
            const data = await res.json().catch(() => ({}));
            if (!res.ok) {
                showAuthModal(data.detail || data.message || "口令校验失败");
                return;
            }
            if (input) input.value = "";
            hideAuthModal();
            showToast("已解锁", "访问会话已建立，正在加载实时行情", "up");
            await refreshOverview();
            connectSSE();
            refreshHealthPanel();
        } catch (err) {
            showAuthModal(err.message || "网络异常，请重试");
        } finally {
            if (btn) btn.disabled = false;
        }
    });
}

async function bootstrap() {
    bindEvents();
    bindAuthModal();
    try {
        const authRes = await fetch("/api/auth/status", { credentials: "same-origin" });
        const authData = await authRes.json().catch(() => ({}));
        if (authData.auth_required && !authData.authenticated) {
            showAuthModal("");
            return;
        }
    } catch (_) {}
    await refreshOverview();
    connectSSE();
    refreshHealthPanel();
}

bootstrap();
