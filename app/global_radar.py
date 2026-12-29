"""
外围风向与白天时段分时异动监测引擎（纯 Python 标准库，零 numpy/pandas）。

监控标的（白天 A 股交易与港韩联动时段，共 6 项）：
1. 纳指期货 (NQ=F / Sina hf_NQ)：美股科技风向，含 5m 分时量价。
2. 富时A50期货 (XIN9.FGI / Sina hf_CHA50CFD)：A 股外资先行锚，支持滚存分时折线与价格急动监测。
3. VIX 恐慌指数 (^VIX)：市场避险情绪锚（无实时成交量，仅盯价格异动拉升/回落）。
4. 离岸人民币 USD/CNH (CNY=X / Sina fx_susdcnh)：汇率风险偏好锚（反向语义：汇价走升=人民币贬值=风险偏空）。
5. 韩国 KOSPI 指数 (^KS11 / Sina b_KOSPI)：亚太半导体与外资风险偏好联动，含 5m 分时量价。
6. 恒生科技指数 (HSTECH.HK / QQ hkHSTECH)：港股科技同步风向（部分时段无量能，支持仅盯价格异动）。

双源容灾策略：
- 主源 Yahoo Finance v8 chart (5m OHLC + 时间戳 + 可用成交量)，用于分时折线图与 5m/15m 异动检测；
- 补充/回退源 新浪 (hf_NQ / hf_CHA50CFD / b_KOSPI / fx_susdcnh) + 腾讯 (hkHSTECH) 实时快照，保障国内网络或海外超时场景下依然可用。
"""
from __future__ import annotations

import logging
import math
import re
import statistics
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from app.calendar_cn import SH_TZ, now_cn_aware
from app.http_client import http_client

logger = logging.getLogger(__name__)

HEADERS_QQ = {"Referer": "https://gu.qq.com/"}
HEADERS_SINA = {"Referer": "https://finance.sina.com.cn/"}
HEADERS_YAHOO = {"Accept": "application/json"}

GLOBAL_ASSETS: List[Dict[str, Any]] = [
    {
        "key": "nq_futures",
        "name": "纳指期货",
        "short": "纳指期",
        "yahoo": "NQ=F",
        "sina": "hf_NQ",
        "qq": None,
        "role": "美股科技风向",
        "is_inverse": False,
        "expect_volume": True,
        "decimals": 2,
    },
    {
        "key": "a50",
        "name": "富时A50期货",
        "short": "富时A50",
        "yahoo": "XIN9.FGI",
        "sina": "hf_CHA50CFD",
        "qq": None,
        "role": "A股外资先行锚",
        "is_inverse": False,
        "expect_volume": False,
        "decimals": 2,
    },
    {
        "key": "vix",
        "name": "VIX恐慌指数",
        "short": "VIX",
        "yahoo": "^VIX",
        "sina": None,
        "qq": None,
        "role": "避险情绪锚",
        "is_inverse": True,
        "expect_volume": False,
        "decimals": 2,
    },
    {
        "key": "usdcnh",
        "name": "离岸人民币",
        "short": "离岸RMB",
        "yahoo": "CNY=X",
        "sina": "fx_susdcnh",
        "qq": None,
        "role": "汇率风险偏好锚",
        "is_inverse": True,
        "expect_volume": False,
        "decimals": 4,
    },
    {
        "key": "kospi",
        "name": "韩国KOSPI",
        "short": "韩国KOSPI",
        "yahoo": "^KS11",
        "sina": "b_KOSPI",
        "qq": None,
        "role": "亚太半导体联动",
        "is_inverse": False,
        "expect_volume": True,
        "decimals": 2,
    },
    {
        "key": "hstech",
        "name": "恒生科技",
        "short": "恒生科技",
        "yahoo": "HSTECH.HK",
        "sina": None,
        "qq": "hkHSTECH",
        "role": "港股科技风向",
        "is_inverse": False,
        "expect_volume": False,
        "decimals": 2,
    },
]
GLOBAL_META_MAP = {item["key"]: item for item in GLOBAL_ASSETS}


def _f(val: Any) -> Optional[float]:
    try:
        v = float(val)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def is_global_daytime_window(now_sh: Optional[datetime] = None) -> bool:
    """北京时间工作日 09:00–16:15 视为白天外围联动高频监测窗口。"""
    dt = now_sh or now_cn_aware()
    aware = dt if dt.tzinfo is not None else dt.replace(tzinfo=SH_TZ)
    if aware.weekday() >= 5:
        return False
    hhmm = aware.hour * 100 + aware.minute
    return 900 <= hhmm <= 1615


def parse_sina_hf_futures(text: str, symbol: str) -> Optional[Dict[str, Any]]:
    """解析新浪 hf_* 海外期货快照（通用支持 hf_NQ / hf_CHA50CFD）。"""
    if not text:
        return None
    m = re.search(rf'hq_str_{re.escape(symbol)}="([^"]+)"', text)
    if not m:
        return None
    parts = m.group(1).split(",")
    if len(parts) < 13:
        return None
    price = _f(parts[0])
    prev_settle = _f(parts[7])
    if price is None or price <= 0:
        return None
    pct = ((price / prev_settle - 1.0) * 100.0) if (prev_settle and prev_settle > 0) else None
    return {
        "price": round(price, 2),
        "prev_close": round(prev_settle, 2) if prev_settle else None,
        "change_pct": round(pct, 2) if pct is not None else None,
        "quote_date": parts[12].strip() if len(parts) > 12 else None,
        "quote_time": parts[6].strip() if len(parts) > 6 else None,
        "source": "sina_hf",
    }


def parse_sina_hf_nq(text: str) -> Optional[Dict[str, Any]]:
    """解析新浪 hf_NQ 纳指期货快照。"""
    return parse_sina_hf_futures(text, "hf_NQ")


def parse_sina_hf_a50(text: str) -> Optional[Dict[str, Any]]:
    """解析新浪 hf_CHA50CFD 富时中国 A50 期货快照。"""
    return parse_sina_hf_futures(text, "hf_CHA50CFD")


def parse_sina_fx_usdcnh(text: str) -> Optional[Dict[str, Any]]:
    """解析新浪 fx_susdcnh 离岸人民币（USD/CNH）实时汇率快照。"""
    if not text:
        return None
    m = re.search(r'hq_str_fx_susdcnh="([^"]+)"', text)
    if not m:
        return None
    parts = m.group(1).split(",")
    if len(parts) < 11:
        return None
    price = _f(parts[1])
    if price is None or price <= 0:
        return None
    prev_close = _f(parts[3])
    chg_pct = _f(parts[10])
    if chg_pct is None and prev_close and prev_close > 0:
        chg_pct = (price / prev_close - 1.0) * 100.0
    q_date = parts[17].strip() if len(parts) > 17 and parts[17].strip() else None
    q_time = parts[0].strip() if parts[0].strip() else None
    return {
        "price": round(price, 4),
        "prev_close": round(prev_close, 4) if prev_close else None,
        "change_pct": round(chg_pct, 2) if chg_pct is not None else None,
        "quote_date": q_date,
        "quote_time": q_time,
        "source": "sina_fx",
    }


def parse_sina_b_kospi(text: str) -> Optional[Dict[str, Any]]:
    """解析新浪 b_KOSPI 韩国指数快照。"""
    if not text:
        return None
    m = re.search(r'hq_str_b_KOSPI="([^"]+)"', text)
    if not m:
        return None
    parts = m.group(1).split(",")
    if len(parts) < 10:
        return None
    price = _f(parts[1])
    if price is None or price <= 0:
        return None
    chg_pct = _f(parts[3])
    prev_close = _f(parts[9])
    if chg_pct is None and prev_close and prev_close > 0:
        chg_pct = (price / prev_close - 1.0) * 100.0
    return {
        "price": round(price, 2),
        "prev_close": round(prev_close, 2) if prev_close else None,
        "change_pct": round(chg_pct, 2) if chg_pct is not None else None,
        "quote_date": parts[6].strip() if len(parts) > 6 else None,
        "quote_time": parts[5].strip() if len(parts) > 5 else None,
        "source": "sina_global",
    }


def parse_qq_hk_hstech(text: str) -> Optional[Dict[str, Any]]:
    """解析腾讯 hkHSTECH 港股指数快照。"""
    if not text:
        return None
    m = re.search(r'v_hkHSTECH="([^"]+)"', text)
    if not m:
        return None
    parts = m.group(1).split("~")
    if len(parts) < 33:
        return None
    price = _f(parts[3])
    prev_close = _f(parts[4])
    if price is None or price <= 0:
        return None
    chg_pct = _f(parts[32])
    if chg_pct is None and prev_close and prev_close > 0:
        chg_pct = (price / prev_close - 1.0) * 100.0
    raw_dt = str(parts[30] or "").strip()
    q_date, q_time = None, None
    if " " in raw_dt:
        d_part, t_part = raw_dt.split(" ", 1)
        q_date = d_part.replace("/", "-")
        q_time = t_part.strip()
    return {
        "price": round(price, 2),
        "prev_close": round(prev_close, 2) if prev_close else None,
        "change_pct": round(chg_pct, 2) if chg_pct is not None else None,
        "quote_date": q_date,
        "quote_time": q_time,
        "source": "qq_hk",
    }


def parse_yahoo_chart(payload: Any, *, max_bars: int = 48, decimals: int = 2) -> Optional[Dict[str, Any]]:
    """解析 Yahoo Finance v8 chart JSON 为统一 5m 分时结构。"""
    if not isinstance(payload, dict):
        return None
    results = (payload.get("chart") or {}).get("result")
    if not isinstance(results, list) or not results:
        return None
    res = results[0]
    if not isinstance(res, dict):
        return None
    meta = res.get("meta") or {}
    timestamps = res.get("timestamp") or []
    quote_list = (res.get("indicators") or {}).get("quote") or []
    quote = quote_list[0] if (isinstance(quote_list, list) and quote_list and isinstance(quote_list[0], dict)) else {}

    closes = quote.get("close") or []
    vols = quote.get("volume") or []

    bars: List[Dict[str, Any]] = []
    for idx, ts in enumerate(timestamps):
        if ts is None or idx >= len(closes):
            continue
        cl = _f(closes[idx])
        if cl is None or cl <= 0:
            continue
        v = _f(vols[idx]) if idx < len(vols) else None
        vol_val = round(v, 0) if (v is not None and v >= 0) else 0.0
        dt_sh = datetime.fromtimestamp(float(ts), tz=timezone.utc).astimezone(SH_TZ)
        bars.append({
            "time": dt_sh.strftime("%H:%M"),
            "date": dt_sh.strftime("%Y-%m-%d"),
            "ts": int(float(ts)),
            "close": round(cl, decimals),
            "volume": vol_val,
        })

    prev_close = _f(meta.get("chartPreviousClose")) or _f(meta.get("previousClose"))
    price = _f(meta.get("regularMarketPrice"))
    if price is None and bars:
        price = bars[-1]["close"]
    if prev_close is None and bars:
        prev_close = bars[0]["close"]
    if price is None or price <= 0:
        return None

    change_pct = ((price / prev_close - 1.0) * 100.0) if (prev_close and prev_close > 0) else None

    recent = bars[-max_bars:] if max_bars > 0 else bars
    nonzero_vols = [b["volume"] for b in recent if b["volume"] > 0]
    has_volume = len(nonzero_vols) >= 3

    bar_ret_pct = 0.0
    move_15m_pct = 0.0
    latest_vol_ratio: Optional[float] = None
    if len(recent) >= 2 and recent[-2]["close"] > 0:
        bar_ret_pct = round((recent[-1]["close"] / recent[-2]["close"] - 1.0) * 100.0, 2)
    if len(recent) >= 4 and recent[-4]["close"] > 0:
        move_15m_pct = round((recent[-1]["close"] / recent[-4]["close"] - 1.0) * 100.0, 2)
    elif len(recent) >= 2 and recent[0]["close"] > 0:
        move_15m_pct = round((recent[-1]["close"] / recent[0]["close"] - 1.0) * 100.0, 2)

    if has_volume and len(recent) >= 7:
        prior_vols = [b["volume"] for b in recent[:-1] if b["volume"] > 0]
        if len(prior_vols) >= 5:
            med = statistics.median(prior_vols[-20:])
            if med > 0:
                latest_vol_ratio = round(recent[-1]["volume"] / med, 2)

    reg_ts = _f(meta.get("regularMarketTime"))
    q_date, q_time = None, None
    if reg_ts:
        dt_reg = datetime.fromtimestamp(reg_ts, tz=timezone.utc).astimezone(SH_TZ)
        q_date = dt_reg.strftime("%Y-%m-%d")
        q_time = dt_reg.strftime("%H:%M")
    elif recent:
        q_date = recent[-1]["date"]
        q_time = recent[-1]["time"]

    spark = [b["close"] for b in recent[-32:]]
    return {
        "price": round(price, decimals),
        "prev_close": round(prev_close, decimals) if prev_close else None,
        "change_pct": round(change_pct, 2) if change_pct is not None else None,
        "bar_ret_pct": bar_ret_pct,
        "move_15m_pct": move_15m_pct,
        "has_volume": has_volume,
        "latest_vol_ratio": latest_vol_ratio,
        "quote_date": q_date,
        "quote_time": q_time,
        "market_ts": int(reg_ts) if reg_ts else (recent[-1]["ts"] if recent else None),
        "spark": spark,
        "bars": recent[-32:],
        "source": "yahoo_5m",
    }


def _get_asset_threshold(meta: Dict[str, Any], rules: Optional[Dict[str, Any]]) -> float:
    r = rules or {}
    key = meta.get("key")
    if key == "vix":
        return float(r.get("global_vix_move_pct", 3.0))
    base = float(r.get("global_move_pct", 0.45))
    if key == "usdcnh":
        # 汇率波动幅度远小于股指，按股指门槛的 0.5 倍（下限 0.15%）判定急贬/急升
        return max(0.15, round(base * 0.5, 3))
    return base


def _evaluate_item_signal(meta: Dict[str, Any], item: Dict[str, Any], rules: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """判定单个外围指标当前的分时异动状态（无量能时自动降级为纯价格拉升/下杀监测）。"""
    key = meta.get("key")
    is_vix = key == "vix"
    is_fx = key == "usdcnh"
    thr_5m = _get_asset_threshold(meta, rules)
    thr_15m = thr_5m * 1.8

    ret5 = float(item.get("bar_ret_pct") or 0.0)
    ret15 = float(item.get("move_15m_pct") or 0.0)
    trigger_val = ret5 if abs(ret5) >= thr_5m else (ret15 if abs(ret15) >= thr_15m else 0.0)
    window_lbl = "5m" if abs(ret5) >= thr_5m else "15m"

    if trigger_val > 0:
        if is_vix:
            return {"code": "vix_spike", "label": f"{window_lbl}恐慌升温", "tone": "bear", "direction": "down"}
        if is_fx:
            return {"code": "fx_weaken", "label": f"{window_lbl}人民币走弱", "tone": "bear", "direction": "down"}
        return {"code": "surge_up", "label": f"{window_lbl}异动拉升", "tone": "bull", "direction": "up"}
    if trigger_val < 0:
        if is_vix:
            return {"code": "vix_cool", "label": f"{window_lbl}恐慌回落", "tone": "bull", "direction": "up"}
        if is_fx:
            return {"code": "fx_strengthen", "label": f"{window_lbl}人民币走强", "tone": "bull", "direction": "up"}
        return {"code": "surge_down", "label": f"{window_lbl}异动下杀", "tone": "bear", "direction": "down"}

    chg = _f(item.get("change_pct"))
    if chg is None:
        return {"code": "nodata", "label": "暂不可用", "tone": "neutral", "direction": "neutral"}
    if not item.get("has_volume"):
        return {"code": "price_only", "label": "仅盯价格波动", "tone": "neutral", "direction": "neutral"}
    return {"code": "calm", "label": "平稳波动", "tone": "neutral", "direction": "neutral"}


def compute_global_summary(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    合成外围风向摘要与情绪标签（6 项：纳指期 / 富时A50 / VIX / 离岸RMB / 韩国KOSPI / 恒生科技）。
    """
    by_key = {x.get("key"): x for x in items if isinstance(x, dict)}
    parts: List[str] = []
    score = 0.0
    valid_cnt = 0

    for meta in GLOBAL_ASSETS:
        key = meta["key"]
        it = by_key.get(key) or {}
        if it.get("status") != "ok":
            parts.append(f"{meta['short']} --")
            continue
        valid_cnt += 1
        if key == "vix":
            px = _f(it.get("price"))
            parts.append(f"VIX {px:.1f}" if px is not None else "VIX --")
            if px is not None:
                if px < 16.0:
                    score += 0.8
                elif px >= 22.0:
                    score -= 1.2
                elif px >= 18.0:
                    score -= 0.4
            chg = _f(it.get("change_pct"))
            if chg is not None:
                if chg >= 5.0:
                    score -= 0.8
                elif chg <= -5.0:
                    score += 0.6
        elif key == "usdcnh":
            px = _f(it.get("price"))
            chg = _f(it.get("change_pct"))
            parts.append(f"离岸RMB {px:.4f}" if px is not None else "离岸RMB --")
            if chg is not None:
                # 美元兑离岸人民币下跌=人民币升值=利好风险偏好
                if chg <= -0.45:
                    score += 0.9
                elif chg <= -0.15:
                    score += 0.45
                elif chg >= 0.45:
                    score -= 0.9
                elif chg >= 0.15:
                    score -= 0.45
        else:
            chg = _f(it.get("change_pct"))
            parts.append(f"{meta['short']} {chg:+.2f}%" if chg is not None else f"{meta['short']} --")
            if chg is not None:
                weight = 1.15 if key == "a50" else 1.0
                if chg >= 1.0:
                    score += 1.0 * weight
                elif chg >= 0.25:
                    score += 0.5 * weight
                elif chg <= -1.0:
                    score -= 1.0 * weight
                elif chg <= -0.25:
                    score -= 0.5 * weight

    if valid_cnt == 0:
        mood_code, mood_label, mood_tone = "unavailable", "外围数据暂缺", "neutral"
    elif score >= 1.6:
        mood_code, mood_label, mood_tone = "warm", "外围偏暖", "bull"
    elif score <= -1.6:
        mood_code, mood_label, mood_tone = "cold", "外围偏冷", "bear"
    else:
        mood_code, mood_label, mood_tone = "neutral", "外围中性", "neutral"

    summary_line = f"外围风向：{' · '.join(parts)}（{mood_label}）"
    return {
        "summary_line": summary_line,
        "parts_text": " · ".join(parts),
        "mood_code": mood_code,
        "mood_label": mood_label,
        "mood_tone": mood_tone,
        "score": round(score, 2),
        "valid_count": valid_cnt,
    }


def extract_global_anomalies(global_payload: Dict[str, Any], rules: Dict[str, Any]) -> List[Dict[str, Any]]:
    """从外围快照中提取达到阈值的 5m/15m 价格急拉/下杀异动事件（VIX/离岸RMB 反向语义处理）。"""
    if not rules.get("global_enabled", True):
        return []
    items = global_payload.get("items") or []
    events: List[Dict[str, Any]] = []

    for it in items:
        if not isinstance(it, dict) or it.get("status") != "ok":
            continue
        meta = GLOBAL_META_MAP.get(it.get("key") or "")
        if not meta:
            continue
        sig = _evaluate_item_signal(meta, it, rules)
        if sig["code"] not in ("surge_up", "surge_down", "vix_spike", "vix_cool", "fx_weaken", "fx_strengthen"):
            continue
        thr_5m = _get_asset_threshold(meta, rules)
        ret5 = float(it.get("bar_ret_pct") or 0.0)
        ret15 = float(it.get("move_15m_pct") or 0.0)
        is_5m = abs(ret5) >= thr_5m
        move_val = ret5 if is_5m else ret15
        window_lbl = "5m" if is_5m else "15m"
        vr = it.get("latest_vol_ratio")
        vr_note = f"，同时段量比 {vr:.2f}x" if (it.get("has_volume") and vr is not None) else "（仅价格监测）"
        sev = "critical" if abs(move_val) >= thr_5m * 2.0 else "warn"
        chg_val = _f(it.get("change_pct"))
        chg_txt = f"{chg_val:+.2f}%" if chg_val is not None else "--"

        events.append({
            "event_key": f"global:{meta['key']}:global_move:{sig['direction']}",
            "trade_date": str(it.get("quote_date") or now_cn_aware().strftime("%Y-%m-%d")),
            "event_time": str(it.get("quote_time") or now_cn_aware().strftime("%H:%M:%S"))[:8],
            "scope": "global",
            "symbol": meta["key"].upper(),
            "name": meta["name"],
            "rule_type": "global_price_move",
            "direction": sig["direction"],
            "severity": sev,
            "title": f"{meta['name']} {sig['label']} ({move_val:+.2f}%)",
            "summary": (
                f"外围联动监测：{meta['name']} {window_lbl} 变动 {move_val:+.2f}%，"
                f"现价 {it.get('price')}（日内 {chg_txt}）{vr_note}。"
                f"当前外围总评：{global_payload.get('summary', {}).get('mood_label', '外围中性')}。"
            ),
            "price": it.get("price"),
            "change_pct": it.get("change_pct"),
            "vol_ratio": vr,
            "amount_wan": None,
            "metrics": {
                "window": window_lbl,
                "move_pct": move_val,
                "bar_ret_pct": ret5,
                "move_15m_pct": ret15,
                "has_volume": bool(it.get("has_volume")),
                "is_inverse": bool(meta.get("is_inverse")),
            },
        })
    return events


def detect_cross_market_resonance(
    global_payload: Optional[Dict[str, Any]],
    pulse_payload: Optional[Dict[str, Any]],
    rules: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """
    外围风向 × A 股五指数跨市场共振/背离监测：
    1. 内外共振上攻：外围偏暖 + 五指数均涨 >= +0.40% 且至少 2 指数涨 >= +0.30%
    2. 内外共振降温：外围偏冷 + 五指数均跌 <= -0.40% 且至少 2 指数跌 <= -0.30%
    3. 外暖内弱背离：外围偏暖 + 五指数均跌 <= -0.35%
    4. 外冷内强背离：外围偏冷 + 五指数均涨 >= +0.35%
    """
    r = rules or {}
    if not r.get("global_enabled", True) or not r.get("index_pulse_enabled", True):
        return []
    if not isinstance(global_payload, dict) or not isinstance(pulse_payload, dict):
        return []

    g_sum = global_payload.get("summary") or {}
    mood = g_sum.get("mood_code")
    if mood not in ("warm", "cold"):
        return []

    overview = (pulse_payload.get("cross_summary") or {}).get("overview") or []
    pcts = [_f(x.get("today_cum_pct")) for x in overview if isinstance(x, dict)]
    valid_pcts = [p for p in pcts if p is not None]
    if len(valid_pcts) < 3:
        return []

    avg_a = round(sum(valid_pcts) / len(valid_pcts), 2)
    up_cnt = sum(1 for p in valid_pcts if p >= 0.30)
    down_cnt = sum(1 for p in valid_pcts if p <= -0.30)

    pattern: Optional[Tuple[str, str, str, str, str]] = None
    if mood == "warm" and avg_a >= 0.40 and up_cnt >= 2:
        pattern = (
            "resonance_bull",
            "up",
            "critical",
            f"内外共振上攻（五指数均涨 {avg_a:+.2f}%）",
            f"外围偏暖（{g_sum.get('parts_text', '')}）与 A 股五指数同步走强（{up_cnt}/{len(valid_pcts)} 指数涨超 0.3%，均幅 {avg_a:+.2f}%），内外资金情绪同向共振。",
        )
    elif mood == "cold" and avg_a <= -0.40 and down_cnt >= 2:
        pattern = (
            "resonance_bear",
            "down",
            "critical",
            f"内外共振降温（五指数均跌 {avg_a:+.2f}%）",
            f"外围偏冷（{g_sum.get('parts_text', '')}）与 A 股五指数同步承压（{down_cnt}/{len(valid_pcts)} 指数跌超 0.3%，均幅 {avg_a:+.2f}%），注意防范共振下杀风险。",
        )
    elif mood == "warm" and avg_a <= -0.35:
        pattern = (
            "diverge_warm_weak",
            "down",
            "warn",
            f"外暖内弱背离（五指数均跌 {avg_a:+.2f}%）",
            f"外围偏暖但 A 股五指数逆势走弱（均幅 {avg_a:+.2f}%），呈现外暖内弱背离格局，关注内资承接力度。",
        )
    elif mood == "cold" and avg_a >= 0.35:
        pattern = (
            "diverge_cold_strong",
            "up",
            "warn",
            f"外冷内强背离（五指数均涨 {avg_a:+.2f}%）",
            f"外围偏冷但 A 股五指数逆势走强（均幅 {avg_a:+.2f}%），呈现外冷内强独立韧性。",
        )

    if pattern is None:
        return []

    code, direction, severity, title, summary = pattern
    now_sh = now_cn_aware()
    trade_date = str(pulse_payload.get("trade_date") or now_sh.strftime("%Y-%m-%d"))[:10]
    event_time = str(pulse_payload.get("asof_time") or now_sh.strftime("%H:%M:%S"))[:8]
    if len(event_time) == 5:
        event_time = f"{event_time}:00"

    return [{
        "event_key": f"global:CROSS_MKT:{code}:{direction}",
        "trade_date": trade_date,
        "event_time": event_time,
        "scope": "global",
        "symbol": "CROSS_MKT",
        "name": "跨市场联动",
        "rule_type": "cross_market_resonance",
        "direction": direction,
        "severity": severity,
        "title": title,
        "summary": summary,
        "price": None,
        "change_pct": avg_a,
        "vol_ratio": None,
        "amount_wan": None,
        "metrics": {
            "pattern": code,
            "global_mood": mood,
            "global_score": g_sum.get("score"),
            "a_share_avg_pct": avg_a,
            "up_indices": up_cnt,
            "down_indices": down_cnt,
        },
    }]


class GlobalRadarService:
    """外围风向轻量采集服务（TTL 缓存 + 双源兜底 + 轻量内存滚存 + 单线程串行）。"""

    MAX_ROLLING_POINTS = 40

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._cache: Optional[Dict[str, Any]] = None
        self._cache_ts: float = 0.0
        self._rolling_hist: Dict[str, List[Tuple[float, float]]] = {}

    def _record_rolling_price(self, key: str, ts: float, price: float) -> Tuple[List[float], float, float]:
        """当上游无 5m K 线（如 A50 期货）时，用本地轻量滚存序列生成 sparkline 及 5m/15m 涨跌幅。"""
        with self._lock:
            hist = self._rolling_hist.setdefault(key, [])
            if not hist or (ts - hist[-1][0]) >= 30.0 or abs(price - hist[-1][1]) > 1e-9:
                hist.append((ts, price))
            if len(hist) > self.MAX_ROLLING_POINTS:
                del hist[:-self.MAX_ROLLING_POINTS]
            pts = list(hist)

        spark = [p for _, p in pts[-32:]]
        ret5 = 0.0
        ret15 = 0.0
        if len(pts) >= 2:
            # 找距当前 >= 4 分钟（尽量接近 5 分钟）的参考点
            ref5 = next((p for t_p, p in reversed(pts[:-1]) if (ts - t_p) >= 240.0), pts[-2][1])
            ref15 = next((p for t_p, p in reversed(pts[:-1]) if (ts - t_p) >= 780.0), pts[0][1])
            if ref5 > 0:
                ret5 = round((price / ref5 - 1.0) * 100.0, 2)
            if ref15 > 0:
                ret15 = round((price / ref15 - 1.0) * 100.0, 2)
        return spark, ret5, ret15

    def _fetch_yahoo_5m(self, symbol: str, *, decimals: int = 2) -> Optional[Dict[str, Any]]:
        enc = symbol.replace("^", "%5E").replace("=", "%3D")
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{enc}?range=1d&interval=5m"
        try:
            resp = http_client.get(url, headers=HEADERS_YAHOO, timeout=(3.0, 6.0), retries=0)
            if resp.status_code == 200:
                return parse_yahoo_chart(resp.json(), decimals=decimals)
        except Exception as exc:
            logger.debug("Yahoo global 5m fetch failed %s: %s", symbol, exc)
        return None

    def _fetch_domestic_quotes(self) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        try:
            resp = http_client.get(
                "https://hq.sinajs.cn/list=hf_NQ,hf_CHA50CFD,b_KOSPI,fx_susdcnh",
                headers=HEADERS_SINA,
                timeout=(2.5, 4.5),
                retries=0,
            )
            resp.encoding = "gbk"
            nq = parse_sina_hf_nq(resp.text)
            if nq:
                out["nq_futures"] = nq
            a50 = parse_sina_hf_a50(resp.text)
            if a50:
                out["a50"] = a50
            kp = parse_sina_b_kospi(resp.text)
            if kp:
                out["kospi"] = kp
            fx = parse_sina_fx_usdcnh(resp.text)
            if fx:
                out["usdcnh"] = fx
        except Exception as exc:
            logger.debug("Sina global quotes failed: %s", exc)

        try:
            resp = http_client.get(
                "https://qt.gtimg.cn/q=hkHSTECH",
                headers=HEADERS_QQ,
                timeout=(2.5, 4.5),
                retries=0,
            )
            resp.encoding = "gbk"
            ht = parse_qq_hk_hstech(resp.text)
            if ht:
                out["hstech"] = ht
        except Exception as exc:
            logger.debug("QQ hkHSTECH quote failed: %s", exc)
        return out

    def get_snapshot(
        self,
        force: bool = False,
        now_sh: Optional[datetime] = None,
        rules: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        now_dt = now_sh or now_cn_aware()
        is_daytime = is_global_daytime_window(now_dt)
        ttl = 60.0 if is_daytime else 600.0
        with self._lock:
            if not force and self._cache is not None and (time.time() - self._cache_ts) < ttl:
                cached = self._cache
                if rules:
                    refreshed_items = []
                    for it in cached.get("items") or []:
                        meta = GLOBAL_META_MAP.get(it.get("key") or "")
                        if meta:
                            it_copy = dict(it)
                            it_copy["signal"] = _evaluate_item_signal(meta, it_copy, rules)
                            refreshed_items.append(it_copy)
                        else:
                            refreshed_items.append(it)
                    out = dict(cached)
                    out["items"] = refreshed_items
                    return out
                return cached

        t0 = time.monotonic()
        domestic = self._fetch_domestic_quotes()
        now_epoch = int(now_dt.timestamp())
        items: List[Dict[str, Any]] = []

        for meta in GLOBAL_ASSETS:
            key = meta["key"]
            dec = int(meta.get("decimals", 2))
            yh = self._fetch_yahoo_5m(meta["yahoo"], decimals=dec)
            dom = domestic.get(key)

            if yh:
                merged = dict(yh)
                if dom and dom.get("price"):
                    merged["price"] = dom["price"]
                    if dom.get("change_pct") is not None:
                        merged["change_pct"] = dom["change_pct"]
                    merged["quote_source"] = f"{yh['source']}+{dom['source']}"
                else:
                    merged["quote_source"] = yh["source"]
                # 若 Yahoo 仅返回 meta 未提供分时柱（如 XIN9.FGI），改用轻量内存滚存生成 sparkline 与短时波动
                if len(merged.get("spark") or []) < 2 and merged.get("price"):
                    spark, ret5, ret15 = self._record_rolling_price(key, float(now_epoch), float(merged["price"]))
                    merged["spark"] = spark
                    merged["bar_ret_pct"] = ret5
                    merged["move_15m_pct"] = ret15
                status = "ok"
            elif dom:
                spark, ret5, ret15 = self._record_rolling_price(key, float(now_epoch), float(dom["price"]))
                merged = {
                    **dom,
                    "bar_ret_pct": ret5,
                    "move_15m_pct": ret15,
                    "has_volume": False,
                    "latest_vol_ratio": None,
                    "market_ts": None,
                    "spark": spark,
                    "bars": [],
                    "quote_source": dom["source"],
                }
                status = "ok"
            else:
                merged = {
                    "price": None,
                    "prev_close": None,
                    "change_pct": None,
                    "bar_ret_pct": 0.0,
                    "move_15m_pct": 0.0,
                    "has_volume": False,
                    "latest_vol_ratio": None,
                    "quote_date": None,
                    "quote_time": None,
                    "market_ts": None,
                    "spark": [],
                    "bars": [],
                    "quote_source": "unavailable",
                }
                status = "nodata"

            m_ts = merged.get("market_ts")
            is_live = bool(m_ts is not None and (now_epoch - m_ts) <= 3600) or (dom is not None and is_daytime)
            item_obj: Dict[str, Any] = {
                "key": key,
                "name": meta["name"],
                "short": meta["short"],
                "role": meta["role"],
                "is_inverse": meta["is_inverse"],
                "decimals": dec,
                "status": status,
                "is_live": is_live,
                **merged,
            }
            item_obj["signal"] = _evaluate_item_signal(meta, item_obj, rules)
            items.append(item_obj)

        ok_count = sum(1 for x in items if x.get("status") == "ok")
        with self._lock:
            if ok_count == 0 and self._cache is not None:
                stale = dict(self._cache)
                stale["stale"] = True
                return stale

        summary = compute_global_summary(items)
        payload = {
            "generated_at": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "is_daytime_window": is_daytime,
            "elapsed_sec": round(time.monotonic() - t0, 2),
            "stale": False,
            "summary": summary,
            "items": items,
        }
        with self._lock:
            if ok_count > 0:
                self._cache = payload
                self._cache_ts = time.time()
        return payload


global_radar = GlobalRadarService()
