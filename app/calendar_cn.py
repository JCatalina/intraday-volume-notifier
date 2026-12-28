"""
中国 A 股交易日历、东八区北京时间工具与盘中去 U 型累计成交进度曲线。
纯标准库实现，消除宿主机 UTC/美西时区导致的盘中时段误判。
"""
from __future__ import annotations

import os
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

SH_TZ = timezone(timedelta(hours=8))

# 2024 ~ 2027 年沪深交易所主要法定节假日休市工作日
_BUILTIN_CN_HOLIDAYS = {
    # 2024
    "2024-01-01",
    "2024-02-09", "2024-02-12", "2024-02-13", "2024-02-14", "2024-02-15", "2024-02-16",
    "2024-04-04", "2024-04-05",
    "2024-05-01", "2024-05-02", "2024-05-03",
    "2024-06-10",
    "2024-09-16", "2024-09-17",
    "2024-10-01", "2024-10-02", "2024-10-03", "2024-10-04", "2024-10-07",
    # 2025
    "2025-01-01",
    "2025-01-28", "2025-01-29", "2025-01-30", "2025-01-31", "2025-02-03", "2025-02-04",
    "2025-04-04",
    "2025-05-01", "2025-05-02", "2025-05-05",
    "2025-06-02",
    "2025-10-01", "2025-10-02", "2025-10-03", "2025-10-06", "2025-10-07", "2025-10-08",
    # 2026
    "2026-01-01", "2026-01-02",
    "2026-02-16", "2026-02-17", "2026-02-18", "2026-02-19", "2026-02-20", "2026-02-23",
    "2026-04-06",
    "2026-05-01", "2026-05-04", "2026-05-05",
    "2026-06-19",
    "2026-09-25",
    "2026-10-01", "2026-10-02", "2026-10-05", "2026-10-06", "2026-10-07",
    # 2027
    "2027-01-01",
    "2027-02-05", "2027-02-08", "2027-02-09", "2027-02-10", "2027-02-11", "2027-02-12",
    "2027-04-05",
    "2027-05-03", "2027-05-04", "2027-05-05",
    "2027-06-09",
    "2027-09-15",
    "2027-10-01", "2027-10-04", "2027-10-05", "2027-10-06", "2027-10-07",
}

# A 股盘中去 U 型累计成交占比曲线 (交易分钟 0~240 -> 累计成交占比)
INTRADAY_VOL_CURVE: Tuple[Tuple[int, float], ...] = (
    (0, 0.00),
    (15, 0.13),
    (30, 0.24),
    (60, 0.37),
    (90, 0.48),
    (120, 0.58),
    (150, 0.68),
    (180, 0.78),
    (210, 0.88),
    (240, 1.00),
)

# 合法 A 股 5 分钟收盘槽位集合（09:35~11:30 24槽 + 13:05~15:00 24槽 = 48槽）
VALID_5M_SLOTS: List[str] = []
for _h in (9, 10, 11):
    for _m in range(0, 60, 5):
        if _h == 9 and _m < 35:
            continue
        if _h == 11 and _m > 30:
            continue
        VALID_5M_SLOTS.append(f"{_h:02d}:{_m:02d}")
for _h in (13, 14, 15):
    for _m in range(0, 60, 5):
        if _h == 13 and _m == 0:
            continue
        if _h == 15 and _m > 0:
            continue
        VALID_5M_SLOTS.append(f"{_h:02d}:{_m:02d}")
VALID_5M_SLOT_SET = frozenset(VALID_5M_SLOTS)


def get_cn_holidays() -> frozenset[str]:
    extra_raw = str(os.environ.get("CN_EXTRA_HOLIDAYS", "") or "").strip()
    extra = {x.strip()[:10] for x in extra_raw.split(",") if x.strip()}
    return frozenset(_BUILTIN_CN_HOLIDAYS | extra)


def now_cn_aware() -> datetime:
    """获取当前东八区北京时间 aware datetime。"""
    return datetime.now(SH_TZ)


def to_cn_naive(dt: Optional[datetime] = None) -> datetime:
    """规整为东八区 naive datetime；dt=None 时取当前北京时间。"""
    if dt is None:
        return datetime.now(SH_TZ).replace(tzinfo=None)
    if dt.tzinfo is not None:
        return dt.astimezone(SH_TZ).replace(tzinfo=None)
    return dt


def now_cn() -> datetime:
    return to_cn_naive(None)


def is_cn_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d.isoformat() not in get_cn_holidays()


def get_market_session(now_dt: Optional[datetime] = None) -> Dict[str, Any]:
    """
    判定当前 A 股交易时段状态：
    - trading_morning (09:30–11:30)
    - trading_afternoon (13:00–15:00)
    - call_auction (09:15–09:30)
    - lunch_break (11:30–13:00)
    - post_close (15:00–23:59)
    - pre_open (00:00–09:15)
    - closed_holiday (周末或法定节假日)
    """
    cur = to_cn_naive(now_dt)
    if not is_cn_trading_day(cur.date()):
        return {
            "code": "closed_holiday",
            "label": "休市日",
            "is_trading": False,
            "is_monitor_active": False,
            "cn_time": cur.strftime("%Y-%m-%d %H:%M:%S"),
        }
    t = cur.time()
    if dtime(9, 15) <= t < dtime(9, 30):
        code, label, is_trading, active = "call_auction", "集合竞价", False, True
    elif dtime(9, 30) <= t <= dtime(11, 30):
        code, label, is_trading, active = "trading_morning", "早盘交易中", True, True
    elif dtime(11, 30) < t < dtime(13, 0):
        code, label, is_trading, active = "lunch_break", "午间休市", False, False
    elif dtime(13, 0) <= t <= dtime(15, 0):
        code, label, is_trading, active = "trading_afternoon", "午盘交易中", True, True
    elif dtime(15, 0) < t <= dtime(15, 5):
        code, label, is_trading, active = "post_close_settle", "收盘结算", False, True
    elif t > dtime(15, 5):
        code, label, is_trading, active = "post_close", "已收盘", False, False
    else:
        code, label, is_trading, active = "pre_open", "盘前等待", False, False

    return {
        "code": code,
        "label": label,
        "is_trading": is_trading,
        "is_monitor_active": active,
        "cn_time": cur.strftime("%Y-%m-%d %H:%M:%S"),
    }


def estimate_intraday_volume_progress(now_dt: Optional[datetime] = None) -> Dict[str, Any]:
    """
    计算 A 股盘中去 U 型累计成交进度比例 (0.06 ~ 1.00)。
    09:30~09:35 标记 early_warning=True 并钳位至 >= 0.06，防止开盘首分钟折算失真。
    非交易日、盘前或盘后返回 progress=1.0, is_intraday=False。
    """
    cur = to_cn_naive(now_dt)
    if not is_cn_trading_day(cur.date()):
        return {"is_intraday": False, "progress": 1.0, "elapsed_minutes": 240, "early_warning": False}

    t = cur.time()
    if t < dtime(9, 30) or t >= dtime(15, 0):
        return {"is_intraday": False, "progress": 1.0, "elapsed_minutes": 240, "early_warning": False}

    mins_of_day = cur.hour * 60 + cur.minute + cur.second / 60.0
    if mins_of_day <= 11 * 60 + 30:
        elapsed = max(0.0, mins_of_day - (9 * 60 + 30))
    elif mins_of_day < 13 * 60:
        elapsed = 120.0
    else:
        elapsed = 120.0 + min(120.0, mins_of_day - 13 * 60)

    progress = 1.0
    for idx in range(len(INTRADAY_VOL_CURVE) - 1):
        m0, p0 = INTRADAY_VOL_CURVE[idx]
        m1, p1 = INTRADAY_VOL_CURVE[idx + 1]
        if m0 <= elapsed <= m1:
            frac = (elapsed - m0) / max(1e-9, float(m1 - m0))
            progress = p0 + (p1 - p0) * frac
            break

    early_warning = elapsed < 5.0
    progress = max(0.06, min(1.0, progress))
    return {
        "is_intraday": True,
        "progress": round(progress, 4),
        "elapsed_minutes": int(round(elapsed)),
        "early_warning": early_warning,
    }
