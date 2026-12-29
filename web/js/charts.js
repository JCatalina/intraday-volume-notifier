/**
 * 零外部依赖 HiDPI Canvas 交互式双栏分时图：
 * 1. drawPulseChart:  五指数 5m 分时折线 + 去 U 型同时段量比柱（1.15x 参考线 + 悬停十字准星）
 * 2. drawMinuteChart: 个股 1m 分时折线 + 官方 VWAP 均价线 + 单分钟成交量柱与异动三角打点
 */

const COLORS = {
    grid: "#eef2f6",
    axis: "#cbd5e1",
    text: "#64748b",
    price: "#0f4c81",
    priceFill: "rgba(15, 76, 129, 0.08)",
    vwap: "#d97706",
    prevClose: "#94a3b8",
    expandUp: "#d92d20",
    flatUp: "#fca5a5",
    expandDown: "#047857",
    flatDown: "#86efac",
    flat: "#94a3b8",
    threshold: "#d97706",
    crosshair: "#475569",
};

function setupHiDPI(canvas) {
    const rect = canvas.getBoundingClientRect();
    const width = Math.max(260, Math.floor(rect.width || 600));
    const height = Math.max(200, Math.floor(rect.height || 310));
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    if (canvas.width !== Math.floor(width * dpr) || canvas.height !== Math.floor(height * dpr)) {
        canvas.width = Math.floor(width * dpr);
        canvas.height = Math.floor(height * dpr);
    }
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    return { ctx, width, height };
}

function drawEmpty(canvas, message) {
    const { ctx, width, height } = setupHiDPI(canvas);
    ctx.clearRect(0, 0, width, height);
    ctx.fillStyle = "#64748b";
    ctx.font = "13px -apple-system, BlinkMacSystemFont, 'PingFang SC', sans-serif";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(message || "暂无分时数据", width / 2, height / 2);
}

/**
 * 渲染指数 5m 去 U 量价脉搏双栏图（支持悬停交互）
 */
export function renderPulseChart(canvas, item, onHoverBar) {
    if (!canvas) return;
    const bars = item && Array.isArray(item.bars) ? item.bars : [];
    if (!bars.length) {
        drawEmpty(canvas, "暂无该指数 5 分钟分时数据");
        canvas._chartState = null;
        return;
    }

    const pad = { left: 52, right: 16, top: 14, bottom: 24, gap: 22 };
    const prevClose = Number(item.prev_close || bars[0].open || bars[0].close);
    const ratioCap = Number(item.ratio_cap || 3.5);
    const expandThr = Number(item.expand_threshold || 1.15);

    const draw = (hoverIdx = -1) => {
        const { ctx, width, height } = setupHiDPI(canvas);
        ctx.clearRect(0, 0, width, height);

        const plotW = width - pad.left - pad.right;
        const innerH = height - pad.top - pad.bottom - pad.gap;
        const topH = Math.floor(innerH * 0.56);
        const botTop = pad.top + topH + pad.gap;
        const botH = innerH - topH;

        const closes = bars.map((b) => Number(b.close));
        const minP = Math.min(prevClose, ...closes);
        const maxP = Math.max(prevClose, ...closes);
        const pSpan = Math.max(maxP - minP, prevClose * 0.004, 0.01);
        const pLo = minP - pSpan * 0.1;
        const pHi = maxP + pSpan * 0.1;

        const n = bars.length;
        const step = plotW / Math.max(n, 1);
        const xOf = (i) => pad.left + (i + 0.5) * step;
        const yPrice = (p) => pad.top + ((pHi - p) / (pHi - pLo)) * topH;
        const yRatio = (r) => botTop + botH - (Math.min(Math.max(r, 0), ratioCap) / ratioCap) * botH;

        // 背景网格
        ctx.strokeStyle = COLORS.grid;
        ctx.lineWidth = 1;
        for (let k = 0; k <= 3; k++) {
            const y = pad.top + (topH * k) / 3;
            ctx.beginPath();
            ctx.moveTo(pad.left, y);
            ctx.lineTo(width - pad.right, y);
            ctx.stroke();

            const pv = pHi - ((pHi - pLo) * k) / 3;
            ctx.fillStyle = COLORS.text;
            ctx.font = "10.5px ui-monospace, Menlo, Consolas, monospace";
            ctx.textAlign = "right";
            ctx.textBaseline = "middle";
            ctx.fillText(pv.toFixed(1), pad.left - 6, y);
        }

        // 昨收虚线
        const yPrev = yPrice(prevClose);
        ctx.save();
        ctx.setLineDash([4, 4]);
        ctx.strokeStyle = COLORS.prevClose;
        ctx.beginPath();
        ctx.moveTo(pad.left, yPrev);
        ctx.lineTo(width - pad.right, yPrev);
        ctx.stroke();
        ctx.restore();

        // 价格折线与浅填充
        ctx.beginPath();
        bars.forEach((b, i) => {
            const x = xOf(i);
            const y = yPrice(Number(b.close));
            if (i === 0) ctx.moveTo(x, y);
            else ctx.lineTo(x, y);
        });
        ctx.strokeStyle = COLORS.price;
        ctx.lineWidth = 2;
        ctx.stroke();

        ctx.lineTo(xOf(n - 1), pad.top + topH);
        ctx.lineTo(xOf(0), pad.top + topH);
        ctx.closePath();
        ctx.fillStyle = COLORS.priceFill;
        ctx.fill();

        // 下栏量比柱与 1.15x 虚线
        ctx.strokeStyle = COLORS.axis;
        ctx.beginPath();
        ctx.moveTo(pad.left, botTop + botH);
        ctx.lineTo(width - pad.right, botTop + botH);
        ctx.stroke();

        const yThr = yRatio(expandThr);
        ctx.save();
        ctx.setLineDash([4, 3]);
        ctx.strokeStyle = COLORS.threshold;
        ctx.beginPath();
        ctx.moveTo(pad.left, yThr);
        ctx.lineTo(width - pad.right, yThr);
        ctx.stroke();
        ctx.restore();

        ctx.fillStyle = COLORS.threshold;
        ctx.font = "10px ui-monospace, Menlo, Consolas, monospace";
        ctx.textAlign = "right";
        ctx.textBaseline = "middle";
        ctx.fillText(`${expandThr}x`, pad.left - 6, yThr);
        ctx.fillStyle = COLORS.text;
        ctx.fillText(`${ratioCap}x`, pad.left - 6, botTop + 4);
        ctx.fillText("0x", pad.left - 6, botTop + botH);

        const barW = Math.max(2, Math.min(12, step * 0.68));
        bars.forEach((b, i) => {
            const r = b.display_ratio;
            if (r == null) return;
            const x = xOf(i) - barW / 2;
            const y = yRatio(Number(r));
            const h = Math.max(1.5, botTop + botH - y);
            const colorMap = {
                expand_up: COLORS.expandUp,
                flat_up: COLORS.flatUp,
                expand_down: COLORS.expandDown,
                flat_down: COLORS.flatDown,
                flat: COLORS.flat,
            };
            ctx.fillStyle = colorMap[b.style] || COLORS.flat;
            ctx.fillRect(x, y, barW, h);
        });

        // X 轴时间刻度
        const labelStep = Math.max(1, Math.ceil(n / 8));
        ctx.fillStyle = COLORS.text;
        ctx.font = "10.5px ui-monospace, Menlo, Consolas, monospace";
        ctx.textAlign = "center";
        ctx.textBaseline = "top";
        for (let i = 0; i < n; i += labelStep) {
            if (n > 1 && i > 0 && i >= n - Math.max(1, Math.ceil(labelStep * 0.6))) continue;
            ctx.fillText(bars[i].time, xOf(i), botTop + botH + 6);
        }
        if (n > 1) {
            ctx.fillText(bars[n - 1].time, xOf(n - 1), botTop + botH + 6);
        }

        // 悬停十字准星
        if (hoverIdx >= 0 && hoverIdx < n) {
            const hx = xOf(hoverIdx);
            const hy = yPrice(Number(bars[hoverIdx].close));
            ctx.save();
            ctx.setLineDash([3, 3]);
            ctx.strokeStyle = COLORS.crosshair;
            ctx.lineWidth = 1;
            ctx.beginPath();
            ctx.moveTo(hx, pad.top);
            ctx.lineTo(hx, botTop + botH);
            ctx.stroke();
            ctx.restore();

            ctx.beginPath();
            ctx.arc(hx, hy, 4, 0, Math.PI * 2);
            ctx.fillStyle = COLORS.price;
            ctx.fill();
            ctx.strokeStyle = "#ffffff";
            ctx.lineWidth = 1.5;
            ctx.stroke();
        }
    };

    canvas._chartState = { draw, bars, pad, onHoverBar };
    draw(-1);

    if (!canvas._boundHover) {
        canvas._boundHover = true;
        canvas.addEventListener("mousemove", (evt) => {
            const st = canvas._chartState;
            if (!st || !st.bars.length) return;
            const rect = canvas.getBoundingClientRect();
            const mx = evt.clientX - rect.left;
            const plotW = Math.max(1, rect.width - st.pad.left - st.pad.right);
            const ratio = (mx - st.pad.left) / plotW;
            const idx = Math.max(0, Math.min(st.bars.length - 1, Math.floor(ratio * st.bars.length)));
            st.draw(idx);
            if (typeof st.onHoverBar === "function") st.onHoverBar(st.bars[idx]);
        });
        canvas.addEventListener("mouseleave", () => {
            const st = canvas._chartState;
            if (!st || !st.bars.length) return;
            st.draw(-1);
            if (typeof st.onHoverBar === "function") st.onHoverBar(st.bars[st.bars.length - 1]);
        });
    }
}

/**
 * 渲染个股 1 分钟分时 + VWAP 均价线 + 1m 异动量柱图
 */
export function renderMinuteChart(canvas, payload, onHoverBar) {
    if (!canvas) return;
    const bars = payload && Array.isArray(payload.bars) ? payload.bars : [];
    if (!bars.length) {
        drawEmpty(canvas, "暂无该标的 1 分钟分时数据（点击任意自选股加载）");
        canvas._minuteState = null;
        return;
    }

    const pad = { left: 52, right: 16, top: 14, bottom: 24, gap: 20 };
    const prevClose = Number(payload.prev_close || bars[0].price);

    const draw = (hoverIdx = -1) => {
        const { ctx, width, height } = setupHiDPI(canvas);
        ctx.clearRect(0, 0, width, height);

        const plotW = width - pad.left - pad.right;
        const innerH = height - pad.top - pad.bottom - pad.gap;
        const topH = Math.floor(innerH * 0.6);
        const botTop = pad.top + topH + pad.gap;
        const botH = innerH - topH;

        const prices = bars.map((b) => Number(b.price));
        const vwaps = bars.map((b) => Number(b.vwap || b.price));
        const rawDef = Number(payload.defense_price);
        const rawTgt = Number(payload.target_price);
        const defensePrice = Number.isFinite(rawDef) && rawDef > 0 ? rawDef : null;
        const targetPrice = Number.isFinite(rawTgt) && rawTgt > 0 ? rawTgt : null;
        const extraDevs = [];
        // 若防守价/目标价落在昨收 ±12% 以内，自动扩展纵轴将其纳入画布视野
        if (defensePrice !== null && Math.abs(defensePrice - prevClose) <= prevClose * 0.12) {
            extraDevs.push(Math.abs(defensePrice - prevClose));
        }
        if (targetPrice !== null && Math.abs(targetPrice - prevClose) <= prevClose * 0.12) {
            extraDevs.push(Math.abs(targetPrice - prevClose));
        }
        const maxDev = Math.max(
            ...prices.map((p) => Math.abs(p - prevClose)),
            ...vwaps.map((v) => Math.abs(v - prevClose)),
            ...extraDevs,
            prevClose * 0.006,
            0.02
        );
        const pLo = prevClose - maxDev * 1.12;
        const pHi = prevClose + maxDev * 1.12;

        const maxVol = Math.max(1, ...bars.map((b) => Number(b.vol_hands || 0)));
        const n = bars.length;
        const step = plotW / Math.max(n, 1);
        const xOf = (i) => pad.left + (i + 0.5) * step;
        const yPrice = (p) => pad.top + ((pHi - p) / (pHi - pLo)) * topH;
        const yVol = (v) => botTop + botH - (Math.max(0, v) / maxVol) * botH;

        // 网格与价格刻度
        ctx.strokeStyle = COLORS.grid;
        ctx.lineWidth = 1;
        for (let k = 0; k <= 2; k++) {
            const y = pad.top + (topH * k) / 2;
            ctx.beginPath();
            ctx.moveTo(pad.left, y);
            ctx.lineTo(width - pad.right, y);
            ctx.stroke();

            const pv = pHi - ((pHi - pLo) * k) / 2;
            ctx.fillStyle = k === 0 ? COLORS.expandUp : k === 2 ? COLORS.expandDown : COLORS.text;
            ctx.font = "10.5px ui-monospace, Menlo, Consolas, monospace";
            ctx.textAlign = "right";
            ctx.textBaseline = "middle";
            ctx.fillText(pv.toFixed(2), pad.left - 6, y);
        }

        // 昨收中轴虚线
        const yPrev = yPrice(prevClose);
        ctx.save();
        ctx.setLineDash([4, 4]);
        ctx.strokeStyle = COLORS.prevClose;
        ctx.beginPath();
        ctx.moveTo(pad.left, yPrev);
        ctx.lineTo(width - pad.right, yPrev);
        ctx.stroke();
        ctx.restore();

        // 防守价与目标价水平虚线及距现价百分比标注
        const latestPrice = prices[prices.length - 1] || prevClose;
        const drawGuideLine = (level, labelPrefix, colorHex) => {
            if (level === null || !Number.isFinite(level) || level <= 0) return;
            const distPct = latestPrice > 0 ? ((level / latestPrice - 1) * 100) : 0;
            const distTxt = `${distPct >= 0 ? "+" : ""}${distPct.toFixed(1)}%`;
            const inRange = level >= pLo && level <= pHi;
            const y = inRange ? yPrice(level) : (level > pHi ? pad.top + 6 : pad.top + topH - 6);
            ctx.save();
            ctx.setLineDash(inRange ? [5, 3] : [2, 3]);
            ctx.strokeStyle = colorHex;
            ctx.lineWidth = 1.2;
            ctx.beginPath();
            ctx.moveTo(pad.left, y);
            ctx.lineTo(width - pad.right, y);
            ctx.stroke();
            ctx.setLineDash([]);
            ctx.font = "10px ui-monospace, Menlo, Consolas, monospace";
            const txt = `${labelPrefix} ${level.toFixed(2)} (${distTxt})${inRange ? "" : level > pHi ? " ↑" : " ↓"}`;
            const tw = ctx.measureText(txt).width + 8;
            const bx = width - pad.right - tw - 2;
            const by = Math.max(pad.top + 1, Math.min(pad.top + topH - 15, y - 7));
            ctx.fillStyle = "rgba(255,255,255,0.90)";
            ctx.fillRect(bx, by, tw, 14);
            ctx.fillStyle = colorHex;
            ctx.textAlign = "right";
            ctx.textBaseline = "middle";
            ctx.fillText(txt, width - pad.right - 6, by + 7);
            ctx.restore();
        };
        drawGuideLine(targetPrice, "目标", COLORS.expandUp);
        drawGuideLine(defensePrice, "防守", COLORS.expandDown);

        // VWAP 均价线
        ctx.beginPath();
        bars.forEach((b, i) => {
            const x = xOf(i);
            const y = yPrice(Number(b.vwap || b.price));
            if (i === 0) ctx.moveTo(x, y);
            else ctx.lineTo(x, y);
        });
        ctx.strokeStyle = COLORS.vwap;
        ctx.lineWidth = 1.4;
        ctx.stroke();

        // 分时价格折线
        ctx.beginPath();
        bars.forEach((b, i) => {
            const x = xOf(i);
            const y = yPrice(Number(b.price));
            if (i === 0) ctx.moveTo(x, y);
            else ctx.lineTo(x, y);
        });
        ctx.strokeStyle = COLORS.price;
        ctx.lineWidth = 1.9;
        ctx.stroke();

        // 1m 成交量柱 + 异动三角打点
        ctx.strokeStyle = COLORS.axis;
        ctx.beginPath();
        ctx.moveTo(pad.left, botTop + botH);
        ctx.lineTo(width - pad.right, botTop + botH);
        ctx.stroke();

        const barW = Math.max(1.2, Math.min(6, step * 0.72));
        bars.forEach((b, i) => {
            const x = xOf(i);
            const v = Number(b.vol_hands || 0);
            const y = yVol(v);
            const h = Math.max(1, botTop + botH - y);
            const anom = b.anomaly;
            if (anom === "spike_up") ctx.fillStyle = COLORS.expandUp;
            else if (anom === "spike_down") ctx.fillStyle = COLORS.expandDown;
            else if (anom === "spike_flat") ctx.fillStyle = COLORS.vwap;
            else ctx.fillStyle = Number(b.bar_ret_pct || 0) >= 0 ? COLORS.flatUp : COLORS.flatDown;
            ctx.fillRect(x - barW / 2, y, barW, h);

            if (anom) {
                const py = yPrice(Number(b.price));
                ctx.beginPath();
                if (anom === "spike_up") {
                    ctx.moveTo(x, py - 9);
                    ctx.lineTo(x - 4, py - 3);
                    ctx.lineTo(x + 4, py - 3);
                    ctx.fillStyle = COLORS.expandUp;
                } else if (anom === "spike_down") {
                    ctx.moveTo(x, py + 9);
                    ctx.lineTo(x - 4, py + 3);
                    ctx.lineTo(x + 4, py + 3);
                    ctx.fillStyle = COLORS.expandDown;
                } else {
                    ctx.arc(x, py, 3.2, 0, Math.PI * 2);
                    ctx.fillStyle = COLORS.vwap;
                }
                ctx.closePath();
                ctx.fill();
            }
        });

        ctx.fillStyle = COLORS.text;
        ctx.font = "10px ui-monospace, Menlo, Consolas, monospace";
        ctx.textAlign = "right";
        ctx.textBaseline = "top";
        ctx.fillText(`${Math.round(maxVol)}手`, pad.left - 6, botTop);

        // X 轴时间
        const labelStep = Math.max(1, Math.ceil(n / 6));
        ctx.textAlign = "center";
        for (let i = 0; i < n; i += labelStep) {
            if (n > 1 && i > 0 && i >= n - Math.max(1, Math.ceil(labelStep * 0.6))) continue;
            ctx.fillText(bars[i].time, xOf(i), botTop + botH + 6);
        }
        if (n > 1) ctx.fillText(bars[n - 1].time, xOf(n - 1), botTop + botH + 6);

        if (hoverIdx >= 0 && hoverIdx < n) {
            const hx = xOf(hoverIdx);
            const hy = yPrice(Number(bars[hoverIdx].price));
            ctx.save();
            ctx.setLineDash([3, 3]);
            ctx.strokeStyle = COLORS.crosshair;
            ctx.beginPath();
            ctx.moveTo(hx, pad.top);
            ctx.lineTo(hx, botTop + botH);
            ctx.stroke();
            ctx.restore();

            ctx.beginPath();
            ctx.arc(hx, hy, 4, 0, Math.PI * 2);
            ctx.fillStyle = COLORS.price;
            ctx.fill();
            ctx.strokeStyle = "#ffffff";
            ctx.lineWidth = 1.5;
            ctx.stroke();
        }
    };

    canvas._minuteState = { draw, bars, pad, onHoverBar };
    draw(-1);

    if (!canvas._boundMinuteHover) {
        canvas._boundMinuteHover = true;
        canvas.addEventListener("mousemove", (evt) => {
            const st = canvas._minuteState;
            if (!st || !st.bars.length) return;
            const rect = canvas.getBoundingClientRect();
            const mx = evt.clientX - rect.left;
            const plotW = Math.max(1, rect.width - st.pad.left - st.pad.right);
            const ratio = (mx - st.pad.left) / plotW;
            const idx = Math.max(0, Math.min(st.bars.length - 1, Math.floor(ratio * st.bars.length)));
            st.draw(idx);
            if (typeof st.onHoverBar === "function") st.onHoverBar(st.bars[idx]);
        });
        canvas.addEventListener("mouseleave", () => {
            const st = canvas._minuteState;
            if (!st || !st.bars.length) return;
            st.draw(-1);
            if (typeof st.onHoverBar === "function") st.onHoverBar(st.bars[st.bars.length - 1]);
        });
    }
}
