"""
离线回归测试：外围风向监测引擎（纳指期货 / VIX / 韩国KOSPI / 恒生科技）。
"""
from __future__ import annotations

import unittest
from datetime import datetime

from app.calendar_cn import SH_TZ
from app.global_radar import (
    GlobalRadarService,
    compute_global_summary,
    extract_global_anomalies,
    is_global_daytime_window,
    parse_qq_hk_hstech,
    parse_sina_b_kospi,
    parse_sina_hf_nq,
    parse_yahoo_chart,
)


class TestGlobalRadarParsers(unittest.TestCase):
    def test_parse_sina_hf_nq(self):
        raw = 'var hq_str_hf_NQ="28240.410,,28237.250,28238.250,28262.250,28130.250,15:50:08,28184.750,28210.750,0,1,2,2026-12-29,纳斯达克指数期货,0";'
        res = parse_sina_hf_nq(raw)
        self.assertIsNotNone(res)
        self.assertEqual(res["price"], 28240.41)
        self.assertEqual(res["prev_close"], 28184.75)
        self.assertAlmostEqual(res["change_pct"], 0.20, places=2)
        self.assertEqual(res["source"], "sina_hf")

    def test_parse_sina_b_kospi(self):
        raw = 'var hq_str_b_KOSPI="韩国KOSPI指数,5238.4400,99.35,1.93,2:27 AM,14:27:00,2026-12-29,14:32:50,5181.1800,5139.0900,5239.7700,5172.1300,0";'
        res = parse_sina_b_kospi(raw)
        self.assertIsNotNone(res)
        self.assertEqual(res["price"], 5238.44)
        self.assertEqual(res["change_pct"], 1.93)
        self.assertEqual(res["quote_date"], "2026-12-29")

    def test_parse_qq_hk_hstech(self):
        parts = ["100", "恒生科技指数", "HSTECH", "3525.650", "3495.720", "3531.740"] + ["0"] * 24 + ["2026/12/29 15:35:02", "29.930", "0.86"]
        raw = f'v_hkHSTECH="{"~".join(parts)}";'
        res = parse_qq_hk_hstech(raw)
        self.assertIsNotNone(res)
        self.assertEqual(res["price"], 3525.65)
        self.assertEqual(res["change_pct"], 0.86)
        self.assertEqual(res["quote_date"], "2026-12-29")

    def test_parse_yahoo_chart_with_and_without_volume(self):
        base_ts = 1798500000
        ts_list = [base_ts + i * 300 for i in range(10)]
        closes = [100.0, 100.1, 100.2, 100.1, 100.3, 100.2, 100.4, 100.3, 100.5, 101.2]
        vols_nq = [1000, 1100, 950, 1050, 1000, 980, 1020, 1010, 1000, 2400]
        payload_with_vol = {
            "chart": {
                "result": [{
                    "meta": {"regularMarketPrice": 101.2, "chartPreviousClose": 100.0, "regularMarketTime": ts_list[-1]},
                    "timestamp": ts_list,
                    "indicators": {"quote": [{"close": closes, "volume": vols_nq}]},
                }]
            }
        }
        nq = parse_yahoo_chart(payload_with_vol)
        self.assertIsNotNone(nq)
        self.assertTrue(nq["has_volume"])
        self.assertAlmostEqual(nq["bar_ret_pct"], 0.70, places=2)
        self.assertGreater(nq["latest_vol_ratio"], 2.0)

        payload_no_vol = {
            "chart": {
                "result": [{
                    "meta": {"regularMarketPrice": 15.4, "chartPreviousClose": 15.0, "regularMarketTime": ts_list[-1]},
                    "timestamp": ts_list,
                    "indicators": {"quote": [{"close": [15.0, 15.1, 15.0, 15.2, 15.1, 15.0, 15.1, 15.0, 14.9, 15.4], "volume": [0] * 10}]},
                }]
            }
        }
        vix = parse_yahoo_chart(payload_no_vol)
        self.assertIsNotNone(vix)
        self.assertFalse(vix["has_volume"])
        self.assertIsNone(vix["latest_vol_ratio"])


class TestGlobalRadarSummaryAndAnomalies(unittest.TestCase):
    def test_summary_line_format_warm(self):
        items = [
            {"key": "nq_futures", "status": "ok", "price": 28240.0, "change_pct": 0.15},
            {"key": "a50", "status": "ok", "price": 12650.0, "change_pct": 0.62},
            {"key": "vix", "status": "ok", "price": 15.4, "change_pct": -1.2},
            {"key": "usdcnh", "status": "ok", "price": 6.6738, "change_pct": -0.22},
            {"key": "kospi", "status": "ok", "price": 5238.44, "change_pct": 1.93},
            {"key": "hstech", "status": "ok", "price": 3525.0, "change_pct": 1.03},
        ]
        s = compute_global_summary(items)
        self.assertEqual(s["mood_label"], "外围偏暖")
        self.assertEqual(
            s["summary_line"],
            "外围风向：纳指期 +0.15% · 富时A50 +0.62% · VIX 15.4 · 离岸RMB 6.6738 · 韩国KOSPI +1.93% · 恒生科技 +1.03%（外围偏暖）",
        )

    def test_vix_inverse_and_price_only_anomalies(self):
        payload = {
            "summary": {"mood_label": "外围偏冷"},
            "items": [
                {
                    "key": "vix",
                    "status": "ok",
                    "price": 18.2,
                    "change_pct": 6.5,
                    "bar_ret_pct": 4.2,
                    "move_15m_pct": 5.8,
                    "has_volume": False,
                    "latest_vol_ratio": None,
                    "quote_date": "2026-12-29",
                    "quote_time": "10:15:00",
                },
                {
                    "key": "kospi",
                    "status": "ok",
                    "price": 5100.0,
                    "change_pct": -1.4,
                    "bar_ret_pct": -0.65,
                    "move_15m_pct": -1.1,
                    "has_volume": True,
                    "latest_vol_ratio": 2.1,
                    "quote_date": "2026-12-29",
                    "quote_time": "10:15:00",
                },
            ],
        }
        evs = extract_global_anomalies(payload, {"global_enabled": True, "global_move_pct": 0.45, "global_vix_move_pct": 3.0})
        self.assertEqual(len(evs), 2)
        vix_ev = next(e for e in evs if e["symbol"] == "VIX")
        self.assertEqual(vix_ev["direction"], "down")  # VIX飙升=避险升温=风险偏空
        self.assertIn("仅价格监测", vix_ev["summary"])
        kp_ev = next(e for e in evs if e["symbol"] == "KOSPI")
        self.assertEqual(kp_ev["direction"], "down")
        self.assertIn("2.10x", kp_ev["summary"])

    def test_daytime_window(self):
        self.assertTrue(is_global_daytime_window(datetime(2026, 12, 29, 10, 30, tzinfo=SH_TZ)))   # 周二白天
        self.assertFalse(is_global_daytime_window(datetime(2026, 12, 29, 22, 0, tzinfo=SH_TZ)))   # 周二夜间
        self.assertFalse(is_global_daytime_window(datetime(2026, 12, 27, 10, 30, tzinfo=SH_TZ)))  # 周日

    def test_anomaly_handles_none_change_pct_and_cache_recomputes_signal(self):
        payload = {
            "summary": {"mood_label": "外围中性"},
            "items": [
                {
                    "key": "vix",
                    "status": "ok",
                    "price": 16.0,
                    "change_pct": None,
                    "bar_ret_pct": 3.5,
                    "move_15m_pct": 3.5,
                    "has_volume": False,
                    "latest_vol_ratio": None,
                    "quote_date": "2026-12-29",
                    "quote_time": "10:20:00",
                },
            ],
        }
        evs = extract_global_anomalies(payload, {"global_enabled": True, "global_vix_move_pct": 3.0})
        self.assertEqual(len(evs), 1)
        self.assertIn("日内 --", evs[0]["summary"])

        svc = GlobalRadarService()
        svc._cache = {
            "generated_at": "2026-12-29 10:20:00",
            "is_daytime_window": True,
            "elapsed_sec": 0.1,
            "stale": False,
            "summary": {"mood_label": "外围中性"},
            "items": [
                {
                    "key": "nq_futures",
                    "status": "ok",
                    "price": 21500.0,
                    "change_pct": 0.3,
                    "bar_ret_pct": 0.4,
                    "move_15m_pct": 0.4,
                    "has_volume": True,
                    "signal": {"code": "calm", "label": "平稳波动", "tone": "neutral", "direction": "neutral"},
                }
            ],
        }
        import time as _t
        svc._cache_ts = _t.time()
        snap_tight = svc.get_snapshot(
            force=False,
            now_sh=datetime(2026, 12, 29, 10, 20, tzinfo=SH_TZ),
            rules={"global_move_pct": 0.35},
        )
        self.assertEqual(snap_tight["items"][0]["signal"]["code"], "surge_up")
        snap_loose = svc.get_snapshot(
            force=False,
            now_sh=datetime(2026, 12, 29, 10, 20, tzinfo=SH_TZ),
            rules={"global_move_pct": 0.8},
        )
        self.assertEqual(snap_loose["items"][0]["signal"]["code"], "calm")


if __name__ == "__main__":
    unittest.main()
