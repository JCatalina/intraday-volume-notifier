"""
离线集成测试：SQLite WAL 持久化、冷却去重、MonitorService 巡检闭环、FastAPI 全路由与令牌鉴权。
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.monitor import MonitorService
from app.realtime import RealtimeBroker
from app.server import create_app
from app.storage import Storage


class _StubAdapter:
    def fetch_batch_quotes(self, codes):
        return {
            c: {
                "code": c,
                "symbol": f"sz{c}" if c.startswith(("0", "3")) else f"sh{c}",
                "name": "宁德时代" if c == "300750" else f"标的{c}",
                "price": 255.0,
                "prev_close": 250.0,
                "open": 251.0,
                "high": 257.0,
                "low": 250.5,
                "change_pct": 2.0,
                "volume_shares": 10_000_000.0,
                "volume_hands": 100_000.0,
                "amount_wan": 250_000.0,
                "amount_yi": 25.0,
                "turnover": 2.1,
                "qq_vol_ratio": 2.3,
                "trade_date": "2026-05-18",
                "quote_time": "10:15:00",
            }
            for c in codes
        }

    def fetch_minute_series(self, code, ttl_sec=18.0):
        bars = []
        for idx, m in enumerate(range(30, 40)):
            vol = 100.0 if idx < 9 else 420.0
            px = 250.0 + idx * 0.4
            bars.append({
                "time": f"09:{m:02d}",
                "price": round(px, 2),
                "vwap": round(px - 0.2, 2),
                "pct": round((px / 250.0 - 1.0) * 100.0, 2),
                "vwap_pct": round(((px - 0.2) / 250.0 - 1.0) * 100.0, 2),
                "vol_hands": vol,
                "amount_wan": round(vol * px / 100.0, 2),
            })
        return {
            "available": True,
            "code": code,
            "symbol": f"sz{code}",
            "name": "宁德时代" if code == "300750" else f"标的{code}",
            "trade_date": "2026-05-18",
            "prev_close": 250.0,
            "source": "stub_1m",
            "bars": bars,
        }

    def fetch_prev_5d_avg_volume(self, code, today_date=None):
        return 8_000_000.0

    def fetch_active_top60(self, ttl_sec=120.0):
        return list(self.fetch_batch_quotes(["300750", "600519"]).values())


class _StubPulse:
    def get_snapshot(self, force=False, now_sh=None):
        return {
            "generated_at": "2026-05-18 10:15:00",
            "trade_date": "2026-05-18",
            "asof_time": "10:15",
            "base_day_count": 5,
            "elapsed_sec": 0.05,
            "stale": False,
            "default_symbol": "sh000001",
            "index_order": ["sh000001"],
            "cross_summary": {
                "overview": [
                    {
                        "symbol": "sh000001",
                        "name": "上证指数",
                        "short": "上证",
                        "status": "ok",
                        "today_cum_pct": 0.65,
                        "up_avg_ratio": 1.42,
                        "down_avg_ratio": 0.85,
                        "quality_ratio": 1.67,
                        "verdict": {"code": "healthy_rally", "label": "放量拉升 · 缩量回踩", "tone": "bull"},
                    }
                ],
                "headline": "测试 stub 摘要",
                "lead_symbol": "sh000001",
                "weak_symbol": "sh000001",
            },
            "indices": {
                "sh000001": {
                    "symbol": "sh000001",
                    "name": "上证指数",
                    "status": "ok",
                    "trade_date": "2026-05-18",
                    "asof_time": "10:15",
                    "base_day_count": 5,
                    "bars": [
                        {
                            "idx": 0, "time": "10:15", "open": 3200.0, "close": 3220.0, "high": 3222.0, "low": 3198.0,
                            "volume": 15000.0, "base_vol": 10000.0, "vol_ratio": 1.5, "display_ratio": 1.5,
                            "capped": False, "bar_ret_pct": 0.62, "cum_pct": 0.65, "direction": "up",
                            "style": "expand_up", "style_label": "放量拉升", "is_forming": False, "forming_note": None,
                        }
                    ],
                    "segments": [],
                    "summary": {"up_avg_ratio": 1.42, "down_avg_ratio": 0.85, "quality_ratio": 1.67},
                    "verdict": {"code": "healthy_rally", "label": "放量拉升 · 缩量回踩", "tone": "bull"},
                }
            },
        }


class TestStorageAndApi(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Storage(Path(self.tmp.name) / "notifier.db")
        self.broker = RealtimeBroker()
        self.mon = MonitorService(
            self.db,
            adapter=_StubAdapter(),
            pulse=_StubPulse(),
            broker=self.broker,
        )
        self.app = create_app(storage=self.db, monitor=self.mon, enable_background_monitor=False)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_storage_seeding_cooldown_and_secret_masking(self):
        wl = self.db.list_watchlist()
        self.assertGreaterEqual(len(wl), 8)

        # 冷却去重：同 key 在窗口内命中冷却，过期后放行
        self.assertFalse(self.db.is_in_cooldown("stock:300750:spike:up", 15, now_ts=1000.0))
        self.db.mark_cooldown("stock:300750:spike:up", now_ts=1000.0)
        self.assertTrue(self.db.is_in_cooldown("stock:300750:spike:up", 15, now_ts=1500.0))
        self.assertFalse(self.db.is_in_cooldown("stock:300750:spike:up", 15, now_ts=2000.0))

        # 通道密钥脱敏且空字段更新不覆盖原密钥
        ch = self.db.create_channel({
            "name": "测试飞书",
            "channel_type": "feishu",
            "target": "https://open.feishu.cn/open-apis/bot/v2/hook/secret-token-1234",
            "secret": "my-signing-key",
        })
        self.assertNotIn("target", ch)
        self.assertNotIn("secret", ch)
        self.assertTrue(ch["has_secret"])
        self.assertIn("****1234", ch["target_masked"])

        self.db.update_channel(ch["id"], {"enabled": False, "secret": ""})
        raw_ch = self.db.get_channel(ch["id"], mask_secrets=False)
        self.assertFalse(raw_ch["enabled"])
        self.assertEqual(raw_ch["secret"], "my-signing-key")

    def test_end_to_end_api_routes_and_sse(self):
        with TestClient(self.app) as client:
            r_health = client.get("/api/health")
            self.assertEqual(r_health.status_code, 200)
            self.assertIn(r_health.json()["status"], ("ok", "degraded"))

            r_scan = client.post("/api/scan/now?notify=true")
            self.assertEqual(r_scan.status_code, 200)
            self.assertEqual(r_scan.json()["data"]["status"], "ok")
            self.assertGreaterEqual(r_scan.json()["data"]["emitted"], 1)

            # 立刻再扫一次：相同规则在冷却窗口内不应重复告警
            r_scan2 = client.post("/api/scan/now?notify=true")
            self.assertEqual(r_scan2.json()["data"]["emitted"], 0)

            r_ov = client.get("/api/overview")
            self.assertEqual(r_ov.status_code, 200)
            self.assertGreaterEqual(len(r_ov.json()["data"]["recent_events"]), 1)

            # 添加、暂停/恢复 & 删除自选（必须在 scan 之后验证不会返回陈旧快照）
            r_add = client.post("/api/watchlist", json={"code": "000001", "group_name": "银行", "defense_price": 10.5})
            self.assertEqual(r_add.status_code, 200)
            self.assertEqual(r_add.json()["data"]["code"], "000001")
            wl_after_add = client.get("/api/watchlist").json()["data"]
            self.assertIn("000001", [x["code"] for x in wl_after_add])

            r_pause = client.post("/api/watchlist", json={"code": "300750", "enabled": False})
            self.assertEqual(r_pause.status_code, 200)
            wl_after_pause = {x["code"]: x for x in client.get("/api/watchlist").json()["data"]}
            self.assertFalse(wl_after_pause["300750"]["enabled"])
            self.assertEqual(wl_after_pause["300750"]["price_alert"], "paused")

            r_del = client.delete("/api/watchlist/300750")
            self.assertEqual(r_del.status_code, 200)
            wl_after_del = client.get("/api/watchlist").json()["data"]
            self.assertNotIn("300750", [x["code"] for x in wl_after_del])

            r_del2 = client.delete("/api/watchlist/000001")
            self.assertEqual(r_del2.status_code, 200)
            wl_after_del2 = client.get("/api/watchlist").json()["data"]
            self.assertNotIn("000001", [x["code"] for x in wl_after_del2])

            # 个股 1m 分时详情
            r_min = client.get("/api/stock/300750/minute")
            self.assertEqual(r_min.status_code, 200)
            self.assertGreaterEqual(r_min.json()["data"]["spike_count"], 1)

            # 规则更新与上下界钳位 + 非法数值拒绝 (400)
            r_rules = client.put("/api/rules", json={"cooldown_minutes": 999, "minute_spike_ratio": 3.5})
            self.assertEqual(r_rules.status_code, 200)
            self.assertEqual(r_rules.json()["data"]["cooldown_minutes"], 240)
            self.assertEqual(r_rules.json()["data"]["minute_spike_ratio"], 3.5)
            r_bad_rule = client.put("/api/rules", json={"minute_spike_ratio": "not-a-number"})
            self.assertEqual(r_bad_rule.status_code, 400)

            # 通道类型与 URL 不匹配必须被 API 拦截 (400)
            r_bad_ch = client.post("/api/channels", json={
                "name": "误选飞书的钉钉",
                "channel_type": "feishu",
                "target": "https://oapi.dingtalk.com/robot/send?access_token=abc",
            })
            self.assertEqual(r_bad_ch.status_code, 400)
            self.assertIn("钉钉机器人", r_bad_ch.json()["detail"])

            # 模拟演练 & CSV 导出 & 仅清理演练记录
            r_sim = client.post("/api/alerts/simulate", json={"symbol": "300750", "name": "宁德时代", "direction": "down"})
            self.assertEqual(r_sim.status_code, 200)
            self.assertTrue(r_sim.json()["data"]["is_simulated"])

            r_csv = client.get("/api/events/export.csv")
            self.assertEqual(r_csv.status_code, 200)
            self.assertIn("宁德时代", r_csv.text)

            r_clr = client.delete("/api/events?simulated_only=true")
            self.assertEqual(r_clr.status_code, 200)
            self.assertGreaterEqual(r_clr.json()["deleted"], 1)

            # SSE once=true 验证
            r_sse = client.get("/api/stream?once=true")
            self.assertEqual(r_sse.status_code, 200)
            self.assertIn("event: hello", r_sse.text)

            # 首页静态 HTML
            r_idx = client.get("/")
            self.assertEqual(r_idx.status_code, 200)
            self.assertIn("分时通知系统", r_idx.text)

    def test_optional_api_token_middleware(self):
        with patch.dict(os.environ, {"IVN_API_TOKEN": "super-secret-token"}):
            with TestClient(self.app) as client:
                # /api/health 始终免鉴权
                self.assertEqual(client.get("/api/health").status_code, 200)
                # 未带令牌拒绝
                self.assertEqual(client.get("/api/overview").status_code, 401)
                # 支持 X-API-Token 与 Authorization Bearer
                self.assertEqual(
                    client.get("/api/overview", headers={"X-API-Token": "super-secret-token"}).status_code,
                    200,
                )
                self.assertEqual(
                    client.get("/api/rules", headers={"Authorization": "Bearer super-secret-token"}).status_code,
                    200,
                )

    def test_monotonic_high_water_mark_tier_dedup(self):
        """验证 daily_projected_surge / index_cum_move 同日高水位阶梯去重：回落不重发，创新高才再发，且剥离内部 _dedup_* 键。"""
        saved_events = []
        orig_save = self.db.save_event

        def _capture_save(ev):
            saved_events.append(dict(ev))
            return orig_save(ev)

        def _make_daily_ev(tier: int, ratio: float):
            prefix = "stock:300750:daily_projected_surge:2026-05-18:up:t"
            return {
                "event_key": f"{prefix}{tier}",
                "_dedup_tier_prefix": prefix,
                "_dedup_tier": tier,
                "_dedup_cooldown_minutes": 1200,
                "trade_date": "2026-05-18",
                "event_time": "10:15:00",
                "scope": "stock",
                "symbol": "300750",
                "name": "宁德时代",
                "rule_type": "daily_projected_surge",
                "direction": "up",
                "severity": "warn",
                "title": f"宁德时代 全天折算爆量 {ratio:.2f}x",
                "summary": "test",
                "price": 255.0,
                "change_pct": 2.0,
                "vol_ratio": ratio,
                "amount_wan": 100000.0,
                "metrics": {"tier": tier},
            }

        self.db.update_rules({"quiet_non_trading": False, "index_cum_enabled": False, "index_pulse_enabled": False, "radar_enabled": False, "global_enabled": False, "merge_same_symbol_alerts": False})

        def _make_mock_detect(tier: int, ratio: float):
            def _fn(item, q, minute_data, avg5, rules, now_dt=None):
                snap = {"code": item["code"], "name": item.get("name", item["code"])}
                if item["code"] == "300750":
                    return snap, [_make_daily_ev(tier, ratio)]
                return snap, []
            return _fn

        with patch.object(self.db, "save_event", side_effect=_capture_save):
            # 1) 先发 t6 -> 应当入库，且内部 _dedup_* 键被剥离
            with patch("app.monitor.detect_stock_anomalies", side_effect=_make_mock_detect(6, 6.08)):
                res1 = self.mon.run_cycle(force=True, allow_notify=True)
            self.assertEqual(res1["emitted"], 1)
            self.assertFalse(any(k.startswith("_dedup_") for k in saved_events[-1].keys()))

            # 2) 回落到 t5 / t4 / t3 / t2 以及重复 t2 -> 全部必须被 t6 高水位拦截
            for tier, ratio in [(5, 5.79), (4, 4.93), (3, 3.99), (2, 2.99), (2, 2.30)]:
                with patch("app.monitor.detect_stock_anomalies", side_effect=_make_mock_detect(tier, ratio)):
                    res_drop = self.mon.run_cycle(force=True, allow_notify=True)
                self.assertEqual(res_drop["emitted"], 0, f"tier {tier} ({ratio}x) should be suppressed by t6")

            # 3) 创新高到 t7 -> 应当放行
            with patch("app.monitor.detect_stock_anomalies", side_effect=_make_mock_detect(7, 7.20)):
                res_new_high = self.mon.run_cycle(force=True, allow_notify=True)
            self.assertEqual(res_new_high["emitted"], 1)


if __name__ == "__main__":
    unittest.main()
