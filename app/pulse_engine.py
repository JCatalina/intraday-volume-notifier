"""
五指数 5 分钟去 U 型分时量价脉搏引擎（纯 Python 标准库版，零 numpy/pandas）。

核心算法：
1. 监控五大指数（上证/深成/创业板/科创50/中证1000）的 5m K 线（腾讯主源、新浪整库回退，绝不跨源混算量比）。
2. 对每个 5m 槽位（09:35..15:00 共 48 槽）取最近 3~6 个完整交易日同时段成交量中位数作为 1.0x 去 U 型基线。
3. 盘中未收盘 K 线公平折算：09:35 首根含集合竞价不放大；其余槽位 <60s 标样本过短，60~290s 按 300/elapsed 折算。
4. 自动输出六级量价结构诊断、连续同向波段切分（含单根微毛刺平滑）以及大盘量能异动通知事件。
"""
from __future__ import annotations

import statistics
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from app.calendar_cn import SH_TZ, now_cn_aware
from app.market_data import MarketDataAdapter, market_data

PULSE_INDICES: List[Dict[str, str]] = [
    {"symbol": "sh000001", "name": "上证指数", "short": "上证", "role": "大盘权重基准"},
    {"symbol": "sz399001", "name": "深证成指", "short": "深成", "role": "深市核心"},
    {"symbol": "sz399006", "name": "创业板指", "short": "创业板", "role": "高弹性成长"},
    {"symbol": "sh000688", "name": "科创50", "short": "科创50", "role": "硬科技风向"},
    {"symbol": "sh000852", "name": "中证1000", "short": "中证1000", "role": "中小盘弹性代表"},
]
PULSE_META_MAP = {x["symbol"]: x for x in PULSE_INDICES}

MIN_COMPLETE_DAY_BARS = 40
MIN_BASELINE_DAYS = 3
MAX_BASELINE_DAYS = 6
EXPAND_RATIO_THRESHOLD = 1.15
DISPLAY_RATIO_CAP = 3.5
GLITCH_MERGE_MAX_RET_PCT = 0.12
FLAT_DIR_THRESHOLD_PCT = 0.02


def _slot_prev_label(slot_hhmm: str) -> str:
    if slot_hhmm == "09:35":
        return "09:30"
    if slot_hhmm == "13:05":
        return "13:00"
    hh, mm = map(int, slot_hhmm.split(":"))
    total = hh * 60 + mm - 5
    return f"{total // 60:02d}:{total % 60:02d}"


def _classify_bar_style(direction: str, vol_ratio: Optional[float]) -> Tuple[str, str]:
    if vol_ratio is None:
        return "nodata", "量比缺失"
    if direction == "up":
        return ("expand_up", "放量拉升") if vol_ratio >= EXPAND_RATIO_THRESHOLD else ("flat_up", "平/缩量上涨")
    if direction == "down":
        return ("expand_down", "放量下杀") if vol_ratio >= EXPAND_RATIO_THRESHOLD else ("flat_down", "缩量回调")
    return "flat", "平盘整固"


def _compute_verdict(
    base_day_count: int,
    up_avg: Optional[float],
    down_avg: Optional[float],
    quality_ratio: Optional[float],
    up_count: int,
    down_count: int,
) -> Dict[str, str]:
    if base_day_count < MIN_BASELINE_DAYS or (up_avg is None and down_avg is None):
        return {
            "code": "insufficient",
            "label": "基线不足·暂不诊断",
            "tone": "neutral",
            "desc": f"完整历史基线日仅 {base_day_count} 日（需 ≥ {MIN_BASELINE_DAYS} 日），暂不输出去 U 型量能结论。",
        }
    if up_avg is not None and (down_avg is None or down_count == 0):
        return {
            "code": "unilateral_up",
            "label": "单边推进·无有效下跌",
            "tone": "bull",
            "desc": f"日内分时无有效下跌段，上涨平均同时段量比 {up_avg:.2f}x，买盘承接占主导。",
        }
    if down_avg is not None and (up_avg is None or up_count == 0):
        return {
            "code": "unilateral_down",
            "label": "单边下杀·缺乏反抽",
            "tone": "bear",
            "desc": f"日内分时缺乏有效上涨段，下跌平均同时段量比 {down_avg:.2f}x，注意抛压风险。",
        }

    assert up_avg is not None and down_avg is not None
    q = quality_ratio if quality_ratio is not None else 1.0

    if up_avg >= EXPAND_RATIO_THRESHOLD and down_avg >= EXPAND_RATIO_THRESHOLD:
        return {
            "code": "intense_divergence",
            "label": "拉砸皆放量 · 剧烈分歧",
            "tone": "warn",
            "desc": f"拉升（{up_avg:.2f}x）与下跌（{down_avg:.2f}x）均高于同时段均量，多空筹码剧烈交换。",
        }
    if up_avg >= EXPAND_RATIO_THRESHOLD and q >= 1.15 and down_avg < EXPAND_RATIO_THRESHOLD:
        return {
            "code": "healthy_rally",
            "label": "放量拉升 · 缩量回踩",
            "tone": "bull",
            "desc": f"拉升均量（{up_avg:.2f}x）显著强于回调均量（{down_avg:.2f}x），量质比 {q:.2f}x，承接健康。",
        }
    if down_avg >= EXPAND_RATIO_THRESHOLD and q <= 0.88:
        return {
            "code": "distribution_bleed",
            "label": "放量下杀 · 缩量反抽",
            "tone": "bear",
            "desc": f"下跌放量达 {down_avg:.2f}x 而反抽仅 {up_avg:.2f}x（质比 {q:.2f}x），抛压重于承接。",
        }
    if q >= 1.10:
        return {
            "code": "mild_accumulation",
            "label": "温和偏强 · 承接有序",
            "tone": "bull_mild",
            "desc": f"拉升均量（{up_avg:.2f}x）小幅优于下跌均量（{down_avg:.2f}x，质比 {q:.2f}x），抛压偏轻。",
        }
    if q <= 0.90:
        return {
            "code": "mild_weakness",
            "label": "温和偏弱 · 上攻乏力",
            "tone": "bear_mild",
            "desc": f"拉升均量（{up_avg:.2f}x）略逊于下跌均量（{down_avg:.2f}x，质比 {q:.2f}x），跟风偏谨慎。",
        }
    if max(up_avg, down_avg) < 0.95:
        return {
            "code": "shrink_consolidation",
            "label": "缩量博弈 · 平衡整固",
            "tone": "neutral",
            "desc": f"拉升（{up_avg:.2f}x）与回落（{down_avg:.2f}x）均低于近日同时段中位数，存量窄幅换手。",
        }
    return {
        "code": "volume_balance",
        "label": "量能均衡 · 多空拉锯",
        "tone": "neutral",
        "desc": f"拉升均量 {up_avg:.2f}x 与下跌均量 {down_avg:.2f}x 基本匹配（质比 {q:.2f}x），等待方向确认。",
    }


def _segment_bars(bars: List[Dict[str, Any]], prev_close: float) -> List[Dict[str, Any]]:
    if not bars:
        return []
    raw_signs: List[str] = []
    cur_sign = "up"
    for idx, b in enumerate(bars):
        d = b["direction"]
        if d in ("up", "down"):
            cur_sign = d
        elif idx == 0:
            cur_sign = next((x["direction"] for x in bars if x["direction"] in ("up", "down")), "up")
        raw_signs.append(cur_sign)

    runs: List[List[Any]] = []
    for idx, sg in enumerate(raw_signs):
        if runs and runs[-1][2] == sg:
            runs[-1][1] = idx
        else:
            runs.append([idx, idx, sg])

    merged_runs: List[List[Any]] = []
    i = 0
    while i < len(runs):
        s_idx, e_idx, sg = runs[i]
        if (
            merged_runs
            and i + 1 < len(runs)
            and s_idx == e_idx
            and abs(bars[s_idx]["bar_ret_pct"]) < GLITCH_MERGE_MAX_RET_PCT
            and merged_runs[-1][2] == runs[i + 1][2]
        ):
            merged_runs[-1][1] = runs[i + 1][1]
            i += 2
            continue
        if merged_runs and merged_runs[-1][2] == sg:
            merged_runs[-1][1] = e_idx
        else:
            merged_runs.append([s_idx, e_idx, sg])
        i += 1

    segments: List[Dict[str, Any]] = []
    for seg_id, (s_idx, e_idx, _sg) in enumerate(merged_runs):
        slice_bars = bars[s_idx : e_idx + 1]
        ref_price = prev_close if s_idx == 0 else bars[s_idx - 1]["close"]
        end_price = slice_bars[-1]["close"]
        ret_pct = round((end_price - ref_price) / ref_price * 100.0, 2) if ref_price > 0 else 0.0
        ratios = [x["vol_ratio"] for x in slice_bars if x["vol_ratio"] is not None]
        avg_ratio = round(statistics.fmean(ratios), 2) if ratios else None
        peak_ratio = round(max(ratios), 2) if ratios else None
        start_label = _slot_prev_label(slice_bars[0]["time"])
        end_label = slice_bars[-1]["time"]
        cross_lunch = any(x["time"] <= "11:30" for x in slice_bars) and any(x["time"] >= "13:05" for x in slice_bars)
        is_up = ret_pct >= 0
        if avg_ratio is None:
            tag, tag_tone = "量比缺失", "neutral"
        elif is_up:
            tag, tag_tone = ("带量拉升", "up_expand") if avg_ratio >= EXPAND_RATIO_THRESHOLD else ("平量拉升", "up_flat")
        else:
            tag, tag_tone = ("放量下杀", "down_expand") if avg_ratio >= EXPAND_RATIO_THRESHOLD else ("平量回落", "down_flat")

        segments.append({
            "seg_id": seg_id,
            "start_idx": s_idx,
            "end_idx": e_idx,
            "start_time": start_label,
            "end_time": end_label,
            "time_range": f"{start_label}–{end_label}",
            "cross_lunch": cross_lunch,
            "direction": "up" if is_up else "down",
            "ret_pct": ret_pct,
            "avg_ratio": avg_ratio,
            "peak_ratio": peak_ratio,
            "bar_count": len(slice_bars),
            "start_price": round(ref_price, 2),
            "end_price": round(end_price, 2),
            "tag": tag,
            "tag_tone": tag_tone,
            "is_current": seg_id == len(merged_runs) - 1,
        })
    return segments


def compute_volume_pulse(
    raw_bars: List[Dict[str, Any]],
    symbol: str,
    now_sh: Optional[datetime] = None,
    source_name: str = "qq_mkline",
) -> Dict[str, Any]:
    """纯函数：对 5m K 线建立去 U 型同时段中位基线，输出逐根量比、诊断与波段。"""
    meta = PULSE_META_MAP.get(symbol, {"symbol": symbol, "name": symbol, "short": symbol, "role": ""})
    if not raw_bars:
        return {
            "symbol": symbol,
            "name": meta["name"],
            "short": meta["short"],
            "role": meta["role"],
            "status": "nodata",
            "source": source_name,
            "trade_date": None,
            "asof_time": None,
            "base_day_count": 0,
            "base_dates": [],
            "bars": [],
            "segments": [],
            "summary": {},
            "verdict": _compute_verdict(0, None, None, None, 0, 0),
        }

    by_date: Dict[str, List[Dict[str, Any]]] = {}
    for b in raw_bars:
        by_date.setdefault(b["date"], []).append(b)
    sorted_dates = sorted(by_date.keys())
    today_date = sorted_dates[-1]
    today_raw = sorted(by_date[today_date], key=lambda x: x["time"])

    complete_hist_dates = [d for d in sorted_dates[:-1] if len(by_date[d]) >= MIN_COMPLETE_DAY_BARS]
    base_dates = complete_hist_dates[-MAX_BASELINE_DAYS:]
    base_day_count = len(base_dates)

    prev_close: Optional[float] = None
    if len(sorted_dates) >= 2:
        prev_day_bars = sorted(by_date[sorted_dates[-2]], key=lambda x: x["time"])
        if prev_day_bars:
            prev_close = prev_day_bars[-1]["close"]
    if prev_close is None:
        prev_close = today_raw[0]["open"]

    slot_hist_vols: Dict[str, List[float]] = {}
    for d in base_dates:
        for b in by_date[d]:
            if b["volume"] > 0:
                slot_hist_vols.setdefault(b["time"], []).append(b["volume"])

    now_dt = now_sh or now_cn_aware()
    now_aware = now_dt if now_dt.tzinfo is not None else now_dt.replace(tzinfo=SH_TZ)
    is_live_today = now_aware.strftime("%Y-%m-%d") == today_date

    bars_out: List[Dict[str, Any]] = []
    up_ratios: List[float] = []
    down_ratios: List[float] = []
    expand_up_count = 0
    expand_down_count = 0

    for idx, b in enumerate(today_raw):
        slot_time = b["time"]
        hist_vols = slot_hist_vols.get(slot_time, [])
        base_vol: Optional[float] = float(statistics.median(hist_vols)) if len(hist_vols) >= MIN_BASELINE_DAYS else None

        effective_vol = b["volume"]
        is_forming = False
        forming_note = None
        skip_ratio_for_short_forming = False

        if is_live_today and idx == len(today_raw) - 1:
            slot_end = datetime.strptime(f"{today_date} {slot_time}", "%Y-%m-%d %H:%M").replace(tzinfo=SH_TZ)
            slot_start = slot_end - timedelta(minutes=5)
            elapsed = (now_aware - slot_start).total_seconds()
            if -30 <= elapsed < 290:
                is_forming = True
                if slot_time == "09:35":
                    skip_ratio_for_short_forming = True
                    forming_note = "开盘首根 09:35 含集合竞价量，待收槽后计算量比"
                elif elapsed < 60:
                    skip_ratio_for_short_forming = True
                    forming_note = f"当前槽刚开槽 {max(0, int(elapsed))}s（<60s 样本过短不放大）"
                else:
                    scale_factor = 300.0 / elapsed
                    effective_vol = b["volume"] * scale_factor
                    forming_note = f"盘中第 {int(elapsed)}s 已按 {scale_factor:.2f}x 折算完整 5m 量"

        if skip_ratio_for_short_forming or base_vol is None or base_vol <= 0:
            vol_ratio: Optional[float] = None
            display_ratio: Optional[float] = None
        else:
            vol_ratio = round(effective_vol / base_vol, 4)
            display_ratio = round(min(vol_ratio, DISPLAY_RATIO_CAP), 4)

        ref_close = prev_close if idx == 0 else today_raw[idx - 1]["close"]
        bar_ret_pct = round((b["close"] - ref_close) / ref_close * 100.0, 2) if ref_close > 0 else 0.0
        cum_pct = round((b["close"] - prev_close) / prev_close * 100.0, 2) if prev_close > 0 else 0.0

        if bar_ret_pct >= FLAT_DIR_THRESHOLD_PCT:
            direction = "up"
            if vol_ratio is not None:
                up_ratios.append(vol_ratio)
                if vol_ratio >= EXPAND_RATIO_THRESHOLD:
                    expand_up_count += 1
        elif bar_ret_pct <= -FLAT_DIR_THRESHOLD_PCT:
            direction = "down"
            if vol_ratio is not None:
                down_ratios.append(vol_ratio)
                if vol_ratio >= EXPAND_RATIO_THRESHOLD:
                    expand_down_count += 1
        else:
            direction = "flat"

        style_code, style_label = _classify_bar_style(direction, vol_ratio)
        bars_out.append({
            "idx": idx,
            "time": slot_time,
            "open": round(b["open"], 2),
            "close": round(b["close"], 2),
            "high": round(b["high"], 2),
            "low": round(b["low"], 2),
            "volume": round(b["volume"], 2),
            "base_vol": round(base_vol, 2) if base_vol is not None else None,
            "vol_ratio": vol_ratio,
            "display_ratio": display_ratio,
            "capped": bool(vol_ratio is not None and vol_ratio > DISPLAY_RATIO_CAP),
            "bar_ret_pct": bar_ret_pct,
            "cum_pct": cum_pct,
            "direction": direction,
            "style": style_code,
            "style_label": style_label,
            "is_forming": is_forming,
            "forming_note": forming_note,
        })

    up_avg = round(statistics.fmean(up_ratios), 2) if up_ratios else None
    down_avg = round(statistics.fmean(down_ratios), 2) if down_ratios else None
    quality_ratio = round(up_avg / down_avg, 2) if (up_avg is not None and down_avg is not None and down_avg > 0) else None
    segments = _segment_bars(bars_out, prev_close)
    verdict = _compute_verdict(base_day_count, up_avg, down_avg, quality_ratio, len(up_ratios), len(down_ratios))
    last_bar = bars_out[-1]

    return {
        "symbol": symbol,
        "name": meta["name"],
        "short": meta["short"],
        "role": meta["role"],
        "status": "ok",
        "source": source_name,
        "trade_date": today_date,
        "asof_time": last_bar["time"],
        "prev_close": round(prev_close, 2),
        "latest_price": last_bar["close"],
        "today_cum_pct": last_bar["cum_pct"],
        "base_day_count": base_day_count,
        "base_dates": base_dates,
        "ratio_cap": DISPLAY_RATIO_CAP,
        "expand_threshold": EXPAND_RATIO_THRESHOLD,
        "bars": bars_out,
        "segments": segments,
        "current_segment": segments[-1] if segments else None,
        "summary": {
            "up_avg_ratio": up_avg,
            "down_avg_ratio": down_avg,
            "quality_ratio": quality_ratio,
            "up_bar_count": len(up_ratios),
            "down_bar_count": len(down_ratios),
            "expand_up_count": expand_up_count,
            "expand_down_count": expand_down_count,
            "total_bars": len(bars_out),
        },
        "verdict": verdict,
    }


def summarize_cross_indices(indices_map: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    overview: List[Dict[str, Any]] = []
    valid_list: List[Dict[str, Any]] = []

    for meta in PULSE_INDICES:
        sym = meta["symbol"]
        item = indices_map.get(sym) or {}
        summ = item.get("summary") or {}
        verd = item.get("verdict") or {}
        entry = {
            "symbol": sym,
            "name": meta["name"],
            "short": meta["short"],
            "role": meta["role"],
            "status": item.get("status", "nodata"),
            "trade_date": item.get("trade_date"),
            "asof_time": item.get("asof_time"),
            "latest_price": item.get("latest_price"),
            "today_cum_pct": item.get("today_cum_pct"),
            "up_avg_ratio": summ.get("up_avg_ratio"),
            "down_avg_ratio": summ.get("down_avg_ratio"),
            "quality_ratio": summ.get("quality_ratio"),
            "expand_up_count": summ.get("expand_up_count", 0),
            "expand_down_count": summ.get("expand_down_count", 0),
            "verdict": verd,
        }
        overview.append(entry)
        if entry["status"] == "ok":
            valid_list.append(entry)

    if not valid_list:
        return {
            "overview": overview,
            "headline": "五指数量价数据暂不可用，请稍后刷新。",
            "lead_symbol": None,
            "weak_symbol": None,
            "healthy_count": 0,
            "bleed_count": 0,
        }

    def _rank_key(x: Dict[str, Any]) -> Tuple[int, float, float]:
        code = (x.get("verdict") or {}).get("code") or ""
        qr = x.get("quality_ratio")
        pct = x.get("today_cum_pct") if x.get("today_cum_pct") is not None else -99.0
        if code == "unilateral_up":
            return (2, 99.0, pct)
        if code == "unilateral_down":
            return (0, 0.0, pct)
        if qr is not None:
            return (1, float(qr), pct)
        return (1, -1.0, pct)

    ranked = sorted(valid_list, key=_rank_key, reverse=True)
    lead, weak = ranked[0], ranked[-1]
    healthy_count = sum(1 for x in valid_list if (x.get("verdict") or {}).get("tone") in ("bull", "bull_mild"))
    bleed_count = sum(1 for x in valid_list if (x.get("verdict") or {}).get("tone") in ("bear", "bear_mild"))
    div_count = sum(1 for x in valid_list if (x.get("verdict") or {}).get("code") == "intense_divergence")

    sh_pct = next((x["today_cum_pct"] for x in valid_list if x["symbol"] == "sh000001"), None)
    small_vals = [x["today_cum_pct"] for x in valid_list if x["symbol"] in ("sz399006", "sh000688", "sh000852") and x["today_cum_pct"] is not None]
    small_avg = statistics.fmean(small_vals) if small_vals else None
    lead_pct_s = f"{lead['today_cum_pct']:+.2f}%" if lead.get("today_cum_pct") is not None else "--"
    weak_pct_s = f"{weak['today_cum_pct']:+.2f}%" if weak.get("today_cum_pct") is not None else "--"

    if healthy_count >= 4:
        qr_s = f"{lead['quality_ratio']}x" if lead.get("quality_ratio") is not None else "单边推进"
        headline = f"五指数普适性带量上攻（{healthy_count}/5 呈量价正向结构），{lead['name']} 领跑（{qr_s}）。"
    elif bleed_count >= 4:
        headline = f"五指数普遍放量承压（{bleed_count}/5 抛压占优），观察 {lead['name']} 能否率先企稳。"
    elif div_count >= 2:
        headline = f"盘面拉砸剧烈分歧（{div_count}/5 指数多空放量对决），领涨主引擎为 {lead['name']}（{lead_pct_s}）。"
    elif sh_pct is not None and small_avg is not None and small_avg - sh_pct >= 0.8:
        headline = f"中小成长弹性占优（创指/科创/中证1000 均涨 {small_avg:+.2f}% vs 上证 {sh_pct:+.2f}%）。"
    elif sh_pct is not None and small_avg is not None and sh_pct - small_avg >= 0.6:
        headline = f"权重护盘特征明显（上证 {sh_pct:+.2f}% 强于中小成长均值 {small_avg:+.2f}%）。"
    else:
        headline = f"结构分化运行：{lead['name']}（{lead_pct_s}）量价居前，{weak['name']}（{weak_pct_s}）相对偏缓。"

    return {
        "overview": overview,
        "headline": headline,
        "lead_symbol": lead["symbol"],
        "weak_symbol": weak["symbol"],
        "healthy_count": healthy_count,
        "bleed_count": bleed_count,
    }


def extract_index_pulse_anomalies(
    pulse_payload: Dict[str, Any],
    rules: Dict[str, Any],
    expected_date: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    从五指数 5m 脉搏快照中提取达到阈值的最新分时量能异动事件（严格因果）：
    - 同时检查最新槽位与上一已收槽位（当新槽 <60s 量比为 None 或跨 5m 边界刚收完时自动回看上一已收槽）；
    - 若传入 expected_date，非当日历史数据直接跳过。
    """
    if not rules.get("index_pulse_enabled", True):
        return []
    ratio_thr = float(rules.get("index_pulse_ratio", 1.50))
    min_ret = float(rules.get("index_pulse_min_ret_pct", 0.15))
    events: List[Dict[str, Any]] = []

    indices_map = pulse_payload.get("indices") or {}
    for meta in PULSE_INDICES:
        sym = meta["symbol"]
        item = indices_map.get(sym)
        if not isinstance(item, dict) or item.get("status") != "ok":
            continue
        trade_date = str(item.get("trade_date") or "").strip()
        if expected_date and trade_date[:10] != expected_date[:10]:
            continue
        bars = item.get("bars") or []
        if not bars:
            continue
        # 检查最新槽位，若新槽不足 60s（vol_ratio=None）或未触发则回看上一已收槽位
        cand_bars = [bars[-1], bars[-2]] if len(bars) >= 2 else [bars[-1]]
        for cand in cand_bars:
            vr = cand.get("vol_ratio")
            if vr is None:
                continue
            ret = float(cand.get("bar_ret_pct") or 0.0)
            if vr >= ratio_thr and abs(ret) >= min_ret:
                direction = "up" if ret > 0 else "down"
                dir_text = "放量拉升" if direction == "up" else "放量下杀"
                severity = "critical" if (vr >= ratio_thr * 1.4 or abs(ret) >= 0.5) else "warn"
                slot_time = cand.get("time") or ""
                events.append({
                    "event_key": f"index:{sym}:index_5m_pulse:{direction}",
                    "trade_date": trade_date,
                    "event_time": f"{slot_time}:00" if len(slot_time) == 5 else slot_time,
                    "scope": "index",
                    "symbol": sym,
                    "name": meta["name"],
                    "rule_type": "index_5m_pulse",
                    "direction": direction,
                    "severity": severity,
                    "title": f"{meta['name']} 5m {dir_text} ({vr:.2f}x)",
                    "summary": (
                        f"{slot_time} 槽位 5m 量比达 {vr:.2f}x（较近 {item.get('base_day_count', 0)} 日同时段中位量），"
                        f"单根涨跌 {ret:+.2f}%，日内累计 {cand.get('cum_pct', 0.0):+.2f}%，"
                        f"结构状态：{(item.get('verdict') or {}).get('label', '')}"
                    ),
                    "price": cand.get("close"),
                    "change_pct": cand.get("cum_pct"),
                    "vol_ratio": round(float(vr), 2),
                    "amount_wan": None,
                    "metrics": {
                        "slot_time": slot_time,
                        "bar_ret_pct": ret,
                        "vol_ratio": round(float(vr), 2),
                        "base_day_count": item.get("base_day_count", 0),
                        "verdict_code": (item.get("verdict") or {}).get("code"),
                        "quality_ratio": (item.get("summary") or {}).get("quality_ratio"),
                    },
                })
                break
    return events


def extract_index_cumulative_anomalies(
    pulse_payload: Dict[str, Any],
    rules: Dict[str, Any],
    expected_date: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    提取五指数「日内累计涨跌阶梯」异动（弥补慢速阴跌/慢涨不触发单根 5m 放量的盲区）。
    采用单调递增阶梯去重元数据（_dedup_tier_prefix / _dedup_tier），确保同一交易日内
    震荡或回撤不重复轰炸，仅在跌破/突破更高阶梯时触发。
    """
    if not rules.get("index_cum_enabled", True):
        return []
    step_pct = max(0.3, float(rules.get("index_cum_step_pct", 1.00)))
    events: List[Dict[str, Any]] = []

    indices_map = pulse_payload.get("indices") or {}
    for meta in PULSE_INDICES:
        sym = meta["symbol"]
        item = indices_map.get(sym)
        if not isinstance(item, dict) or item.get("status") != "ok":
            continue
        trade_date = str(item.get("trade_date") or "").strip()
        if expected_date and trade_date[:10] != expected_date[:10]:
            continue
        bars = item.get("bars") or []
        if not bars:
            continue
        latest = bars[-1]
        cum_pct = latest.get("cum_pct")
        if cum_pct is None:
            continue
        cum_f = float(cum_pct)
        if abs(cum_f) + 1e-9 < step_pct:
            continue

        tier = min(10, int((abs(cum_f) + 1e-9) // step_pct))
        if tier < 1:
            continue
        direction = "up" if cum_f > 0 else "down"
        dir_lbl = "日内累计涨超" if direction == "up" else "日内累计跌破"
        threshold_val = round(tier * step_pct * (1.0 if direction == "up" else -1.0), 2)
        severity = "critical" if tier >= 2 else "warn"
        slot_time = str(latest.get("time") or "")
        prefix = f"index:{sym}:index_cum_move:{trade_date}:{direction}:t"
        vr = latest.get("vol_ratio")
        vr_txt = f"，当前 5m 量比 {float(vr):.2f}x" if vr is not None else ""
        verdict_lbl = (item.get("verdict") or {}).get("label", "")

        events.append({
            "event_key": f"{prefix}{tier}",
            "_dedup_tier_prefix": prefix,
            "_dedup_tier": tier,
            "_dedup_cooldown_minutes": 1200,
            "trade_date": trade_date,
            "event_time": f"{slot_time}:00" if len(slot_time) == 5 else slot_time,
            "scope": "index",
            "symbol": sym,
            "name": meta["name"],
            "rule_type": "index_cum_move",
            "direction": direction,
            "severity": severity,
            "title": f"{meta['name']} {dir_lbl} {cum_f:+.2f}%",
            "summary": (
                f"{slot_time} 日内累计涨跌触及 {threshold_val:+.2f}% 阶梯（当前 {cum_f:+.2f}%，最新点位 {latest.get('close')}）"
                f"{vr_txt}，结构状态：{verdict_lbl}（同方向同日仅在突破更高阶梯时再提示）"
            ),
            "price": latest.get("close"),
            "change_pct": round(cum_f, 2),
            "vol_ratio": round(float(vr), 2) if vr is not None else None,
            "amount_wan": None,
            "metrics": {
                "slot_time": slot_time,
                "cum_pct": round(cum_f, 2),
                "step_pct": step_pct,
                "threshold_pct": threshold_val,
                "tier": tier,
                "verdict_code": (item.get("verdict") or {}).get("code"),
            },
        })
    return events


class IndexPulseService:
    """五指数 5m 脉搏轻量服务（单线程顺序拉取，零线程池开销，TTL 缓存 + 陈旧兜底）。"""

    def __init__(self, adapter: Optional[MarketDataAdapter] = None) -> None:
        self.adapter = adapter or market_data
        self._lock = threading.RLock()
        self._cache: Optional[Dict[str, Any]] = None
        self._cache_ts: float = 0.0

    def get_snapshot(self, force: bool = False, now_sh: Optional[datetime] = None) -> Dict[str, Any]:
        now_dt = now_sh or now_cn_aware()
        ttl = 25.0 if (now_dt.weekday() < 5 and 925 <= now_dt.hour * 100 + now_dt.minute <= 1510) else 600.0
        with self._lock:
            if not force and self._cache is not None and (time.time() - self._cache_ts) < ttl:
                return self._cache

        t0 = time.monotonic()
        indices_map: Dict[str, Dict[str, Any]] = {}
        for meta in PULSE_INDICES:
            sym = meta["symbol"]
            bars, src = self.adapter.fetch_5m_bars(sym, datalen=360)
            indices_map[sym] = compute_volume_pulse(bars, sym, now_sh=now_dt, source_name=src)

        ok_count = sum(1 for v in indices_map.values() if v.get("status") == "ok")
        with self._lock:
            if ok_count == 0 and self._cache is not None:
                stale = dict(self._cache)
                stale["stale"] = True
                return stale

        cross = summarize_cross_indices(indices_map)
        any_ok = next((indices_map[m["symbol"]] for m in PULSE_INDICES if indices_map[m["symbol"]].get("status") == "ok"), {})
        payload = {
            "generated_at": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "trade_date": any_ok.get("trade_date"),
            "asof_time": any_ok.get("asof_time"),
            "base_day_count": any_ok.get("base_day_count", 0),
            "elapsed_sec": round(time.monotonic() - t0, 2),
            "stale": False,
            "default_symbol": "sh000001",
            "index_order": [m["symbol"] for m in PULSE_INDICES],
            "cross_summary": cross,
            "indices": indices_map,
        }
        with self._lock:
            if ok_count > 0:
                self._cache = payload
                self._cache_ts = time.time()
        return payload


pulse_service = IndexPulseService()
