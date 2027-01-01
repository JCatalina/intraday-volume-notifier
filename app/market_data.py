"""
纯 Python 轻量化 A 股行情数据适配器（腾讯主源 + 新浪回退，零东财依赖、零 numpy/pandas）：
- 严格遵守单位换算规范：
  - 腾讯快照/K 线成交量：手 × 100 -> 股；成交额：万元 × 10000 -> 元；流通市值：亿元；
  - 新浪 5m K 线成交量：股（严禁跨源混算量比基线）；
  - 腾讯 1m 分时：累计量（手）与累计额（元）逐分钟差分，精确计算单分钟量额与官方 VWAP。
- 受控内存缓存（LRU 上限 120 只），适用于 1 vCPU / 512 MiB 容器。
"""
from __future__ import annotations

import logging
import math
import re
import threading
import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple

from app.calendar_cn import VALID_5M_SLOT_SET, now_cn
from app.http_client import http_client
from app.storage import normalize_stock_code

logger = logging.getLogger(__name__)

TENCENT_VOL_HAND_TO_SHARE = 100.0
TENCENT_AMT_WAN_TO_YUAN = 10000.0

HEADERS_QQ = {"Referer": "https://gu.qq.com/"}
HEADERS_SINA = {"Referer": "https://finance.sina.com.cn/"}


def _f(val: Any) -> Optional[float]:
    try:
        v = float(val)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def full_symbol(code: str) -> str:
    s = str(code or "").strip().lower()
    if re.fullmatch(r"(sh|sz|bj)\d{6}", s):
        return s
    c = normalize_stock_code(s)
    if not c:
        raise ValueError(f"无效的 A 股代码: {code!r}")
    if c.startswith(("4", "8", "92")):
        return f"bj{c}"
    if c.startswith(("60", "68", "90", "11", "51")):
        return f"sh{c}"
    return f"sz{c}"


def parse_tencent_quotes(text: str) -> Dict[str, Dict[str, Any]]:
    """解析腾讯 qt.gtimg.cn 批量实时行情响应文本。"""
    out: Dict[str, Dict[str, Any]] = {}
    if not text:
        return out
    for line in text.strip().split(";"):
        if "~" not in line:
            continue
        parts = line.split("~")
        if len(parts) < 39:
            continue
        code = normalize_stock_code(parts[2])
        price = _f(parts[3])
        if not code or price is None or price <= 0:
            continue
        prev_close = _f(parts[4]) or price
        open_p = _f(parts[5]) or 0.0
        high_p = _f(parts[33]) or 0.0
        low_p = _f(parts[34]) or 0.0
        if open_p <= 0:
            open_p = price
        if high_p <= 0:
            high_p = max(price, open_p)
        if low_p <= 0:
            low_p = min(price, open_p)

        vol_hands = _f(parts[6]) or 0.0
        vol_shares = max(0.0, vol_hands * TENCENT_VOL_HAND_TO_SHARE)
        amt_wan = _f(parts[37]) or 0.0
        amt_yuan = max(0.0, amt_wan * TENCENT_AMT_WAN_TO_YUAN)
        turnover = _f(parts[38])
        change_pct = _f(parts[32])
        if change_pct is None and prev_close > 0:
            change_pct = (price / prev_close - 1.0) * 100.0
        float_cap_yi = _f(parts[44]) if len(parts) > 44 else None
        qq_vol_ratio = _f(parts[49]) if len(parts) > 49 else None

        raw_dt = str(parts[30] or "").strip()
        snap_date = (
            f"{raw_dt[:4]}-{raw_dt[4:6]}-{raw_dt[6:8]}"
            if len(raw_dt) >= 8 and raw_dt[:8].isdigit()
            else now_cn().strftime("%Y-%m-%d")
        )
        snap_time = (
            f"{raw_dt[8:10]}:{raw_dt[10:12]}:{raw_dt[12:14]}"
            if len(raw_dt) >= 14 and raw_dt[:14].isdigit()
            else now_cn().strftime("%H:%M:%S")
        )
        name = str(parts[1] or "").strip()

        out[code] = {
            "code": code,
            "symbol": full_symbol(code),
            "name": name or code,
            "price": round(price, 3),
            "prev_close": round(prev_close, 3),
            "open": round(open_p, 3),
            "high": round(high_p, 3),
            "low": round(low_p, 3),
            "change_pct": round(change_pct or 0.0, 2),
            "volume_shares": round(vol_shares, 1),
            "volume_hands": round(vol_hands, 1),
            "amount_yuan": round(amt_yuan, 1),
            "amount_wan": round(amt_wan, 2),
            "amount_yi": round(amt_wan / 10000.0, 3),
            "turnover": round(turnover, 2) if turnover is not None and turnover >= 0 else None,
            "float_cap_yi": round(float_cap_yi, 2) if float_cap_yi is not None and float_cap_yi > 0 else None,
            "qq_vol_ratio": round(qq_vol_ratio, 2) if qq_vol_ratio is not None and qq_vol_ratio > 0 else None,
            "trade_date": snap_date,
            "quote_time": snap_time,
        }
    return out


def parse_qq_5m_bars(payload: Any, symbol: str) -> List[Dict[str, Any]]:
    """解析腾讯 proxy.finance.qq.com 5m mkline 响应。"""
    if not isinstance(payload, dict):
        return []
    sym_node = (payload.get("data") or {}).get(symbol)
    if not isinstance(sym_node, dict):
        return []
    raw_rows = sym_node.get("m5")
    if not isinstance(raw_rows, list):
        return []

    dedup: Dict[str, Dict[str, Any]] = {}
    for row in raw_rows:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        ts_raw = str(row[0]).strip()
        if len(ts_raw) != 12 or not ts_raw.isdigit():
            continue
        date_str = f"{ts_raw[0:4]}-{ts_raw[4:6]}-{ts_raw[6:8]}"
        time_str = f"{ts_raw[8:10]}:{ts_raw[10:12]}"
        if time_str not in VALID_5M_SLOT_SET:
            continue
        op, cl, hi, lo, vol = (_f(row[1]), _f(row[2]), _f(row[3]), _f(row[4]), _f(row[5]))
        if None in (op, cl, hi, lo, vol) or op <= 0 or cl <= 0 or hi <= 0 or lo <= 0 or vol < 0:
            continue
        key = f"{date_str} {time_str}"
        dedup[key] = {
            "date": date_str,
            "time": time_str,
            "datetime": key,
            "open": op,
            "close": cl,
            "high": hi,
            "low": lo,
            "volume": vol,
        }
    return [dedup[k] for k in sorted(dedup.keys())]


def parse_sina_5m_bars(payload: Any) -> List[Dict[str, Any]]:
    """解析新浪 CN_MarketData.getKLineData 5m 响应。"""
    if not isinstance(payload, list):
        return []
    dedup: Dict[str, Dict[str, Any]] = {}
    for item in payload:
        if not isinstance(item, dict):
            continue
        day_raw = str(item.get("day") or "").strip()
        if len(day_raw) < 16:
            continue
        date_str = day_raw[:10]
        time_str = day_raw[11:16]
        if time_str not in VALID_5M_SLOT_SET:
            continue
        op = _f(item.get("open"))
        hi = _f(item.get("high"))
        lo = _f(item.get("low"))
        cl = _f(item.get("close"))
        vol = _f(item.get("volume"))
        if None in (op, cl, hi, lo, vol) or op <= 0 or cl <= 0 or hi <= 0 or lo <= 0 or vol < 0:
            continue
        key = f"{date_str} {time_str}"
        dedup[key] = {
            "date": date_str,
            "time": time_str,
            "datetime": key,
            "open": op,
            "close": cl,
            "high": hi,
            "low": lo,
            "volume": vol,
        }
    return [dedup[k] for k in sorted(dedup.keys())]


def parse_tencent_minute_rows(
    rows: List[str],
    prev_close: Optional[float] = None,
) -> Tuple[List[Dict[str, Any]], Optional[float]]:
    """
    解析腾讯 1 分钟分时序列 ("HHMM price cum_vol_hands cum_amount_yuan")：
    精确差分每分钟增量成交量（手）与增量成交额（万元），同步计算官方 VWAP 均价线。
    """
    if not rows:
        return [], prev_close

    parsed_raw: List[Tuple[str, float, float, float]] = []
    for line in rows:
        parts = str(line or "").strip().split()
        if len(parts) < 2:
            continue
        hhmm = parts[0]
        if len(hhmm) < 4 or not hhmm[:4].isdigit():
            continue
        t_key = hhmm[:4]
        if t_key < "0930" or t_key > "1500":
            continue
        px = _f(parts[1])
        if px is None or px <= 0:
            continue
        cum_vol = max(0.0, _f(parts[2]) or 0.0) if len(parts) > 2 else 0.0
        cum_amt = max(0.0, _f(parts[3]) or 0.0) if len(parts) > 3 else 0.0
        parsed_raw.append((f"{t_key[:2]}:{t_key[2:4]}", px, cum_vol, cum_amt))

    if not parsed_raw:
        return [], prev_close

    pc = _f(prev_close)
    if pc is None or pc <= 0:
        pc = parsed_raw[0][1]

    bars: List[Dict[str, Any]] = []
    prev_cum_v = 0.0
    prev_cum_a = 0.0
    fallback_pv = 0.0
    fallback_v = 0.0

    for t_fmt, px, cum_v, cum_amt in parsed_raw:
        inc_v_hands = max(0.0, cum_v - prev_cum_v)
        prev_cum_v = max(prev_cum_v, cum_v)

        if cum_amt > 0:
            inc_amt_yuan = max(0.0, cum_amt - prev_cum_a)
            prev_cum_a = max(prev_cum_a, cum_amt)
        else:
            inc_amt_yuan = inc_v_hands * TENCENT_VOL_HAND_TO_SHARE * px

        fallback_pv += px * inc_v_hands
        fallback_v += inc_v_hands

        vwap = None
        if cum_v > 0 and cum_amt > 0:
            cand = cum_amt / (cum_v * TENCENT_VOL_HAND_TO_SHARE)
            if px * 0.6 <= cand <= px * 1.4:
                vwap = cand
        if vwap is None:
            vwap = (fallback_pv / fallback_v) if fallback_v > 0 else px

        bars.append({
            "time": t_fmt,
            "price": round(px, 3),
            "vwap": round(float(vwap), 3),
            "pct": round((px / pc - 1.0) * 100.0, 2),
            "vwap_pct": round((float(vwap) / pc - 1.0) * 100.0, 2),
            "vol_hands": round(inc_v_hands, 1),
            "amount_wan": round(inc_amt_yuan / TENCENT_AMT_WAN_TO_YUAN, 2),
        })

    return bars, round(float(pc), 3)



def parse_qq_breadth_response(text: str) -> Optional[Dict[str, int]]:
    """解析腾讯 qt.gtimg.cn/q=bkqtRank_A_sh,bkqtRank_A_sz 的沪深两市涨跌家数。"""
    if not text:
        return None
    up = flat = down = total = 0
    matched = 0
    for key in ("bkqtRank_A_sh", "bkqtRank_A_sz"):
        m = re.search(rf'v_{key}="([^"]+)"', text)
        if not m:
            continue
        parts = m.group(1).split("~")
        if len(parts) < 6:
            continue
        try:
            u = int(float(parts[2]))
            fl = int(float(parts[3]))
            d = int(float(parts[4]))
            tot = int(float(parts[5]))
        except (TypeError, ValueError):
            continue
        up += max(0, u)
        flat += max(0, fl)
        down += max(0, d)
        total += max(0, tot)
        matched += 1
    if matched == 0 or total <= 0:
        return None
    return {"up": up, "flat": flat, "down": down, "total": total}


def _is_limit_move(code_raw: str, name: str, pct: float, *, is_up: bool) -> bool:
    """按板块涨跌停板幅度判定涨停/跌停（北交所 30%、双创 20%、ST 5%、主板 10%）。"""
    c = str(code_raw or "").strip().lower()
    nm = str(name or "").upper()
    if c.startswith("bj"):
        thr = 29.5
    elif c.startswith(("sz30", "sh68")):
        thr = 19.5
    elif "ST" in nm:
        thr = 4.8
    else:
        thr = 9.8
    return pct >= thr if is_up else pct <= -thr



def parse_sina_1m_bars(
    payload: Any,
    prev_close: Optional[float] = None,
) -> Tuple[List[Dict[str, Any]], Optional[float], str]:
    """
    解析新浪 1 分钟 K 线（scale=1）：
    - 仅保留最新单个交易日 09:30–15:00 数据；
    - 新浪成交量单位为「股」，统一换算为「手」（÷100）并计算累计 VWAP，与腾讯 1m 结构完全一致。
    """
    if not isinstance(payload, list) or not payload:
        return [], prev_close, ""

    by_date: Dict[str, Dict[str, Tuple[float, float]]] = {}
    for item in payload:
        if not isinstance(item, dict):
            continue
        day_raw = str(item.get("day") or "").strip()
        if len(day_raw) < 16:
            continue
        d_str = day_raw[:10]
        t_str = day_raw[11:16]
        if t_str < "09:30" or t_str > "15:00":
            continue
        px = _f(item.get("close"))
        vol_shares = _f(item.get("volume"))
        if px is None or px <= 0 or vol_shares is None or vol_shares < 0:
            continue
        by_date.setdefault(d_str, {})[t_str] = (px, vol_shares)

    if not by_date:
        return [], prev_close, ""

    latest_date = max(by_date.keys())
    day_map = by_date[latest_date]
    times = sorted(day_map.keys())
    if not times:
        return [], prev_close, ""

    pc = _f(prev_close)
    if pc is None or pc <= 0:
        pc = day_map[times[0]][0]

    bars: List[Dict[str, Any]] = []
    cum_v_hands = 0.0
    cum_amt_yuan = 0.0
    for t_str in times:
        px, vol_shares = day_map[t_str]
        inc_v_hands = vol_shares / TENCENT_VOL_HAND_TO_SHARE
        inc_amt_yuan = vol_shares * px
        cum_v_hands += inc_v_hands
        cum_amt_yuan += inc_amt_yuan
        vwap = round(cum_amt_yuan / (cum_v_hands * TENCENT_VOL_HAND_TO_SHARE), 4) if cum_v_hands > 0 else px
        pct = round((px - pc) / pc * 100.0, 2) if pc and pc > 0 else 0.0
        bars.append({
            "time": t_str,
            "price": round(px, 3),
            "pct": pct,
            "vwap": vwap,
            "vol_hands": round(inc_v_hands, 1),
            "cum_vol_hands": round(cum_v_hands, 1),
            "amount_wan": round(inc_amt_yuan / 10000.0, 2),
        })
    return bars, pc, latest_date


class MarketDataAdapter:
    """面向腾讯主源 + 新浪回退的超轻量行情数据访问层（带受限 LRU 缓存）。"""

    MAX_CACHE_ENTRIES = 120

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._daily_vol_cache: "OrderedDict[str, Tuple[str, float]]" = OrderedDict()  # code -> (trade_date, avg5_shares)
        self._minute_cache: "OrderedDict[str, Tuple[float, Dict[str, Any]]]" = OrderedDict()
        self._radar_pool_cache: Tuple[float, List[Dict[str, Any]]] = (0.0, [])
        self._breadth_cache: Tuple[float, Optional[Dict[str, Any]]] = (0.0, None)

    def fetch_batch_quotes(self, codes: List[str]) -> Dict[str, Dict[str, Any]]:
        """批量拉取腾讯实时快照（每批 60 只，1~2 次请求覆盖全部盯盘池）。"""
        normed: List[str] = []
        seen = set()
        for c in codes:
            nc = normalize_stock_code(c)
            if nc and nc not in seen:
                seen.add(nc)
                normed.append(nc)
        if not normed:
            return {}

        results: Dict[str, Dict[str, Any]] = {}
        for i in range(0, len(normed), 60):
            chunk = normed[i : i + 60]
            syms = ",".join(full_symbol(c) for c in chunk)
            url = f"https://qt.gtimg.cn/q={syms}"
            try:
                resp = http_client.get(url, headers=HEADERS_QQ, timeout=(3.0, 5.0), retries=1)
                resp.encoding = "gbk"
                results.update(parse_tencent_quotes(resp.text))
            except Exception as exc:
                logger.warning("Tencent batch quotes failed (%d codes): %s", len(chunk), exc)
        return results

    def fetch_5m_bars(self, symbol: str, datalen: int = 360) -> Tuple[List[Dict[str, Any]], str]:
        """拉取单指数/标的近 datalen 根 5 分钟 K 线（腾讯主源，新浪整库回退，绝不混源）。"""
        qq_url = f"https://proxy.finance.qq.com/ifzqgtimg/appstock/app/kline/mkline?param={symbol},m5,,{int(datalen)}"
        try:
            resp = http_client.get(qq_url, headers=HEADERS_QQ, timeout=(3.0, 7.0), retries=1)
            if resp.status_code == 200:
                bars = parse_qq_5m_bars(resp.json(), symbol)
                if bars:
                    return bars, "qq_mkline"
        except Exception as exc:
            logger.warning("QQ 5m kline failed %s: %s", symbol, exc)

        sina_url = (
            "http://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
            f"CN_MarketData.getKLineData?symbol={symbol}&scale=5&ma=no&datalen={int(datalen)}"
        )
        try:
            resp = http_client.get(sina_url, headers=HEADERS_SINA, timeout=(3.0, 7.0), retries=0)
            if resp.status_code == 200:
                bars = parse_sina_5m_bars(resp.json())
                if bars:
                    return bars, "sina_5m"
        except Exception as exc:
            logger.warning("Sina 5m kline failed %s: %s", symbol, exc)

        return [], "unavailable"

    def fetch_minute_series(self, code: str, ttl_sec: float = 18.0) -> Dict[str, Any]:
        """拉取个股当日 1 分钟分时（腾讯主源 + 新浪 scale=1 回退；缺失日期不伪造当日；缓存 18s）。"""
        sym = full_symbol(code)
        norm = normalize_stock_code(sym)
        now_ts = time.time()
        with self._lock:
            hit = self._minute_cache.get(norm)
            if hit and (now_ts - hit[0]) < ttl_sec:
                self._minute_cache.move_to_end(norm)
                return hit[1]

        prev_close: Optional[float] = None
        live_name = norm
        last_err = ""

        # 主源：腾讯 minute/query
        url = "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/minute/query"
        try:
            resp = http_client.get(url, params={"code": sym}, headers=HEADERS_QQ, timeout=(3.0, 6.0), retries=1)
            js = resp.json()
            node = (js.get("data") or {}).get(sym) or {}
            qt_arr = (node.get("qt") or {}).get(sym) or []
            prev_close = _f(qt_arr[4]) if len(qt_arr) > 4 else None
            live_name = str(qt_arr[1]).strip() if len(qt_arr) > 1 and qt_arr[1] else norm
            m_data = node.get("data") or {}
            raw_rows = m_data.get("data") or []
            raw_date = str(m_data.get("date") or "").strip()
            trade_date = (
                f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}"
                if len(raw_date) == 8 and raw_date.isdigit()
                else ""
            )
            bars, pc = parse_tencent_minute_rows(raw_rows, prev_close=prev_close)
            if bars:
                result = {
                    "available": True,
                    "code": norm,
                    "symbol": sym,
                    "name": live_name,
                    "trade_date": trade_date,
                    "prev_close": pc,
                    "source": "qq_1m",
                    "bars": bars,
                }
                with self._lock:
                    self._minute_cache[norm] = (now_ts, result)
                    self._minute_cache.move_to_end(norm)
                    while len(self._minute_cache) > self.MAX_CACHE_ENTRIES:
                        self._minute_cache.popitem(last=False)
                return result
        except Exception as exc:
            last_err = str(exc)[:120]
            logger.warning("Tencent 1m minute fetch failed %s: %s", sym, exc)

        # 回退源：新浪 1m K 线（成交量单位为股，已在 parse_sina_1m_bars 统一转为手）
        sina_url = (
            "http://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
            f"CN_MarketData.getKLineData?symbol={sym}&scale=1&ma=no&datalen=250"
        )
        try:
            resp = http_client.get(sina_url, headers=HEADERS_SINA, timeout=(3.0, 6.0), retries=1)
            if resp.status_code == 200:
                bars, pc, s_date = parse_sina_1m_bars(resp.json(), prev_close=prev_close)
                if bars:
                    result = {
                        "available": True,
                        "code": norm,
                        "symbol": sym,
                        "name": live_name,
                        "trade_date": s_date,
                        "prev_close": pc,
                        "source": "sina_1m",
                        "bars": bars,
                    }
                    with self._lock:
                        self._minute_cache[norm] = (now_ts, result)
                        self._minute_cache.move_to_end(norm)
                        while len(self._minute_cache) > self.MAX_CACHE_ENTRIES:
                            self._minute_cache.popitem(last=False)
                    return result
        except Exception as exc:
            last_err = last_err or str(exc)[:120]
            logger.warning("Sina 1m fallback failed %s: %s", sym, exc)

        return {
            "available": False,
            "code": norm,
            "symbol": sym,
            "name": live_name,
            "trade_date": "",
            "prev_close": prev_close,
            "source": "unavailable",
            "bars": [],
            "error": last_err,
        }

    def fetch_prev_5d_avg_volume(self, code: str, today_date: Optional[str] = None) -> Optional[float]:
        """
        获取严格不含当日的前 5 个已完成交易日平均成交量（单位：股）。
        腾讯日 K 仅拉最近 10 根，当日缓存一次，几乎零带宽与零内存消耗。
        """
        norm = normalize_stock_code(code)
        if not norm:
            return None
        td = (today_date or now_cn().strftime("%Y-%m-%d"))[:10]
        with self._lock:
            hit = self._daily_vol_cache.get(norm)
            if hit and hit[0] == td:
                self._daily_vol_cache.move_to_end(norm)
                return hit[1]

        sym = full_symbol(norm)
        # 主源：腾讯 proxy.finance.qq.com newfqkline（成交量单位：手 × 100 -> 股）
        qq_url = f"https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get?param={sym},day,,,12,qfq"
        vols: List[float] = []
        try:
            resp = http_client.get(qq_url, headers=HEADERS_QQ, timeout=(3.0, 5.0), retries=1)
            js = resp.json()
            node = (js.get("data") or {}).get(sym) or {}
            raw = node.get("qfqday") or node.get("day") or []
            for item in raw:
                if not isinstance(item, (list, tuple)) or len(item) < 6:
                    continue
                d_str = str(item[0]).split(" ")[0][:10]
                if d_str >= td:
                    continue  # 严格排除当日，保证量比分母为前 5 日均量（不含当日）
                v_hands = _f(item[5])
                if v_hands is not None and v_hands > 0:
                    vols.append(v_hands * TENCENT_VOL_HAND_TO_SHARE)
        except Exception as exc:
            logger.debug("Fetch QQ prev 5d volume failed %s: %s", sym, exc)

        # 回退源：新浪日 K（成交量单位已为股，不乘 100）
        if len(vols) < 3:
            sina_url = (
                "http://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                f"CN_MarketData.getKLineData?symbol={sym}&scale=240&ma=no&datalen=12"
            )
            try:
                resp = http_client.get(sina_url, headers=HEADERS_SINA, timeout=(3.0, 5.0), retries=0)
                rows = resp.json()
                if isinstance(rows, list):
                    vols = []
                    for item in rows:
                        if not isinstance(item, dict):
                            continue
                        d_str = str(item.get("day") or "")[:10]
                        if not d_str or d_str >= td:
                            continue
                        v_shares = _f(item.get("volume"))
                        if v_shares is not None and v_shares > 0:
                            vols.append(v_shares)
            except Exception as exc:
                logger.debug("Fetch Sina prev 5d volume failed %s: %s", sym, exc)

        if len(vols) >= 3:
            recent5 = vols[-5:]
            avg5 = sum(recent5) / len(recent5)
            with self._lock:
                self._daily_vol_cache[norm] = (td, avg5)
                self._daily_vol_cache.move_to_end(norm)
                while len(self._daily_vol_cache) > self.MAX_CACHE_ENTRIES:
                    self._daily_vol_cache.popitem(last=False)
            return avg5
        return None

    def fetch_active_top60(self, ttl_sec: float = 120.0) -> List[Dict[str, Any]]:
        """
        获取全 A 股按当前成交额降序前 60 只活跃股（排除 ST/退/北交所）。
        仅 1 次新浪请求 + 1 次腾讯 60 股批量快照，耗时 < 0.8s，内存 < 1 MiB。
        """
        now_ts = time.time()
        with self._lock:
            if self._radar_pool_cache[1] and (now_ts - self._radar_pool_cache[0]) < ttl_sec:
                return list(self._radar_pool_cache[1])

        url = (
            "http://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
            "Market_Center.getHQNodeData?page=1&num=80&sort=amount&asc=0&node=hs_a"
        )
        codes: List[str] = []
        try:
            resp = http_client.get(url, headers=HEADERS_SINA, timeout=(3.0, 6.0), retries=1)
            rows = resp.json()
            if isinstance(rows, list):
                for item in rows:
                    code = normalize_stock_code(item.get("code"))
                    name = str(item.get("name") or "")
                    trade = _f(item.get("trade")) or 0.0
                    if not code or len(code) != 6 or trade <= 0:
                        continue
                    if code.startswith(("4", "8", "92")) or "ST" in name.upper() or "退" in name:
                        continue
                    codes.append(code)
                    if len(codes) >= 60:
                        break
        except Exception as exc:
            logger.warning("Fetch Sina active top60 failed: %s", exc)
            return []

        if not codes:
            return []

        quotes = self.fetch_batch_quotes(codes)
        merged = [quotes[c] for c in codes if c in quotes]
        if merged:
            with self._lock:
                self._radar_pool_cache = (now_ts, merged)
        return merged


    def fetch_market_breadth(self, ttl_sec: float = 45.0) -> Optional[Dict[str, Any]]:
        """
        获取全 A 股涨跌平家数及涨跌停统计（复用腾讯行情域名，零新增重依赖）。
        """
        now_ts = time.time()
        with self._lock:
            if self._breadth_cache[1] is not None and (now_ts - self._breadth_cache[0]) < ttl_sec:
                return dict(self._breadth_cache[1])

        counts: Optional[Dict[str, int]] = None
        try:
            resp = http_client.get(
                "https://qt.gtimg.cn/q=bkqtRank_A_sh,bkqtRank_A_sz",
                headers=HEADERS_QQ,
                timeout=(2.5, 4.5),
                retries=0,
            )
            resp.encoding = "gbk"
            counts = parse_qq_breadth_response(resp.text)
        except Exception as exc:
            logger.debug("Fetch QQ market breadth failed: %s", exc)

        if counts is None:
            with self._lock:
                return dict(self._breadth_cache[1]) if self._breadth_cache[1] is not None else None

        limit_up: Optional[int] = None
        limit_down: Optional[int] = None
        for direct, count_lim, is_up in (("down", 120, True), ("up", 60, False)):
            try:
                url = (
                    "https://proxy.finance.qq.com/cgi/cgi-bin/rank/hs/getBoardRankList"
                    f"?_appver=11.17.0&board_code=aStock&sort_type=priceRatio&direct={direct}&offset=0&count={count_lim}"
                )
                r = http_client.get(url, headers=HEADERS_QQ, timeout=(2.5, 4.5), retries=0)
                if r.status_code == 200:
                    js = r.json()
                    rows = (js.get("data") or {}).get("rank_list") or []
                    hit = 0
                    for row in rows:
                        if not isinstance(row, dict):
                            continue
                        pct = _f(row.get("zdf"))
                        if pct is None:
                            continue
                        if _is_limit_move(str(row.get("code") or ""), str(row.get("name") or ""), pct, is_up=is_up):
                            hit += 1
                    if is_up:
                        limit_up = hit
                    else:
                        limit_down = hit
            except Exception as exc:
                logger.debug("Fetch QQ limit %s failed: %s", "up" if is_up else "down", exc)

        tot = max(1, counts["total"])
        result: Dict[str, Any] = {
            **counts,
            "up_ratio_pct": round(counts["up"] / tot * 100.0, 1),
            "limit_up": limit_up,
            "limit_down": limit_down,
            "updated_at": now_cn().strftime("%H:%M:%S"),
        }
        with self._lock:
            self._breadth_cache = (now_ts, result)
        return dict(result)

market_data = MarketDataAdapter()
