"""
个股分时成交量异动检测 & 活跃 TOP 60 放量雷达引擎（纯 Python，严格因果，零 numpy/pandas）。

支持 5 类客观分时异动规则：
1. minute_volume_spike: 单分钟成交量相对日内前序滚动中位量爆发，且单分钟成交额达到门槛（过滤微单噪音）。
2. rapid_price_volume:  3 分钟急拉或急跌伴随同步放量。
3. daily_projected_surge: 结合 A 股去 U 型日内成交进度曲线，折算全日成交量相对前 5 日均量（不含当日）倍量放大。
4. vwap_volume_cross:   放量向上突破或向下跌破当日官方 VWAP 均价线。
5. price_guard:         可选自选防守价跌破 / 目标价触达预警。
"""
from __future__ import annotations

import statistics
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from app.calendar_cn import estimate_intraday_volume_progress, now_cn



def _parse_hhmm_minutes(t_str: str) -> Optional[int]:
    """将 'HH:MM' 转为当日分钟数；格式异常返回 None。"""
    s = str(t_str or "").strip()
    if len(s) < 5 or s[2] != ":":
        return None
    try:
        hh = int(s[:2])
        mm = int(s[3:5])
        return hh * 60 + mm
    except ValueError:
        return None


def _is_contiguous_minutes(bars_slice: List[Dict[str, Any]]) -> bool:
    """校验相邻分钟 bar 严格间隔 1 分钟，防止 11:30→13:00 午休断层或缺失分钟误算 3m/VWAP。"""
    if len(bars_slice) < 2:
        return False
    prev_m = _parse_hhmm_minutes(str(bars_slice[0].get("time") or ""))
    if prev_m is None:
        return False
    for b in bars_slice[1:]:
        cur_m = _parse_hhmm_minutes(str(b.get("time") or ""))
        if cur_m is None or (cur_m - prev_m) != 1:
            return False
        prev_m = cur_m
    return True


def _is_same_trade_date(data_date: Optional[str], expected_date: str) -> bool:
    """严格核验行情日期是否与当前交易日一致；空日期或历史日期均不触发实时告警。"""
    d = str(data_date or "").strip()[:10]
    return bool(d and d == expected_date)

def compute_minute_volume_baselines(bars: List[Dict[str, Any]], window: int = 30) -> List[Optional[float]]:
    """
    严格因果计算每分钟相对前序分钟的成交量中位基线（零未来函数）：
    - 排除 09:30 开盘集合竞价首分钟，避免把开盘大单混入盘中基准或导致开盘误报；
    - 至少累计 5 根非零前序分钟量才输出有效量比。
    """
    baselines: List[Optional[float]] = []
    history: List[float] = []
    for idx, b in enumerate(bars):
        t_str = str(b.get("time") or "")
        vol = float(b.get("vol_hands") or 0.0)
        if idx == 0 or t_str == "09:30":
            baselines.append(None)
            continue
        if len(history) >= 5:
            med = float(statistics.median(history[-window:]))
            baselines.append(med if med > 0 else None)
        else:
            baselines.append(None)
        if vol > 0:
            history.append(vol)
    return baselines


def annotate_minute_series(bars: List[Dict[str, Any]], spike_ratio: float = 3.0, min_amount_wan: float = 300.0) -> List[Dict[str, Any]]:
    """为前端 1m 分时图表标注每分钟量比与异动打点（严格因果）。"""
    baselines = compute_minute_volume_baselines(bars)
    out: List[Dict[str, Any]] = []
    for idx, b in enumerate(bars):
        item = dict(b)
        vol = float(b.get("vol_hands") or 0.0)
        amt_wan = float(b.get("amount_wan") or 0.0)
        base = baselines[idx]
        ratio = round(vol / base, 2) if (base and base > 0 and vol > 0) else None
        prev_px = float(bars[idx - 1]["price"]) if idx > 0 else float(b["price"])
        bar_ret = round((float(b["price"]) / prev_px - 1.0) * 100.0, 2) if prev_px > 0 else 0.0
        anomaly = None
        if ratio is not None and ratio >= spike_ratio and amt_wan >= min_amount_wan:
            if bar_ret >= 0.15:
                anomaly = "spike_up"
            elif bar_ret <= -0.15:
                anomaly = "spike_down"
            else:
                anomaly = "spike_flat"
        item["vol_ratio_1m"] = ratio
        item["bar_ret_pct"] = bar_ret
        item["anomaly"] = anomaly
        out.append(item)
    return out


def detect_stock_anomalies(
    watch_item: Dict[str, Any],
    quote: Optional[Dict[str, Any]],
    minute_data: Optional[Dict[str, Any]],
    prev_5d_avg_shares: Optional[float],
    rules: Dict[str, Any],
    now_dt: Optional[datetime] = None,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """
    纯函数：针对单只盯盘标的执行全部规则检测，返回：
    (enriched_snapshot, triggered_events)
    """
    code = watch_item["code"]
    q = quote or {}
    m = minute_data or {}
    bars = m.get("bars") or []
    name = (q.get("name") or m.get("name") or watch_item.get("name") or code).strip()
    expected_date = (now_dt or now_cn()).strftime("%Y-%m-%d")
    quote_date = str(q.get("trade_date") or "").strip()
    minute_date = str(m.get("trade_date") or "").strip()
    trade_date = quote_date or minute_date or expected_date
    minute_is_today = _is_same_trade_date(minute_date, expected_date)
    quote_is_today = _is_same_trade_date(quote_date, expected_date) if quote_date else minute_is_today

    price = q.get("price") if q.get("price") is not None else (bars[-1]["price"] if bars else None)
    change_pct = q.get("change_pct") if q.get("change_pct") is not None else (bars[-1]["pct"] if bars else None)
    amount_yi = q.get("amount_yi")
    vol_shares = q.get("volume_shares")

    # 1) 去 U 型全日折算放量倍数（严格对照前 5 日均量，不含当日）
    prog = estimate_intraday_volume_progress(now_dt)
    projected_daily_ratio: Optional[float] = None
    if vol_shares and vol_shares > 0 and prev_5d_avg_shares and prev_5d_avg_shares > 0:
        eff_vol = vol_shares / prog["progress"] if prog["is_intraday"] else vol_shares
        projected_daily_ratio = round(eff_vol / prev_5d_avg_shares, 2)
    elif q.get("qq_vol_ratio"):
        projected_daily_ratio = round(float(q["qq_vol_ratio"]), 2)

    # 2) 计算 1m 分时量比与最新状态
    spike_thr = float(watch_item.get("minute_spike_ratio") or rules.get("minute_spike_ratio", 3.0))
    min_amt_wan = float(watch_item.get("minute_min_amount_wan") or rules.get("minute_min_amount_wan", 300.0))
    daily_thr = float(watch_item.get("daily_proj_ratio") or rules.get("daily_proj_ratio", 2.0))
    daily_min_yi = float(rules.get("daily_min_amount_yi", 1.0))

    annotated = annotate_minute_series(bars, spike_ratio=spike_thr, min_amount_wan=min_amt_wan) if bars else []
    latest_bar = annotated[-1] if annotated else None
    latest_time = (latest_bar["time"] + ":00") if (latest_bar and len(latest_bar["time"]) == 5) else (q.get("quote_time") or "")
    latest_1m_ratio = latest_bar.get("vol_ratio_1m") if latest_bar else None
    latest_1m_amt = latest_bar.get("amount_wan") if latest_bar else None
    latest_vwap = latest_bar.get("vwap") if latest_bar else None
    vwap_bias_pct = (
        round((float(price) / float(latest_vwap) - 1.0) * 100.0, 2)
        if (price and latest_vwap and latest_vwap > 0)
        else None
    )

    events: List[Dict[str, Any]] = []

    # 规则 A: 1 分钟突发放量脉冲（同时评估当前形成中 K 线与上一根刚收完 K 线，防 25s 跨分钟漏报；非当日数据跳过）
    if rules.get("minute_spike_enabled", True) and minute_is_today and annotated:
        cand_bars = [annotated[-1], annotated[-2]] if len(annotated) >= 2 else [annotated[-1]]
        for cand_bar in cand_bars:
            vr1 = cand_bar.get("vol_ratio_1m")
            amt1 = float(cand_bar.get("amount_wan") or 0.0)
            bret = float(cand_bar.get("bar_ret_pct") or 0.0)
            if vr1 is not None and vr1 >= spike_thr and amt1 >= min_amt_wan:
                if bret >= 0.15:
                    direction, dir_lbl = "up", "放量拉升"
                elif bret <= -0.15:
                    direction, dir_lbl = "down", "放量下杀"
                else:
                    direction, dir_lbl = "neutral", "放量异动"
                sev = "critical" if (vr1 >= spike_thr * 1.5 or amt1 >= min_amt_wan * 3.0) else "warn"
                bar_px = cand_bar.get("price") if cand_bar.get("price") is not None else price
                bar_vwap = cand_bar.get("vwap")
                bar_bias = (
                    round((float(bar_px) / float(bar_vwap) - 1.0) * 100.0, 2)
                    if (bar_px and bar_vwap and bar_vwap > 0)
                    else vwap_bias_pct
                )
                bar_time = (cand_bar["time"] + ":00") if len(str(cand_bar.get("time") or "")) == 5 else latest_time
                chg_txt = f"{float(change_pct):+.2f}%" if change_pct is not None else "--"
                px_txt = f"{bar_px}" if bar_px is not None else "--"
                events.append({
                    "event_key": f"stock:{code}:minute_volume_spike:{direction}",
                    "trade_date": minute_date,
                    "event_time": bar_time,
                    "scope": "stock",
                    "symbol": code,
                    "name": name,
                    "rule_type": "minute_volume_spike",
                    "direction": direction,
                    "severity": sev,
                    "title": f"{name}({code}) 1m {dir_lbl} {vr1:.2f}x",
                    "summary": (
                        f"{cand_bar['time']} 单分钟量比 {vr1:.2f}x（对照前序中位量），单分钟成交 {amt1:.0f} 万，"
                        f"1m 变动 {bret:+.2f}%，现价 {px_txt}（日内 {chg_txt}），"
                        f"均价线乖离 {bar_bias:+.2f}%" if bar_bias is not None else
                        f"{cand_bar['time']} 单分钟量比 {vr1:.2f}x，单分钟成交 {amt1:.0f} 万，1m 变动 {bret:+.2f}%"
                    ),
                    "price": bar_px,
                    "change_pct": change_pct,
                    "vol_ratio": vr1,
                    "amount_wan": amt1,
                    "metrics": {
                        "minute_time": cand_bar["time"],
                        "vol_ratio_1m": vr1,
                        "amount_wan_1m": amt1,
                        "bar_ret_pct": bret,
                        "vwap": bar_vwap,
                        "vwap_bias_pct": bar_bias,
                    },
                })
                break

    # 规则 B: 3 分钟急拉 / 急跌伴随放量（同时评估最新与上一已完成窗口，且严格校验 4 根 K 线分钟连续防午休断层）
    if rules.get("rapid_move_enabled", True) and minute_is_today and len(annotated) >= 4:
        rapid_pct_thr = float(rules.get("rapid_move_pct", 1.50))
        rapid_vol_thr = float(rules.get("rapid_move_vol_ratio", 1.80))
        cand_windows = [annotated[-4:]]
        if len(annotated) >= 5:
            cand_windows.append(annotated[-5:-1])
        for w4 in cand_windows:
            if not _is_contiguous_minutes(w4):
                continue
            ref_px = float(w4[0]["price"])
            win3 = w4[1:]
            cur_px = float(win3[-1]["price"])
            move_3m = round((cur_px / ref_px - 1.0) * 100.0, 2) if ref_px > 0 else 0.0
            vrs = [float(x["vol_ratio_1m"]) for x in win3 if x.get("vol_ratio_1m") is not None]
            avg_vr3 = round(statistics.fmean(vrs), 2) if vrs else None
            amt_3m = round(sum(float(x.get("amount_wan") or 0.0) for x in win3), 1)
            if avg_vr3 is not None and abs(move_3m) >= rapid_pct_thr and avg_vr3 >= rapid_vol_thr and amt_3m >= min_amt_wan:
                direction = "up" if move_3m > 0 else "down"
                dir_lbl = "3m 急拉带量" if direction == "up" else "3m 急跌放量"
                sev = "critical" if abs(move_3m) >= rapid_pct_thr * 1.5 else "warn"
                w_time = (win3[-1]["time"] + ":00") if len(str(win3[-1].get("time") or "")) == 5 else latest_time
                events.append({
                    "event_key": f"stock:{code}:rapid_price_volume:{direction}",
                    "trade_date": minute_date,
                    "event_time": w_time,
                    "scope": "stock",
                    "symbol": code,
                    "name": name,
                    "rule_type": "rapid_price_volume",
                    "direction": direction,
                    "severity": sev,
                    "title": f"{name}({code}) {dir_lbl} {move_3m:+.2f}%",
                    "summary": (
                        f"{win3[0]['time']}–{win3[-1]['time']} 3 分钟波动 {move_3m:+.2f}%，"
                        f"均量比 {avg_vr3:.2f}x，3m 累计成交 {amt_3m:.0f} 万，现价 {cur_px}"
                    ),
                    "price": cur_px,
                    "change_pct": change_pct,
                    "vol_ratio": avg_vr3,
                    "amount_wan": amt_3m,
                    "metrics": {
                        "move_3m_pct": move_3m,
                        "avg_vol_ratio_3m": avg_vr3,
                        "amount_wan_3m": amt_3m,
                    },
                })
                break

    # 规则 C: 放量穿越 VWAP 均价线（同时检查最新与上一已收对，且要求相邻 1 分钟连续）
    if rules.get("vwap_cross_enabled", True) and minute_is_today and len(annotated) >= 2:
        vwap_vol_thr = float(rules.get("vwap_cross_vol_ratio", 2.0))
        cand_pairs = [(annotated[-2], annotated[-1])]
        if len(annotated) >= 3:
            cand_pairs.append((annotated[-3], annotated[-2]))
        for prev_b, cur_b in cand_pairs:
            if not _is_contiguous_minutes([prev_b, cur_b]):
                continue
            vr1 = cur_b.get("vol_ratio_1m")
            amt1 = float(cur_b.get("amount_wan") or 0.0)
            if vr1 is not None and vr1 >= vwap_vol_thr and amt1 >= min_amt_wan:
                cross_up = prev_b["price"] < prev_b["vwap"] and cur_b["price"] >= cur_b["vwap"] * 1.001
                cross_dn = prev_b["price"] > prev_b["vwap"] and cur_b["price"] <= cur_b["vwap"] * 0.999
                if cross_up or cross_dn:
                    direction = "up" if cross_up else "down"
                    dir_lbl = "放量站上均价线" if cross_up else "放量跌破均价线"
                    c_time = (cur_b["time"] + ":00") if len(str(cur_b.get("time") or "")) == 5 else latest_time
                    events.append({
                        "event_key": f"stock:{code}:vwap_volume_cross:{direction}",
                        "trade_date": minute_date,
                        "event_time": c_time,
                        "scope": "stock",
                        "symbol": code,
                        "name": name,
                        "rule_type": "vwap_volume_cross",
                        "direction": direction,
                        "severity": "info" if vr1 < vwap_vol_thr * 1.5 else "warn",
                        "title": f"{name}({code}) {dir_lbl} ({vr1:.2f}x)",
                        "summary": (
                            f"{cur_b['time']} 现价 {cur_b['price']} 穿越当日均价线 {cur_b['vwap']}，"
                            f"同步 1m 量比 {vr1:.2f}x，单分钟成交 {amt1:.0f} 万"
                        ),
                        "price": cur_b["price"],
                        "change_pct": change_pct,
                        "vol_ratio": vr1,
                        "amount_wan": amt1,
                        "metrics": {"vwap": cur_b["vwap"], "vol_ratio_1m": vr1},
                    })
                    break

    # 规则 D: 去 U 型全日折算倍量放量（排除开盘前 5 分钟不稳定期；非当日行情跳过；按交易日+整数倍阶梯去重）
    if (
        rules.get("daily_surge_enabled", True)
        and quote_is_today
        and projected_daily_ratio is not None
        and not prog["early_warning"]
        and projected_daily_ratio >= daily_thr
        and (amount_yi is None or amount_yi >= daily_min_yi)
    ):
        chg_v = float(change_pct or 0.0)
        direction = "up" if chg_v >= 0.5 else ("down" if chg_v <= -0.5 else "neutral")
        sev = "critical" if projected_daily_ratio >= daily_thr * 1.5 else "warn"
        tier = int(min(10, max(1, projected_daily_ratio)))
        mode_txt = f"去U折算(进度{int(prog['progress'] * 100)}%)" if prog["is_intraday"] else "收盘实量"
        events.append({
            "event_key": f"stock:{code}:daily_projected_surge:{trade_date}:t{tier}",
            "_dedup_tier_prefix": f"stock:{code}:daily_projected_surge:{trade_date}:t",
            "_dedup_tier": tier,
            "_dedup_cooldown_minutes": 1200,
            "trade_date": trade_date,
            "event_time": latest_time,
            "scope": "stock",
            "symbol": code,
            "name": name,
            "rule_type": "daily_projected_surge",
            "direction": direction,
            "severity": sev,
            "title": f"{name}({code}) 日内累积折算放量 {projected_daily_ratio:.2f}x",
            "summary": (
                f"{mode_txt} 相对前5日均量达 {projected_daily_ratio:.2f}x（当天仅在创新高阶梯 {tier}x+ 时提示，非单分钟异动），"
                f"当前成交额 {amount_yi:.2f} 亿，涨跌幅 {chg_v:+.2f}%"
                if amount_yi is not None else
                f"{mode_txt} 相对前5日均量达 {projected_daily_ratio:.2f}x（当天仅在创新高阶梯 {tier}x+ 时提示，非单分钟异动），涨跌幅 {chg_v:+.2f}%"
            ),
            "price": price,
            "change_pct": change_pct,
            "vol_ratio": projected_daily_ratio,
            "amount_wan": q.get("amount_wan"),
            "metrics": {
                "projected_daily_ratio": projected_daily_ratio,
                "intraday_progress": prog["progress"],
                "amount_yi": amount_yi,
                "tier": tier,
            },
        })

    # 规则 E: 可选自选防守价 / 目标价触线提醒
    def_p = watch_item.get("defense_price")
    tgt_p = watch_item.get("target_price")
    price_alert = "normal"
    if quote_is_today and price is not None and price > 0:
        if def_p and price < float(def_p):
            price_alert = "broken_defense"
            events.append({
                "event_key": f"stock:{code}:price_guard:broken_defense",
                "trade_date": trade_date,
                "event_time": latest_time,
                "scope": "stock",
                "symbol": code,
                "name": name,
                "rule_type": "price_guard",
                "direction": "down",
                "severity": "critical",
                "title": f"{name}({code}) 跌破防守价 {def_p}",
                "summary": f"现价 {price} 已跌破预设防守价 {def_p}（日内 {float(change_pct or 0.0):+.2f}%）",
                "price": price,
                "change_pct": change_pct,
                "vol_ratio": projected_daily_ratio,
                "amount_wan": q.get("amount_wan"),
                "metrics": {"defense_price": def_p},
            })
        elif tgt_p and price >= float(tgt_p):
            price_alert = "hit_target"
            events.append({
                "event_key": f"stock:{code}:price_guard:hit_target",
                "trade_date": trade_date,
                "event_time": latest_time,
                "scope": "stock",
                "symbol": code,
                "name": name,
                "rule_type": "price_guard",
                "direction": "up",
                "severity": "warn",
                "title": f"{name}({code}) 触及目标价 {tgt_p}",
                "summary": f"现价 {price} 已触及预设目标价 {tgt_p}（日内 {float(change_pct or 0.0):+.2f}%）",
                "price": price,
                "change_pct": change_pct,
                "vol_ratio": projected_daily_ratio,
                "amount_wan": q.get("amount_wan"),
                "metrics": {"target_price": tgt_p},
            })

    spike_count_today = sum(1 for x in annotated if x.get("anomaly") is not None)
    snapshot = {
        **watch_item,
        "name": name,
        "price": price,
        "prev_close": q.get("prev_close") or m.get("prev_close"),
        "change_pct": change_pct,
        "amount_yi": amount_yi,
        "turnover": q.get("turnover"),
        "projected_daily_ratio": projected_daily_ratio,
        "latest_1m_ratio": latest_1m_ratio,
        "latest_1m_amount_wan": latest_1m_amt,
        "vwap": latest_vwap,
        "vwap_bias_pct": vwap_bias_pct,
        "spike_count_today": spike_count_today,
        "price_alert": price_alert,
        "quote_time": latest_time,
        "trade_date": trade_date,
        "active_alerts": [e["rule_type"] for e in events],
        "has_anomaly": bool(events),
    }
    return snapshot, events


def evaluate_active_radar(
    active_quotes: List[Dict[str, Any]],
    rules: Dict[str, Any],
    now_dt: Optional[datetime] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    轻量级活跃 TOP 60 放量雷达：
    利用腾讯批量快照自带量比 (qq_vol_ratio) 与成交额/换手率/振幅进行零额外请求速扫。
    """
    min_ratio = float(rules.get("radar_min_ratio", 2.20))
    min_amt_yi = float(rules.get("radar_min_amount_yi", 3.0))
    prog = estimate_intraday_volume_progress(now_dt)
    items: List[Dict[str, Any]] = []
    events: List[Dict[str, Any]] = []

    for q in active_quotes:
        vr = q.get("qq_vol_ratio")
        amt_yi = float(q.get("amount_yi") or 0.0)
        chg = float(q.get("change_pct") or 0.0)
        open_p = float(q.get("open") or 0.0)
        high_p = float(q.get("high") or 0.0)
        low_p = float(q.get("low") or 0.0)
        prev_c = float(q.get("prev_close") or 0.0)
        amp = round((high_p - low_p) / prev_c * 100.0, 2) if prev_c > 0 else 0.0

        is_hit = bool(vr is not None and vr >= min_ratio and amt_yi >= min_amt_yi)
        if chg >= 1.5 and is_hit:
            tag, tone = "累计高量强", "up"
        elif chg <= -1.5 and is_hit:
            tag, tone = "累计高量弱", "down"
        elif is_hit:
            tag, tone = "累计高量分歧", "warn"
        else:
            tag, tone = "常规活跃", "neutral"

        row = {
            "code": q["code"],
            "name": q["name"],
            "price": q["price"],
            "change_pct": chg,
            "vol_ratio": vr,
            "amount_yi": amt_yi,
            "turnover": q.get("turnover"),
            "amplitude_pct": amp,
            "float_cap_yi": q.get("float_cap_yi"),
            "tag": tag,
            "tone": tone,
            "is_hit": is_hit,
            "trade_date": q.get("trade_date"),
            "quote_time": q.get("quote_time"),
        }
        items.append(row)

        if rules.get("radar_enabled", True) and is_hit and not prog["early_warning"] and vr is not None and vr >= min_ratio * 1.25:
            direction = "up" if chg >= 1.0 else ("down" if chg <= -1.0 else "neutral")
            events.append({
                "event_key": f"radar:{q['code']}:radar_volume_surge:{direction}",
                "trade_date": q.get("trade_date") or (now_dt or now_cn()).strftime("%Y-%m-%d"),
                "event_time": q.get("quote_time") or "",
                "scope": "radar",
                "symbol": q["code"],
                "name": q["name"],
                "rule_type": "radar_volume_surge",
                "direction": direction,
                "severity": "warn",
                "title": f"[活跃雷达] {q['name']}({q['code']}) {tag} {vr:.2f}x",
                "summary": f"全市场活跃前列累计量比 {vr:.2f}x，成交 {amt_yi:.2f} 亿，日内涨跌 {chg:+.2f}%，振幅 {amp:.2f}%",
                "price": q["price"],
                "change_pct": chg,
                "vol_ratio": vr,
                "amount_wan": q.get("amount_wan"),
                "metrics": {
                    "daily_cum_vol_ratio": vr,
                    "amount_yi": amt_yi,
                    "turnover": q.get("turnover"),
                    "amplitude_pct": amp,
                },
            })

    items.sort(key=lambda x: (1 if x["is_hit"] else 0, float(x["vol_ratio"] or 0.0), float(x["amount_yi"] or 0.0)), reverse=True)
    events.sort(key=lambda e: float(e.get("vol_ratio") or 0.0), reverse=True)
    return items, events


def confirm_radar_recent_activity(
    candidate_event: Dict[str, Any],
    minute_data: Optional[Dict[str, Any]],
    rules: Dict[str, Any],
    now_dt: Optional[datetime] = None,
) -> Optional[Dict[str, Any]]:
    """
    活跃雷达二次实量确认（根除“早盘冲高、盘中缩量横盘/回落却反复报放量进攻”的假警报）：
    腾讯批量快照的 qq_vol_ratio 是「开盘至今累计量比」，必须再核验最近 1~3 分钟真实分时量价：
    - 严格核验分时 trade_date 为当日；
    - 条件 A（当前/上一根 1m 放量异动）：1m 量比 >= max(2.0, minute_spike_ratio * 0.75)、
      成交额 >= minute_min_amount_wan 且单根涨跌 >= 0.15%；
    - 条件 B（近 3m 连续分钟急拉/急跌带量）：严格连续 4 根 1m K 线，3m 涨跌 >= max(0.8%, rapid_move_pct * 0.6)、
      3m 均量比 >= 1.6x 且 3m 累计成交额 >= minute_min_amount_wan。
    满足任一条件才返回校准了实时方向与实时文案的告警；否则返回 None 静默过滤。
    """
    m = minute_data or {}
    bars = m.get("bars") or []
    if len(bars) < 2:
        return None

    expected_date = (now_dt.strftime("%Y-%m-%d") if now_dt is not None else str(candidate_event.get("trade_date") or "").strip()[:10])
    m_date = str(m.get("trade_date") or "").strip()[:10]
    if expected_date and not _is_same_trade_date(m_date, expected_date):
        return None

    spike_thr = float(rules.get("minute_spike_ratio", 3.0))
    confirm_1m_vr = max(2.0, round(spike_thr * 0.75, 2))
    min_amt_wan = float(rules.get("minute_min_amount_wan", 300.0))
    rapid_pct_thr = max(0.8, round(float(rules.get("rapid_move_pct", 1.5)) * 0.6, 2))

    annotated = annotate_minute_series(bars, spike_ratio=confirm_1m_vr, min_amount_wan=min_amt_wan)
    latest = annotated[-1]

    # 条件 A：检查最新与上一已收 1m K 线
    cond_1m = False
    vr1 = latest.get("vol_ratio_1m")
    amt1 = float(latest.get("amount_wan") or 0.0)
    bret = float(latest.get("bar_ret_pct") or 0.0)
    for cand_b in ([annotated[-1], annotated[-2]] if len(annotated) >= 2 else [annotated[-1]]):
        c_vr = cand_b.get("vol_ratio_1m")
        c_amt = float(cand_b.get("amount_wan") or 0.0)
        c_ret = float(cand_b.get("bar_ret_pct") or 0.0)
        if c_vr is not None and c_vr >= confirm_1m_vr and c_amt >= min_amt_wan and abs(c_ret) >= 0.15:
            cond_1m = True
            latest = cand_b
            vr1, amt1, bret = c_vr, c_amt, c_ret
            break

    # 条件 B：检查最新与上一已完成 3m 连续窗口（防午休断层）
    cond_3m = False
    move_3m: Optional[float] = None
    avg_vr3: Optional[float] = None
    amt_3m = 0.0
    if len(annotated) >= 4:
        cand_wins = [annotated[-4:]]
        if len(annotated) >= 5:
            cand_wins.append(annotated[-5:-1])
        for w4 in cand_wins:
            if not _is_contiguous_minutes(w4):
                continue
            ref_px = float(w4[0]["price"])
            win3 = w4[1:]
            cur_px = float(win3[-1]["price"])
            m3 = round((cur_px / ref_px - 1.0) * 100.0, 2) if ref_px > 0 else None
            vrs = [float(x["vol_ratio_1m"]) for x in win3 if x.get("vol_ratio_1m") is not None]
            avr3 = round(statistics.fmean(vrs), 2) if vrs else None
            a3 = round(sum(float(x.get("amount_wan") or 0.0) for x in win3), 1)
            if (
                m3 is not None
                and abs(m3) >= rapid_pct_thr
                and avr3 is not None
                and avr3 >= 1.6
                and a3 >= min_amt_wan
            ):
                cond_3m = True
                move_3m, avg_vr3, amt_3m = m3, avr3, a3
                if not cond_1m:
                    latest = win3[-1]
                break

    if not cond_1m and not cond_3m:
        return None

    # 方向严格以最近 1~3 分钟真实波动为准，不再被早盘累计涨跌幅误导
    if cond_1m:
        direction = "up" if bret > 0 else "down"
        trigger_vr = float(vr1)  # type: ignore[arg-type]
        trigger_amt_wan = amt1
        mode_lbl = "1m 放量拉升" if direction == "up" else "1m 放量下杀"
        realtime_desc = f"{latest['time']} 最新 1m 量比 {trigger_vr:.2f}x / 成交 {amt1:.0f} 万 / 1m 变动 {bret:+.2f}%"
    else:
        direction = "up" if (move_3m or 0.0) > 0 else "down"
        trigger_vr = float(avg_vr3 or 0.0)
        trigger_amt_wan = amt_3m
        mode_lbl = "3m 急拉带量" if direction == "up" else "3m 急跌放量"
        realtime_desc = f"近 3m 波动 {move_3m:+.2f}% / 均量比 {trigger_vr:.2f}x / 成交 {amt_3m:.0f} 万"

    base_metrics = dict(candidate_event.get("metrics") or {})
    cum_vr = base_metrics.get("daily_cum_vol_ratio", candidate_event.get("vol_ratio"))
    day_chg = candidate_event.get("change_pct")
    day_chg_txt = f"{float(day_chg):+.2f}%" if day_chg is not None else "--"
    amt_yi = base_metrics.get("amount_yi")
    amt_yi_txt = f"{float(amt_yi):.2f} 亿" if amt_yi is not None else "--"
    vwap = latest.get("vwap")
    px = latest.get("price") or candidate_event.get("price")
    bias_txt = ""
    if px and vwap and float(vwap) > 0:
        bias_txt = f"，均价线乖离 {(float(px) / float(vwap) - 1.0) * 100.0:+.2f}%"

    severity = "critical" if (trigger_vr >= confirm_1m_vr * 1.5 or (move_3m is not None and abs(move_3m) >= rapid_pct_thr * 1.8)) else "warn"
    latest_time = f"{latest['time']}:00" if len(str(latest.get("time") or "")) == 5 else str(candidate_event.get("event_time") or "")
    code = candidate_event["symbol"]
    name = candidate_event["name"]

    confirmed = dict(candidate_event)
    confirmed.update({
        "event_key": f"radar:{code}:radar_volume_surge:{direction}",
        "event_time": latest_time,
        "direction": direction,
        "severity": severity,
        "price": px,
        "vol_ratio": round(trigger_vr, 2),
        "amount_wan": round(trigger_amt_wan, 1),
        "title": f"[活跃雷达] {name}({code}) {mode_lbl} {trigger_vr:.2f}x",
        "summary": (
            f"{realtime_desc}{bias_txt}｜"
            f"背景：日内累计量比 {cum_vr}x / 成交 {amt_yi_txt} / 日内 {day_chg_txt}"
        ),
        "metrics": {
            **base_metrics,
            "confirmed_mode": "1m_spike" if cond_1m else "3m_rapid",
            "minute_time": latest.get("time"),
            "vol_ratio_1m": vr1,
            "bar_ret_pct": bret,
            "move_3m_pct": move_3m,
            "avg_vol_ratio_3m": avg_vr3,
            "amount_wan_trigger": round(trigger_amt_wan, 1),
        },
    })
    return confirmed
