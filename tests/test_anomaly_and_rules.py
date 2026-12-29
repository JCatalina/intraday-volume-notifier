"""
离线回归测试：腾讯行情与 1m 分时解析、单位换算、5 类异动规则与活跃雷达。
"""
from __future__ import annotations

import unittest
from datetime import datetime

from app.anomaly_engine import (
    annotate_minute_series,
    compute_minute_volume_baselines,
    detect_stock_anomalies,
    evaluate_active_radar,
)
from app.market_data import (
    full_symbol,
    parse_tencent_minute_rows,
    parse_tencent_quotes,
)
from app.storage import DEFAULT_RULES


def _build_minute_bars(vols, prices, prev_close=100.0):
    rows = []
    cum_v = 0.0
    cum_a = 0.0
    hh, mm = 9, 30
    for v, p in zip(vols, prices):
        cum_v += v
        cum_a += v * 100.0 * p
        rows.append(f"{hh:02d}{mm:02d} {p:.2f} {cum_v:.0f} {cum_a:.0f}")
        mm += 1
        if mm >= 60:
            hh += 1
            mm = 0
    bars, pc = parse_tencent_minute_rows(rows, prev_close=prev_close)
    return {"available": True, "prev_close": pc, "trade_date": "2026-05-18", "bars": bars}


class TestMarketDataParsers(unittest.TestCase):
    def test_full_symbol_mapping(self):
        self.assertEqual(full_symbol("600519"), "sh600519")
        self.assertEqual(full_symbol("688981"), "sh688981")
        self.assertEqual(full_symbol("300750"), "sz300750")
        self.assertEqual(full_symbol("002594"), "sz002594")
        self.assertEqual(full_symbol("830799"), "bj830799")
        self.assertEqual(full_symbol("SH600519"), "sh600519")

    def test_parse_tencent_quotes_unit_conversions(self):
        # 构造标准腾讯 ~ 分隔快照（至少 50 字段）
        parts = ["0"] * 55
        parts[1] = "宁德时代"
        parts[2] = "300750"
        parts[3] = "250.50"    # price
        parts[4] = "245.00"    # prev_close
        parts[5] = "246.00"    # open
        parts[6] = "120000"    # volume_hands (12万手 -> 12,000,000 股)
        parts[30] = "20260518103015"
        parts[32] = "2.24"     # change_pct
        parts[33] = "252.00"   # high
        parts[34] = "245.50"   # low
        parts[37] = "300000"   # amount_wan (30亿元)
        parts[38] = "1.85"     # turnover
        parts[44] = "10800.5"  # float_cap_yi
        parts[49] = "2.65"     # qq_vol_ratio
        raw = f'v_sz300750="{"~".join(parts)}";'

        parsed = parse_tencent_quotes(raw)
        self.assertIn("300750", parsed)
        q = parsed["300750"]
        self.assertEqual(q["volume_hands"], 120000.0)
        self.assertEqual(q["volume_shares"], 12000000.0)
        self.assertEqual(q["amount_wan"], 300000.0)
        self.assertEqual(q["amount_yuan"], 3000000000.0)
        self.assertAlmostEqual(q["amount_yi"], 30.0, places=3)
        self.assertEqual(q["qq_vol_ratio"], 2.65)
        self.assertEqual(q["trade_date"], "2026-05-18")
        self.assertEqual(q["quote_time"], "10:30:15")

    def test_parse_tencent_minute_rows_diff_and_vwap(self):
        rows = [
            "0930 100.00 1000 10000000",   # 1000手 * 100 * 100 = 1000万
            "0931 102.00 3000 30400000",   # 增量 2000手, 增量 2040万 -> cum vwap = 30400000 / 300000 = 101.333
            "1505 102.00 3100 31420000",   # 创业板/科创板盘后定价交易，应过滤
        ]
        bars, pc = parse_tencent_minute_rows(rows, prev_close=100.0)
        self.assertEqual(pc, 100.0)
        self.assertEqual(len(bars), 2)
        self.assertEqual(bars[0]["vol_hands"], 1000.0)
        self.assertEqual(bars[0]["amount_wan"], 1000.0)
        self.assertEqual(bars[1]["vol_hands"], 2000.0)
        self.assertEqual(bars[1]["amount_wan"], 2040.0)
        self.assertAlmostEqual(bars[1]["vwap"], 101.333, places=3)

    def test_fetch_prev_5d_avg_volume_excludes_today_and_falls_back_to_sina(self):
        from unittest.mock import MagicMock, patch
        from app.market_data import MarketDataAdapter

        adapter = MarketDataAdapter()
        qq_resp = MagicMock()
        qq_resp.json.return_value = {
            "data": {
                "sh600519": {
                    "qfqday": [
                        ["2026-05-11", "1", "1", "1", "1", "100"],
                        ["2026-05-12", "1", "1", "1", "1", "200"],
                        ["2026-05-13", "1", "1", "1", "1", "300"],
                        ["2026-05-14", "1", "1", "1", "1", "400"],
                        ["2026-05-15", "1", "1", "1", "1", "500"],
                        ["2026-05-18", "1", "1", "1", "1", "99999"],  # 当日，必须剔除
                    ]
                }
            }
        }
        with patch("app.market_data.http_client.get", return_value=qq_resp):
            avg5 = adapter.fetch_prev_5d_avg_volume("600519", today_date="2026-05-18")
        # 前5日手数均值 300 手 -> 30,000 股（绝不含当日 99999）
        self.assertAlmostEqual(avg5, 30000.0, places=2)

        # 测试 QQ 异常时回退新浪（新浪单位已是股，不乘 100）
        adapter2 = MarketDataAdapter()
        sina_resp = MagicMock()
        sina_resp.json.return_value = [
            {"day": "2026-05-13", "volume": "10000"},
            {"day": "2026-05-14", "volume": "20000"},
            {"day": "2026-05-15", "volume": "30000"},
            {"day": "2026-05-18", "volume": "9999999"},
        ]

        def fake_get(url, **kwargs):
            if "proxy.finance.qq.com" in url:
                raise RuntimeError("qq fail")
            return sina_resp

        with patch("app.market_data.http_client.get", side_effect=fake_get):
            avg_sina = adapter2.fetch_prev_5d_avg_volume("600519", today_date="2026-05-18")
        self.assertAlmostEqual(avg_sina, 20000.0, places=2)


class TestAnomalyEngineRules(unittest.TestCase):
    def test_causal_minute_baseline_excludes_0930_and_requires_5_history(self):
        # 09:30 有巨量 9000 手，不应污染后续中位基线（正常分钟量 100 手）
        vols = [9000, 100, 100, 100, 100, 100, 100, 450]
        prices = [100.0, 100.1, 100.2, 100.1, 100.2, 100.2, 100.2, 101.2]
        m = _build_minute_bars(vols, prices)
        baselines = compute_minute_volume_baselines(m["bars"])
        self.assertIsNone(baselines[0])  # 09:30 排除
        for i in range(1, 6):
            self.assertIsNone(baselines[i])  # 前 5 根非零前序不足
        self.assertEqual(baselines[6], 100.0)
        self.assertEqual(baselines[7], 100.0)

        annotated = annotate_minute_series(m["bars"], spike_ratio=3.0, min_amount_wan=300.0)
        self.assertEqual(annotated[-1]["vol_ratio_1m"], 4.5)
        self.assertEqual(annotated[-1]["anomaly"], "spike_up")

    def test_detect_all_five_stock_rules(self):
        # 构造 10 根分时：前 9 根价格位于 VWAP 下方，最后 3 根急拉且末根放量 5.2x 向上穿越 VWAP
        vols = [500, 100, 100, 100, 100, 100, 100, 220, 260, 520]
        prices = [100.5, 99.8, 99.7, 99.6, 99.5, 99.5, 99.6, 99.8, 99.9, 101.8]
        m = _build_minute_bars(vols, prices, prev_close=100.0)

        # 10:30 (60m 交易进度 = 0.37)，当前量 200万股 / 0.37 = 540.5万股 vs 前5日均量 200万股 -> 2.70x
        quote = {
            "code": "300750",
            "name": "宁德时代",
            "price": 101.8,
            "prev_close": 100.0,
            "change_pct": 1.8,
            "volume_shares": 2_000_000.0,
            "amount_wan": 20000.0,
            "amount_yi": 2.0,
            "turnover": 2.5,
            "trade_date": "2026-05-18",
            "quote_time": "10:30:00",
        }
        watch = {
            "code": "300750",
            "name": "宁德时代",
            "group_name": "核心成长",
            "enabled": True,
            "target_price": 101.5,  # 应触发 target price_guard
        }
        snap, events = detect_stock_anomalies(
            watch,
            quote,
            m,
            prev_5d_avg_shares=2_000_000.0,
            rules=dict(DEFAULT_RULES),
            now_dt=datetime(2026, 5, 18, 10, 30, 0),
        )
        rule_types = {e["rule_type"] for e in events}
        self.assertIn("minute_volume_spike", rule_types)
        self.assertIn("rapid_price_volume", rule_types)
        self.assertIn("vwap_volume_cross", rule_types)
        self.assertIn("daily_projected_surge", rule_types)
        self.assertIn("price_guard", rule_types)
        self.assertEqual(snap["price_alert"], "hit_target")
        self.assertAlmostEqual(snap["projected_daily_ratio"], 2.70, places=2)

    def test_detect_broken_defense_and_early_warning_suppresses_daily_surge(self):
        quote = {
            "code": "600519",
            "name": "贵州茅台",
            "price": 1480.0,
            "prev_close": 1500.0,
            "change_pct": -1.33,
            "volume_shares": 1_000_000.0,
            "amount_yi": 14.8,
            "trade_date": "2026-05-18",
            "quote_time": "09:32:00",
        }
        watch = {"code": "600519", "name": "贵州茅台", "enabled": True, "defense_price": 1490.0}
        snap, events = detect_stock_anomalies(
            watch,
            quote,
            None,
            prev_5d_avg_shares=2_000_000.0,
            rules=dict(DEFAULT_RULES),
            now_dt=datetime(2026, 5, 18, 9, 32, 0),  # 开盘前 5 分钟不稳定期
        )
        rule_types = {e["rule_type"] for e in events}
        self.assertNotIn("daily_projected_surge", rule_types)
        self.assertIn("price_guard", rule_types)
        self.assertEqual(snap["price_alert"], "broken_defense")

    def test_evaluate_active_radar_ranking_and_events(self):
        quotes = [
            {
                "code": "300308", "name": "中际旭创", "price": 160.0, "prev_close": 152.0,
                "open": 153.0, "high": 162.0, "low": 152.5, "change_pct": 5.26,
                "qq_vol_ratio": 3.4, "amount_yi": 18.5, "amount_wan": 185000.0, "turnover": 4.2,
                "trade_date": "2026-05-18", "quote_time": "10:25:00",
            },
            {
                "code": "600900", "name": "长江电力", "price": 29.0, "prev_close": 29.0,
                "open": 29.0, "high": 29.2, "low": 28.9, "change_pct": 0.0,
                "qq_vol_ratio": 1.05, "amount_yi": 6.0, "amount_wan": 60000.0, "turnover": 0.3,
                "trade_date": "2026-05-18", "quote_time": "10:25:00",
            },
        ]
        items, events = evaluate_active_radar(quotes, dict(DEFAULT_RULES), now_dt=datetime(2026, 5, 18, 10, 25, 0))
        self.assertEqual(items[0]["code"], "300308")
        self.assertTrue(items[0]["is_hit"])
        self.assertEqual(items[0]["tag"], "累计高量强")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["scope"], "radar")

    def test_confirm_radar_filters_stale_000837_and_sealed_002212_allows_300308(self):
        from app.anomaly_engine import confirm_radar_recent_activity

        rules = dict(DEFAULT_RULES)

        # 1) 还原 000837 秦川机床 10:28：早盘大涨累计量比 5.51x，但当下缩量横盘/微跌 -> 必须过滤
        m_000837 = _build_minute_bars(
            vols=[1000, 1000, 1000, 1000, 1000, 1000, 260, 240, 630, 520],
            prices=[15.56, 15.52, 15.57, 15.56, 15.57, 15.59, 15.53, 15.48, 15.48, 15.45],
            prev_close=14.62,
        )
        cand_000837 = {
            "event_key": "radar:000837:radar_volume_surge:up",
            "symbol": "000837",
            "name": "秦川机床",
            "scope": "radar",
            "rule_type": "radar_volume_surge",
            "direction": "up",
            "price": 15.45,
            "change_pct": 5.34,
            "vol_ratio": 5.51,
            "metrics": {"daily_cum_vol_ratio": 5.51, "amount_yi": 23.99},
        }
        self.assertIsNone(confirm_radar_recent_activity(cand_000837, m_000837, rules))

        # 2) 还原 002212 天融信 10:31：10点前已涨停封板，即使单分钟量比 10.05x 但价格 0.00% 无波动 -> 必须过滤
        m_002212 = _build_minute_bars(
            vols=[500, 100, 100, 100, 100, 100, 100, 100, 100, 1005],
            prices=[10.25] * 10,
            prev_close=9.32,
        )
        cand_002212 = {
            "event_key": "radar:002212:radar_volume_surge:up",
            "symbol": "002212",
            "name": "天融信",
            "scope": "radar",
            "rule_type": "radar_volume_surge",
            "direction": "up",
            "price": 10.25,
            "change_pct": 9.98,
            "vol_ratio": 5.77,
            "metrics": {"daily_cum_vol_ratio": 5.77, "amount_yi": 21.97},
        }
        self.assertIsNone(confirm_radar_recent_activity(cand_002212, m_002212, rules))

        # 3) 还原 300308 中际旭创 10:29：最新 1m 放量 3.73x 且涨 +0.45% -> 必须精准通过并展示实时量比
        m_300308 = _build_minute_bars(
            vols=[80, 80, 80, 80, 80, 80, 80, 200, 180, 390],
            prices=[378.0, 378.1, 379.0, 378.9, 378.5, 378.0, 377.8, 381.26, 381.17, 382.90],
            prev_close=369.0,
        )
        cand_300308 = {
            "event_key": "radar:300308:radar_volume_surge:up",
            "symbol": "300308",
            "name": "中际旭创",
            "scope": "radar",
            "rule_type": "radar_volume_surge",
            "direction": "up",
            "price": 382.90,
            "change_pct": 3.76,
            "vol_ratio": 2.95,
            "metrics": {"daily_cum_vol_ratio": 2.95, "amount_yi": 45.0},
        }
        confirmed = confirm_radar_recent_activity(cand_300308, m_300308, rules)
        self.assertIsNotNone(confirmed)
        self.assertEqual(confirmed["direction"], "up")
        self.assertIn("1m 放量拉升", confirmed["title"])
        self.assertIn("日内累计量比 2.95x", confirmed["summary"])

        # 4) 分时缺失时不盲推雷达告警
        self.assertIsNone(confirm_radar_recent_activity(cand_300308, None, rules))

    def test_daily_projected_surge_uses_daily_tier_key(self):
        quote = {
            "code": "300308", "name": "中际旭创", "price": 380.0, "prev_close": 370.0,
            "change_pct": 2.7, "volume_shares": 2_000_000.0, "amount_yi": 7.6,
            "trade_date": "2026-12-29", "quote_time": "10:30:00",
        }
        watch = {"code": "300308", "name": "中际旭创", "enabled": True}
        _, events = detect_stock_anomalies(
            watch, quote, None, prev_5d_avg_shares=2_000_000.0,
            rules=dict(DEFAULT_RULES), now_dt=datetime(2026, 12, 29, 10, 30, 0),
        )
        daily_evs = [e for e in events if e["rule_type"] == "daily_projected_surge"]
        self.assertEqual(len(daily_evs), 1)
        self.assertEqual(daily_evs[0]["event_key"], "stock:300308:daily_projected_surge:2026-12-29:t2")
        self.assertIn("日内累积折算放量", daily_evs[0]["title"])


if __name__ == "__main__":
    unittest.main()
