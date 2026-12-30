"""
离线回归测试：A 股交易日历、去 U 型累计成交曲线与五指数 5 分钟量价脉搏引擎。
"""
from __future__ import annotations

import os
import unittest
from datetime import date, datetime
from unittest.mock import patch

from app.calendar_cn import (
    SH_TZ,
    VALID_5M_SLOTS,
    estimate_intraday_volume_progress,
    get_market_session,
    is_cn_trading_day,
)
from app.market_data import parse_qq_5m_bars, parse_sina_5m_bars
from app.pulse_engine import (
    compute_volume_pulse,
    extract_index_cumulative_anomalies,
    extract_index_pulse_anomalies,
    summarize_cross_indices,
)


def _make_full_day_bars(
    day: str,
    base_price: float = 3200.0,
    base_vol: float = 10000.0,
    ret_pattern=None,
    vol_mult_pattern=None,
    count: int = 48,
):
    bars = []
    px = base_price
    for i, slot in enumerate(VALID_5M_SLOTS[:count]):
        r = ret_pattern(i, slot) if callable(ret_pattern) else 0.0
        vm = vol_mult_pattern(i, slot) if callable(vol_mult_pattern) else 1.0
        op = px
        cl = round(op * (1.0 + r), 4)
        hi = max(op, cl) * 1.0005
        lo = min(op, cl) * 0.9995
        bars.append({
            "date": day,
            "time": slot,
            "datetime": f"{day} {slot}",
            "open": op,
            "close": cl,
            "high": hi,
            "low": lo,
            "volume": round(base_vol * vm, 2),
        })
        px = cl
    return bars


class TestCalendarAndCurve(unittest.TestCase):
    def test_valid_5m_slots_count_and_boundaries(self):
        self.assertEqual(len(VALID_5M_SLOTS), 48)
        self.assertEqual(VALID_5M_SLOTS[0], "09:35")
        self.assertEqual(VALID_5M_SLOTS[23], "11:30")
        self.assertEqual(VALID_5M_SLOTS[24], "13:05")
        self.assertEqual(VALID_5M_SLOTS[-1], "15:00")

    def test_holidays_and_extra_holiday_env(self):
        self.assertFalse(is_cn_trading_day(date(2026, 10, 1)))  # 国庆
        self.assertFalse(is_cn_trading_day(date(2026, 5, 16)))  # 周六
        self.assertTrue(is_cn_trading_day(date(2026, 5, 18)))   # 周一普通工作日
        with patch.dict(os.environ, {"CN_EXTRA_HOLIDAYS": "2026-05-18"}):
            self.assertFalse(is_cn_trading_day(date(2026, 5, 18)))

    def test_market_sessions(self):
        self.assertEqual(get_market_session(datetime(2026, 5, 18, 9, 20))["code"], "call_auction")
        self.assertTrue(get_market_session(datetime(2026, 5, 18, 9, 35))["is_trading"])
        self.assertEqual(get_market_session(datetime(2026, 5, 18, 12, 0))["code"], "lunch_break")
        self.assertTrue(get_market_session(datetime(2026, 5, 18, 14, 15))["is_trading"])
        self.assertEqual(get_market_session(datetime(2026, 5, 18, 15, 2))["code"], "post_close_settle")
        self.assertEqual(get_market_session(datetime(2026, 5, 18, 16, 0))["code"], "post_close")
        self.assertEqual(get_market_session(datetime(2026, 5, 16, 10, 0))["code"], "closed_holiday")

    def test_intraday_volume_progress_curve(self):
        # 开盘首分钟应触发 early_warning 且钳位 >= 0.06
        p0 = estimate_intraday_volume_progress(datetime(2026, 5, 18, 9, 31))
        self.assertTrue(p0["is_intraday"])
        self.assertTrue(p0["early_warning"])
        self.assertGreaterEqual(p0["progress"], 0.06)

        # 午休应固定为 120m -> 0.58
        p_lunch = estimate_intraday_volume_progress(datetime(2026, 5, 18, 12, 15))
        self.assertTrue(p_lunch["is_intraday"])
        self.assertFalse(p_lunch["early_warning"])
        self.assertAlmostEqual(p_lunch["progress"], 0.58, places=3)

        # 收盘后非盘中，进度 1.0
        p_after = estimate_intraday_volume_progress(datetime(2026, 5, 18, 15, 30))
        self.assertFalse(p_after["is_intraday"])
        self.assertEqual(p_after["progress"], 1.0)


class TestPulseParsersAndMath(unittest.TestCase):
    def test_parse_qq_and_sina_5m_bars_filter_invalid_slots(self):
        qq_payload = {
            "data": {
                "sh000001": {
                    "m5": [
                        ["202605180930", "3200", "3201", "3202", "3199", "5000"],  # 09:30 非 5m 收盘槽，应过滤
                        ["202605180935", "3200", "3210", "3212", "3198", "12000"],
                        ["202605180940", "3210", "3215", "3218", "3208", "9000"],
                    ]
                }
            }
        }
        qq_bars = parse_qq_5m_bars(qq_payload, "sh000001")
        self.assertEqual(len(qq_bars), 2)
        self.assertEqual([b["time"] for b in qq_bars], ["09:35", "09:40"])

        sina_payload = [
            {"day": "2026-05-18 09:35:00", "open": "3200", "high": "3212", "low": "3198", "close": "3210", "volume": "1200000"},
            {"day": "2026-05-18 12:00:00", "open": "3210", "high": "3210", "low": "3210", "close": "3210", "volume": "0"},
            {"day": "2026-05-18 13:05:00", "open": "3210", "high": "3220", "low": "3209", "close": "3218", "volume": "950000"},
        ]
        sina_bars = parse_sina_5m_bars(sina_payload)
        self.assertEqual(len(sina_bars), 2)
        self.assertEqual([b["time"] for b in sina_bars], ["09:35", "13:05"])

    def test_de_u_baseline_and_healthy_rally_verdict(self):
        hist_days = ["2026-05-12", "2026-05-13", "2026-05-14", "2026-05-15"]
        raw = []
        # 历史 4 日基线，构造 U 型分布（开盘高、午盘低）
        for idx, d in enumerate(hist_days):
            day_scale = 0.9 + 0.1 * idx
            raw.extend(
                _make_full_day_bars(
                    d,
                    base_vol=10000.0 * day_scale,
                    vol_mult_pattern=lambda i, _s: 2.0 if i < 4 else 1.0,
                )
            )

        # 当日：上涨槽位放量 1.6x，下跌槽位缩量 0.7x -> 应诊断为 healthy_rally
        today = _make_full_day_bars(
            "2026-05-18",
            base_vol=10500.0,  # 历史 4 天 [0.9, 1.0, 1.1, 1.2] 的中位数是 1.05
            ret_pattern=lambda i, _s: 0.0025 if i % 2 == 0 else -0.0015,
            vol_mult_pattern=lambda i, _s: (2.0 if i < 4 else 1.0) * (1.6 if i % 2 == 0 else 0.7),
            count=20,
        )
        raw.extend(today)

        res = compute_volume_pulse(raw, "sh000001", now_sh=datetime(2026, 5, 18, 15, 30, tzinfo=SH_TZ))
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["base_day_count"], 4)
        self.assertEqual(res["verdict"]["code"], "healthy_rally")
        self.assertGreaterEqual(res["summary"]["up_avg_ratio"], 1.5)
        self.assertLess(res["summary"]["down_avg_ratio"], 0.8)
        self.assertGreater(res["summary"]["quality_ratio"], 1.8)

    def test_forming_bar_guards_0935_short_and_linear_scaling(self):
        hist_days = ["2026-05-13", "2026-05-14", "2026-05-15"]
        raw_hist = []
        for d in hist_days:
            raw_hist.extend(_make_full_day_bars(d, base_vol=10000.0))

        # 1) 09:35 首根在 09:33 盘中形成时：严禁线性放大，vol_ratio 必须为 None
        b0935 = _make_full_day_bars("2026-05-18", base_vol=15000.0, count=1)
        r1 = compute_volume_pulse(raw_hist + b0935, "sh000001", now_sh=datetime(2026, 5, 18, 9, 33, tzinfo=SH_TZ))
        self.assertTrue(r1["bars"][-1]["is_forming"])
        self.assertIsNone(r1["bars"][-1]["vol_ratio"])
        self.assertIn("集合竞价", r1["bars"][-1]["forming_note"])

        # 2) 09:40 槽位刚开槽 30s（09:35:30）-> <60s 样本过短，vol_ratio 必须为 None
        b2 = _make_full_day_bars("2026-05-18", base_vol=10000.0, count=2)
        r2 = compute_volume_pulse(raw_hist + b2, "sh000001", now_sh=datetime(2026, 5, 18, 9, 35, 30, tzinfo=SH_TZ))
        self.assertTrue(r2["bars"][-1]["is_forming"])
        self.assertIsNone(r2["bars"][-1]["vol_ratio"])

        # 3) 09:40 槽位已走过 150s（09:37:30），实量 10000 -> 折算 2.0x -> vol_ratio == 2.0
        r3 = compute_volume_pulse(raw_hist + b2, "sh000001", now_sh=datetime(2026, 5, 18, 9, 37, 30, tzinfo=SH_TZ))
        self.assertTrue(r3["bars"][-1]["is_forming"])
        self.assertAlmostEqual(r3["bars"][-1]["vol_ratio"], 2.0, places=2)

    def test_single_bar_glitch_smoothing_in_segments(self):
        hist_days = ["2026-05-13", "2026-05-14", "2026-05-15"]
        raw = []
        for d in hist_days:
            raw.extend(_make_full_day_bars(d, base_vol=10000.0))
        # 5 根上涨中间夹 1 根 -0.05% 微回撤（< 0.12% 阈值），应平滑合并为 1 个连续上涨波段
        rets = [0.003, 0.003, -0.0005, 0.003, 0.003]
        today = _make_full_day_bars(
            "2026-05-18",
            base_vol=13000.0,
            ret_pattern=lambda i, _s: rets[i],
            count=len(rets),
        )
        res = compute_volume_pulse(raw + today, "sh000001", now_sh=datetime(2026, 5, 18, 15, 30, tzinfo=SH_TZ))
        self.assertEqual(len(res["segments"]), 1)
        self.assertEqual(res["segments"][0]["bar_count"], 5)
        self.assertEqual(res["segments"][0]["direction"], "up")

    def test_cross_summary_and_anomaly_extraction(self):
        hist_days = ["2026-05-13", "2026-05-14", "2026-05-15"]
        base_hist = []
        for d in hist_days:
            base_hist.extend(_make_full_day_bars(d, base_vol=10000.0))

        # 最新一根 5m bar 放量 2.4x 且大涨 +0.6%
        today_spike = _make_full_day_bars(
            "2026-05-18",
            base_vol=10000.0,
            ret_pattern=lambda i, _s: 0.006 if i == 5 else 0.001,
            vol_mult_pattern=lambda i, _s: 2.4 if i == 5 else 1.0,
            count=6,
        )
        sh_res = compute_volume_pulse(base_hist + today_spike, "sh000001", now_sh=datetime(2026, 5, 18, 15, 30, tzinfo=SH_TZ))
        cross = summarize_cross_indices({"sh000001": sh_res})
        self.assertEqual(cross["lead_symbol"], "sh000001")

        events = extract_index_pulse_anomalies(
            {"indices": {"sh000001": sh_res}},
            {"index_pulse_enabled": True, "index_pulse_ratio": 1.5, "index_pulse_min_ret_pct": 0.15},
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["rule_type"], "index_5m_pulse")
        self.assertEqual(events[0]["direction"], "up")
        self.assertEqual(events[0]["severity"], "critical")

    def test_index_cumulative_move_anomalies(self):
        def _payload(cum_pct: float):
            return {
                "indices": {
                    "sz399006": {
                        "status": "ok",
                        "trade_date": "2026-12-30",
                        "verdict": {"code": "bleed_down", "label": "缩量阴跌"},
                        "bars": [
                            {
                                "time": "10:30",
                                "close": 2180.5,
                                "cum_pct": cum_pct,
                                "vol_ratio": 1.12,
                            }
                        ],
                    }
                }
            }

        rules = {"index_cum_enabled": True, "index_cum_step_pct": 1.0}
        # -0.8% 未达到 ±1.0% 阶梯
        self.assertEqual(extract_index_cumulative_anomalies(_payload(-0.8), rules), [])

        # -1.07% 命中 t1 (warn)
        ev1 = extract_index_cumulative_anomalies(_payload(-1.07), rules)
        self.assertEqual(len(ev1), 1)
        self.assertEqual(ev1[0]["rule_type"], "index_cum_move")
        self.assertEqual(ev1[0]["direction"], "down")
        self.assertEqual(ev1[0]["severity"], "warn")
        self.assertEqual(ev1[0]["_dedup_tier"], 1)
        self.assertEqual(ev1[0]["_dedup_cooldown_minutes"], 1200)
        self.assertTrue(ev1[0]["event_key"].endswith(":t1"))

        # -2.15% 命中 t2 (critical)
        ev2 = extract_index_cumulative_anomalies(_payload(-2.15), rules)
        self.assertEqual(len(ev2), 1)
        self.assertEqual(ev2[0]["severity"], "critical")
        self.assertEqual(ev2[0]["_dedup_tier"], 2)
        self.assertTrue(ev2[0]["event_key"].endswith(":t2"))

        # 关闭开关不触发
        self.assertEqual(
            extract_index_cumulative_anomalies(_payload(-2.5), {"index_cum_enabled": False, "index_cum_step_pct": 1.0}),
            [],
        )


if __name__ == "__main__":
    unittest.main()
