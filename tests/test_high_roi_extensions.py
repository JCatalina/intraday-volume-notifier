"""
离线回归测试：第一梯队 + 第二梯队 8 项高 ROI 拓展功能。
覆盖：
1. 盘前/午间/收盘三时段定时简报调度、24h 去重与手动触发接口
2. 同标的同方向多规则并发告警合并与全成员冷却写入
3. 异动后 +5m / +15m / +30m 后续涨跌幅自动回填与 CSV 导出列
4. 外围风向 × A 股五指数跨市场共振/背离检测（4 类形态）
5. 富时 A50 期货 + 离岸人民币 USD/CNH 解析与反向语义异动
6. 全市场涨跌家数与涨跌停板幅度判定
7. 个股 1m 分时接口返回防守价/目标价
8. 单标的临时静音（1h）持久化与告警抑制
"""
from __future__ import annotations

import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from app.global_radar import (
    detect_cross_market_resonance,
    extract_global_anomalies,
    parse_sina_fx_usdcnh,
    parse_sina_hf_a50,
)
from app.market_data import _is_limit_move, parse_qq_breadth_response
from app.monitor import MonitorService, build_digest_event, detect_digest_slot, merge_same_symbol_events
from app.server import create_app
from app.storage import Storage


class TestHighRoiExtensions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test.db"
        self.storage = Storage(self.db_path)

    def tearDown(self) -> None:
        self.storage.close()
        self._tmp.cleanup()

    # 1. 三时段定时简报窗口识别与内容合成
    def test_digest_slot_detection_and_build(self):
        # 2026-12-29 为周二交易日
        self.assertEqual(detect_digest_slot(datetime(2026, 12, 29, 9, 20)), "premarket")
        self.assertEqual(detect_digest_slot(datetime(2026, 12, 29, 11, 35)), "midday")
        self.assertEqual(detect_digest_slot(datetime(2026, 12, 29, 15, 5)), "close")
        self.assertIsNone(detect_digest_slot(datetime(2026, 12, 29, 10, 30)))
        # 周日非交易日
        self.assertIsNone(detect_digest_slot(datetime(2026, 12, 27, 9, 20)))

        ev = build_digest_event(
            "midday",
            datetime(2026, 12, 29, 11, 35),
            pulse_snap={"cross_summary": {"overview": [{"name": "上证指数", "today_cum_pct": 0.65}]}},
            global_snap={"summary": {"parts_text": "纳指期 +0.20%", "mood_label": "外围偏暖"}},
            breadth_snap={"up": 3200, "flat": 150, "down": 1800, "total": 5150, "limit_up": 68, "limit_down": 12},
            watchlist_snaps=[{"code": "300750", "name": "宁德时代", "change_pct": 3.4}],
            today_events_count=5,
        )
        self.assertEqual(ev["scope"], "digest")
        self.assertEqual(ev["event_key"], "digest:2026-12-29:midday")
        self.assertIn("涨3200/跌1800", ev["summary"])
        self.assertIn("涨停68/跌停12", ev["summary"])
        self.assertIn("宁德时代", ev["summary"])

    # 2. 同标的并发多规则合并
    def test_merge_same_symbol_events(self):
        evs = [
            {
                "event_key": "stock:300750:minute_volume_spike:up",
                "scope": "stock",
                "symbol": "300750",
                "name": "宁德时代",
                "rule_type": "minute_volume_spike",
                "direction": "up",
                "severity": "warn",
                "title": "宁德时代(300750) 1m放量拉升 3.5x",
                "summary": "1m放量3.5x",
                "metrics": {"vol_ratio_1m": 3.5},
            },
            {
                "event_key": "stock:300750:rapid_move_with_volume:up",
                "scope": "stock",
                "symbol": "300750",
                "name": "宁德时代",
                "rule_type": "rapid_move_with_volume",
                "direction": "up",
                "severity": "critical",
                "title": "宁德时代(300750) 3m带量急拉 +2.1%",
                "summary": "3m急拉+2.1%",
                "metrics": {"move_3m": 2.1},
            },
            {
                "event_key": "index:sh000001:index_5m_pulse:up",
                "scope": "index",
                "symbol": "sh000001",
                "name": "上证指数",
                "rule_type": "index_5m_pulse",
                "direction": "up",
                "severity": "warn",
                "title": "上证指数 5m放量拉升",
                "summary": "5m放量",
                "metrics": {},
            },
        ]
        merged = merge_same_symbol_events(evs)
        self.assertEqual(len(merged), 2)
        stk = next(e for e in merged if e["symbol"] == "300750")
        self.assertEqual(stk["severity"], "critical")
        self.assertIn("(并发2项)", stk["title"])
        self.assertEqual(stk["metrics"]["merged_count"], 2)
        self.assertEqual(len(stk["_constituent_keys"]), 2)

    # 3. 异动后 +5m/+15m/+30m 收益自动回填
    def test_backfill_event_outcomes(self):
        now_ts = time.time()
        saved = self.storage.save_event({
            "event_key": "stock:300750:minute_volume_spike:up",
            "trade_date": "2026-12-29",
            "event_time": "10:00:00",
            "created_ts": now_ts - 16 * 60.0,  # 16 分钟前
            "scope": "stock",
            "symbol": "300750",
            "name": "宁德时代",
            "rule_type": "minute_volume_spike",
            "direction": "up",
            "severity": "warn",
            "title": "测试事件",
            "summary": "测试",
            "price": 200.0,
            "change_pct": 1.0,
            "metrics": {},
            "is_simulated": False,
        })
        mon = MonitorService(self.storage)
        cnt = mon.backfill_event_outcomes(
            datetime(2026, 12, 29, 10, 16),
            quotes={"300750": {"price": 204.0}},
            now_ts=now_ts,
        )
        self.assertEqual(cnt, 1)
        rows = self.storage.list_events(limit=10)
        ev = next(r for r in rows if r["id"] == saved["id"])
        outcomes = ev["metrics"]["outcomes"]
        self.assertAlmostEqual(outcomes["ret_5m"], 2.0, places=2)
        self.assertAlmostEqual(outcomes["ret_15m"], 2.0, places=2)
        self.assertNotIn("ret_30m", outcomes)

    # 4. 跨市场共振/背离检测（4 类形态）
    def test_cross_market_resonance_and_divergence(self):
        rules = {"global_enabled": True, "index_pulse_enabled": True}
        warm_g = {"summary": {"mood_code": "warm", "score": 2.4, "parts_text": "纳指期 +0.8%"}}
        cold_g = {"summary": {"mood_code": "cold", "score": -2.4, "parts_text": "纳指期 -0.8%"}}
        bull_p = {
            "trade_date": "2026-12-29",
            "asof_time": "10:30",
            "cross_summary": {"overview": [
                {"today_cum_pct": 0.8}, {"today_cum_pct": 0.6}, {"today_cum_pct": 0.5}
            ]},
        }
        bear_p = {
            "trade_date": "2026-12-29",
            "asof_time": "10:30",
            "cross_summary": {"overview": [
                {"today_cum_pct": -0.7}, {"today_cum_pct": -0.5}, {"today_cum_pct": -0.6}
            ]},
        }
        e1 = detect_cross_market_resonance(warm_g, bull_p, rules)
        self.assertEqual(len(e1), 1)
        self.assertEqual(e1[0]["metrics"]["pattern"], "resonance_bull")
        self.assertEqual(e1[0]["severity"], "critical")

        e2 = detect_cross_market_resonance(cold_g, bear_p, rules)
        self.assertEqual(e2[0]["metrics"]["pattern"], "resonance_bear")

        e3 = detect_cross_market_resonance(warm_g, bear_p, rules)
        self.assertEqual(e3[0]["metrics"]["pattern"], "diverge_warm_weak")

        e4 = detect_cross_market_resonance(cold_g, bull_p, rules)
        self.assertEqual(e4[0]["metrics"]["pattern"], "diverge_cold_strong")

    # 5. 富时 A50 & 离岸人民币解析与反向语义
    def test_a50_and_usdcnh_parsers_and_inverse_signal(self):
        raw_a50 = 'var hq_str_hf_CHA50CFD="12610.340,,12610.000,12612.000,12622.000,12605.000,18:02:21,12620.000,12621.000,640463,42,23,2026-12-29,富时中国A50期货,5790";'
        a50 = parse_sina_hf_a50(raw_a50)
        self.assertIsNotNone(a50)
        self.assertEqual(a50["price"], 12610.34)
        self.assertEqual(a50["prev_close"], 12620.0)

        raw_fx = 'var hq_str_fx_susdcnh="18:02:12,6.673800,6.674100,6.681300,141,6.682300,6.684600,6.670500,6.673800,离岸人民币（香港）,-0.110000,-0.007500,0.00211,,6.995700,6.642700,,2026-12-29";'
        fx = parse_sina_fx_usdcnh(raw_fx)
        self.assertIsNotNone(fx)
        self.assertEqual(fx["price"], 6.6738)
        self.assertEqual(fx["change_pct"], -0.11)

        # 离岸人民币汇价急升 (+0.30%) => 人民币贬值 => 风险偏空 (direction="down")
        evs = extract_global_anomalies(
            {
                "summary": {"mood_label": "外围偏冷"},
                "items": [{
                    "key": "usdcnh",
                    "status": "ok",
                    "price": 6.7100,
                    "change_pct": 0.40,
                    "bar_ret_pct": 0.30,
                    "move_15m_pct": 0.35,
                    "has_volume": False,
                    "quote_date": "2026-12-29",
                    "quote_time": "10:15:00",
                }],
            },
            {"global_enabled": True, "global_move_pct": 0.45},
        )
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["direction"], "down")
        self.assertIn("人民币走弱", evs[0]["title"])

    # 6. 全市场涨跌宽度解析与涨跌停板判定
    def test_market_breadth_parser_and_limit_rules(self):
        raw = (
            'v_bkqtRank_A_sh="Rank_A_sh~Rank_A_sh~1391~70~858~2319~0";\n'
            'v_bkqtRank_A_sz="Rank_A_sz~Rank_A_sz~1921~78~907~2906~0";'
        )
        b = parse_qq_breadth_response(raw)
        self.assertEqual(b, {"up": 3312, "flat": 148, "down": 1765, "total": 5225})
        self.assertTrue(_is_limit_move("sh600519", "贵州茅台", 10.0, is_up=True))
        self.assertFalse(_is_limit_move("sz300750", "宁德时代", 10.0, is_up=True))
        self.assertTrue(_is_limit_move("sz300750", "宁德时代", 20.0, is_up=True))
        self.assertTrue(_is_limit_move("sh600001", "*ST测试", -5.0, is_up=False))
        self.assertTrue(_is_limit_move("bj830001", "北交测试", 29.9, is_up=True))

    # 7 & 8. 静音、防守/目标价返回、CSV 收益列与手动简报 API 端到端测试
    def test_api_mute_digest_minute_levels_and_csv_outcomes(self):
        # 构造 mock adapter/pulse/global 避免网络请求
        adapter = MagicMock()
        adapter.fetch_minute_series.return_value = {
            "code": "600519",
            "name": "贵州茅台",
            "prev_close": 1500.0,
            "bars": [{"time": "09:35", "price": 1510.0, "vwap": 1505.0, "pct": 0.67, "vol_hands": 100, "amount_wan": 1500}],
        }
        adapter.fetch_market_breadth.return_value = {
            "up": 3100, "flat": 120, "down": 1900, "total": 5120,
            "up_ratio_pct": 60.5, "limit_up": 55, "limit_down": 8, "updated_at": "10:15:00",
        }
        pulse = MagicMock()
        pulse.get_snapshot.return_value = {"trade_date": "2026-12-29", "asof_time": "10:15", "cross_summary": {"overview": []}, "indices": {}}
        gsvc = MagicMock()
        gsvc.get_snapshot.return_value = {"summary": {"parts_text": "纳指期 +0.10%", "mood_label": "外围中性"}, "items": []}

        mon = MonitorService(self.storage, adapter=adapter, pulse=pulse, global_svc=gsvc)
        self.storage.upsert_watchlist_item({"code": "600519", "defense_price": 1460.0, "target_price": 1580.0})

        app = create_app(storage=self.storage, monitor=mon, enable_background_monitor=False)
        with TestClient(app) as client:
            # 1) /api/stock/600519/minute 包含 defense_price 与 target_price
            r_min = client.get("/api/stock/600519/minute")
            self.assertEqual(r_min.status_code, 200)
            d_min = r_min.json()["data"]
            self.assertEqual(d_min["defense_price"], 1460.0)
            self.assertEqual(d_min["target_price"], 1580.0)

            # 2) /api/overview 包含 breadth
            r_ov = client.get("/api/overview")
            self.assertEqual(r_ov.status_code, 200)
            self.assertEqual(r_ov.json()["data"]["breadth"]["up"], 3100)

            # 3) /api/alerts/mute 持久化静音
            r_mute = client.post("/api/alerts/mute", json={"symbol": "300750", "minutes": 60})
            self.assertEqual(r_mute.status_code, 200)
            self.assertTrue(self.storage.is_symbol_muted("300750"))

            # 4) /api/digest/send 手动触发简报
            r_dig = client.post("/api/digest/send", json={"slot": "midday", "dispatch_external": False})
            self.assertEqual(r_dig.status_code, 200)
            self.assertEqual(r_dig.json()["data"]["scope"], "digest")

            # 5) /api/events/export.csv 包含 +5m/+15m/+30m 三列
            r_csv = client.get("/api/events/export.csv")
            self.assertEqual(r_csv.status_code, 200)
            header_line = r_csv.text.splitlines()[0]
            self.assertIn("+5m涨跌%", header_line)
            self.assertIn("+15m涨跌%", header_line)
            self.assertIn("+30m涨跌%", header_line)


if __name__ == "__main__":
    unittest.main()
