"""
8 项高 ROI 审计修复的回归测试套件：
1. IVN_API_TOKEN 前后端 Cookie 会话鉴权闭环
2. 1m / 3m / VWAP / 5m 漏报修复、午休断层过滤与交易日校验
3. post_json 自动重试 + 外部通道失败时不锁满 15m 冷却
4. Firestore 冷启动拉取失败进入只读降级、禁止回写云端
5. 个股 1m 分时新浪回退 + 缺失日期不伪造当日
6. 休市分段可打断休眠及时唤醒
7. Webhook / Bark SSRF 防护（拦截私网/环回/元数据与默认 HTTPS）
"""
from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests
from fastapi.testclient import TestClient

from app.anomaly_engine import (
    _is_contiguous_minutes,
    confirm_radar_recent_activity,
    detect_stock_anomalies,
)
from app.config import settings
from app.http_client import LightHttpClient
from app.market_data import MarketDataAdapter, parse_sina_1m_bars
from app.monitor import MonitorService
from app.notifier import NotificationDispatcher, validate_channel_target, validate_public_url
from app.pulse_engine import extract_index_pulse_anomalies
from app.realtime import RealtimeBroker
from app.server import create_app
from app.firestore_sync import FirestoreSyncError
from app.storage import Storage


class TestAuditFixes(unittest.TestCase):
    # ------------------------------------------------------------------
    # 1) IVN_API_TOKEN HttpOnly Cookie 鉴权闭环
    # ------------------------------------------------------------------
    def test_1_auth_cookie_login_access_and_logout(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Storage(Path(tmp) / "auth.db")
            try:
                app = create_app(storage=db, enable_background_monitor=False)
                with patch.dict(os.environ, {"IVN_API_TOKEN": "audit-secret-token"}):
                    with TestClient(app) as client:
                        # 未登录状态
                        st = client.get("/api/auth/status")
                        self.assertEqual(st.status_code, 200)
                        self.assertEqual(st.json(), {"status": "ok", "auth_required": True, "authenticated": False})
                        self.assertEqual(client.get("/api/rules").status_code, 401)
                        self.assertEqual(client.get("/api/events/export.csv").status_code, 401)

                        # 错误口令被拒
                        bad = client.post("/api/auth/login", json={"token": "wrong-token"})
                        self.assertEqual(bad.status_code, 401)

                        # 正确口令种入 HttpOnly Cookie
                        ok = client.post("/api/auth/login", json={"token": "audit-secret-token"})
                        self.assertEqual(ok.status_code, 200)
                        self.assertIn("ivn_session", ok.cookies)
                        self.assertIn("httponly", ok.headers.get("set-cookie", "").lower())

                        # 携带 Cookie 访问业务接口与 CSV 导出全部放行
                        st2 = client.get("/api/auth/status")
                        self.assertTrue(st2.json()["authenticated"])
                        self.assertEqual(client.get("/api/rules").status_code, 200)
                        self.assertEqual(client.get("/api/events/export.csv").status_code, 200)

                        # 登出后 Cookie 清除，再次拦截
                        out = client.post("/api/auth/logout")
                        self.assertEqual(out.status_code, 200)
                        self.assertEqual(client.get("/api/rules").status_code, 401)

            finally:
                db.close()

    # ------------------------------------------------------------------
    # 2) 1m/3m/VWAP/5m 漏报、午休断层与非当日过滤
    # ------------------------------------------------------------------
    def test_2a_previous_closed_1m_bar_spike_not_missed(self):
        # 构造 10:00..10:08，其中倒数第 2 根 10:07 放量 5x，最后一根 10:08 刚开新分钟量小
        bars = []
        for idx in range(9):
            t = f"10:{idx:02d}"
            px = 100.0 + idx * 0.05
            vol = 1000.0
            amt = 100.0
            if idx == 7:  # 10:07 刚收完的放量柱
                px = 101.2
                vol = 6000.0
                amt = 600.0
            elif idx == 8:  # 10:08 刚开 5 秒的新柱
                px = 101.25
                vol = 300.0
                amt = 30.0
            bars.append({
                "time": t,
                "price": px,
                "pct": round(px - 100.0, 2),
                "vwap": 100.2,
                "vol_hands": vol,
                "cum_vol_hands": 1000.0 * (idx + 1),
                "amount_wan": amt,
            })

        watch = {"code": "300750", "name": "宁德时代", "enabled": True}
        quote = {"code": "300750", "name": "宁德时代", "price": 101.25, "change_pct": 1.25, "trade_date": "2026-05-18"}
        m_data = {"trade_date": "2026-05-18", "bars": bars}
        rules = {
            "minute_spike_enabled": True,
            "minute_spike_ratio": 3.0,
            "minute_min_amount_wan": 300.0,
            "rapid_move_enabled": False,
            "vwap_cross_enabled": False,
            "daily_surge_enabled": False,
        }
        _, events = detect_stock_anomalies(watch, quote, m_data, None, rules, now_dt=datetime(2026, 5, 18, 10, 8, 10))
        spike_evs = [e for e in events if e["rule_type"] == "minute_volume_spike"]
        self.assertEqual(len(spike_evs), 1)
        self.assertEqual(spike_evs[0]["metrics"]["minute_time"], "10:07")

    def test_2b_lunch_break_gap_rejected_for_3m_and_vwap(self):
        self.assertTrue(_is_contiguous_minutes([{"time": "11:28"}, {"time": "11:29"}, {"time": "11:30"}]))
        self.assertFalse(_is_contiguous_minutes([{"time": "11:29"}, {"time": "11:30"}, {"time": "13:00"}, {"time": "13:01"}]))

        # 构造跨午休 11:24..11:30 + 13:00..13:01，13:00 相对 11:30 跳空 +3% 且上穿 VWAP
        times = ["11:24", "11:25", "11:26", "11:27", "11:28", "11:29", "11:30", "13:00", "13:01"]
        bars = []
        for idx, t in enumerate(times):
            is_pm = t >= "13:00"
            px = 103.5 if is_pm else 99.5
            vol = 4000.0 if is_pm else 1000.0
            amt = 500.0 if is_pm else 100.0
            bars.append({
                "time": t,
                "price": px,
                "pct": round(px - 100.0, 2),
                "vwap": 100.5,
                "vol_hands": vol,
                "cum_vol_hands": 10000.0 + idx * 1000.0,
                "amount_wan": amt,
            })

        watch = {"code": "300750", "name": "宁德时代", "enabled": True}
        quote = {"code": "300750", "price": 103.5, "change_pct": 3.5, "trade_date": "2026-05-18"}
        m_data = {"trade_date": "2026-05-18", "bars": bars}
        rules = {
            "minute_spike_enabled": False,
            "rapid_move_enabled": True,
            "rapid_move_pct": 1.5,
            "rapid_move_vol_ratio": 1.8,
            "vwap_cross_enabled": True,
            "vwap_cross_vol_ratio": 2.0,
            "minute_min_amount_wan": 300.0,
            "daily_surge_enabled": False,
        }
        _, events = detect_stock_anomalies(watch, quote, m_data, None, rules, now_dt=datetime(2026, 5, 18, 13, 1, 20))
        rule_types = [e["rule_type"] for e in events]
        self.assertNotIn("rapid_price_volume", rule_types)
        self.assertNotIn("vwap_volume_cross", rule_types)

    def test_2c_stale_trade_date_skips_alerts_and_5m_pulse_lookback(self):
        # 非当日行情不得触发个股告警
        bars = [
            {"time": f"10:{i:02d}", "price": 100.0 + (2.0 if i == 7 else 0.0), "pct": 2.0 if i == 7 else 0.0,
             "vwap": 100.0, "vol_hands": 6000.0 if i == 7 else 1000.0, "cum_vol_hands": 10000.0,
             "amount_wan": 600.0 if i == 7 else 100.0}
            for i in range(8)
        ]
        watch = {"code": "300750", "name": "宁德时代", "enabled": True, "defense_price": 105.0}
        quote = {"code": "300750", "price": 102.0, "change_pct": 2.0, "trade_date": "2026-05-15"}
        m_data = {"trade_date": "2026-05-15", "bars": bars}
        _, events = detect_stock_anomalies(watch, quote, m_data, None, {}, now_dt=datetime(2026, 5, 18, 10, 8))
        self.assertEqual(events, [])

        # 活跃雷达二次确认同样拒绝历史日期
        cand = {"symbol": "300750", "name": "宁德时代", "trade_date": "2026-05-18", "price": 102.0, "vol_ratio": 3.0}
        self.assertIsNone(confirm_radar_recent_activity(cand, m_data, {}, now_dt=datetime(2026, 5, 18, 10, 8)))

        # 5m 指数脉搏：最新槽 vol_ratio=None 时回看上一已收槽；历史日期跳过
        pulse_payload = {
            "indices": {
                "sh000001": {
                    "symbol": "sh000001",
                    "status": "ok",
                    "trade_date": "2026-05-18",
                    "base_day_count": 5,
                    "bars": [
                        {"time": "10:10", "close": 3210.0, "vol_ratio": 1.85, "bar_ret_pct": 0.42, "cum_pct": 0.50},
                        {"time": "10:15", "close": 3211.0, "vol_ratio": None, "bar_ret_pct": 0.03, "cum_pct": 0.53},
                    ],
                    "verdict": {"code": "healthy_rally", "label": "放量拉升"},
                    "summary": {"quality_ratio": 1.4},
                }
            }
        }
        evs = extract_index_pulse_anomalies(pulse_payload, {"index_pulse_ratio": 1.5, "index_pulse_min_ret_pct": 0.15}, expected_date="2026-05-18")
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["metrics"]["slot_time"], "10:10")
        # 日期不匹配返回空
        evs_stale = extract_index_pulse_anomalies(pulse_payload, {"index_pulse_ratio": 1.5, "index_pulse_min_ret_pct": 0.15}, expected_date="2026-05-19")
        self.assertEqual(evs_stale, [])

    # ------------------------------------------------------------------
    # 3) post_json 重试 + 外部通道失败不锁满 15m 冷却
    # ------------------------------------------------------------------
    def test_3a_post_json_retries_once_on_5xx_or_exception(self):
        client = LightHttpClient()
        resp_502 = MagicMock(status_code=502)
        resp_200 = MagicMock(status_code=200)
        fake_sess = MagicMock()
        fake_sess.post.side_effect = [requests.ConnectionError("boom"), resp_200]
        with patch.object(client, "session", return_value=fake_sess), patch.object(client, "reset_session"):
            r = client.post_json("https://hooks.example.com/a", {"k": "v"}, retries=1)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(fake_sess.post.call_count, 2)

        fake_sess2 = MagicMock()
        fake_sess2.post.side_effect = [resp_502, resp_200]
        with patch.object(client, "session", return_value=fake_sess2), patch.object(client, "reset_session"):
            r2 = client.post_json("https://hooks.example.com/b", {"k": "v"}, retries=1)
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(fake_sess2.post.call_count, 2)

    def test_3b_cooldown_shortened_when_all_external_channels_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Storage(Path(tmp) / "cool.db")
            try:
                # 启用一个外部通道，但模拟全部发送失败
                class _FailDispatcher:
                    def dispatch_detailed(self, ev):
                        return [], 1

                class _OnePulse:
                    def get_snapshot(self, force=False, now_sh=None):
                        return {
                            "indices": {
                                "sh000001": {
                                    "symbol": "sh000001", "status": "ok", "trade_date": "2026-05-18",
                                    "base_day_count": 5,
                                    "bars": [{"time": "10:15", "close": 3210.0, "vol_ratio": 2.0, "bar_ret_pct": 0.5, "cum_pct": 0.5}],
                                    "verdict": {"code": "healthy_rally", "label": "放量"},
                                    "summary": {"quality_ratio": 1.3},
                                }
                            },
                            "cross_summary": {"overview": []},
                        }

                class _EmptyAdapter:
                    def fetch_batch_quotes(self, codes): return {}
                    def fetch_minute_series(self, code, ttl_sec=18.0): return {"available": False, "bars": [], "trade_date": ""}
                    def fetch_prev_5d_avg_volume(self, code, today_date=None): return None
                    def fetch_active_top60(self, ttl_sec=60.0): return []
                    def fetch_market_breadth(self, ttl_sec=45.0): return None

                class _EmptyGlobal:
                    def get_snapshot(self, force=False, now_sh=None, rules=None): return {"items": [], "summary": {}}

                broker = RealtimeBroker()
                mon = MonitorService(
                    db,
                    adapter=_EmptyAdapter(),
                    pulse=_OnePulse(),
                    global_svc=_EmptyGlobal(),
                    dispatcher=_FailDispatcher(),
                    broker=broker,
                )
                with patch("app.monitor.time.time", return_value=10000.0):
                    res = mon.run_cycle(force=True, allow_notify=True, now_dt=datetime(2026, 5, 18, 10, 15, 0))
                self.assertEqual(res["emitted"], 1)
                key = "index:sh000001:index_5m_pulse:up"
                # 30 秒内仍在短冷却保护中
                self.assertTrue(db.is_in_cooldown(key, 15, now_ts=10030.0))
                # 50 秒后即解除短冷却可重试，而不是被锁满 15 分钟 (900s)
                self.assertFalse(db.is_in_cooldown(key, 15, now_ts=10050.0))
            finally:
                db.close()

    # ------------------------------------------------------------------
    # 4) Firestore 冷启动拉取失败禁止回写云端
    # ------------------------------------------------------------------
    def test_4_firestore_readonly_degraded_blocks_cloud_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_sync = MagicMock()
            fake_sync.hydrated = False
            fake_sync.get_doc.side_effect = FirestoreSyncError("firestore unreachable")
            db = Storage(Path(tmp) / "fs.db", sync_client=fake_sync)
            try:
                self.assertTrue(db.stats()["firestore_readonly_degraded"])
                db.update_rules({"cooldown_minutes": 20})
                db.upsert_watchlist_item({"code": "600519", "name": "贵州茅台"})
                db.mark_cooldown("stock:600519:test", now_ts=1234.0)
                db.save_event({
                    "event_key": "k1", "trade_date": "2026-05-18", "event_time": "10:00:00",
                    "scope": "stock", "symbol": "600519", "name": "贵州茅台", "rule_type": "minute_volume_spike",
                    "direction": "up", "severity": "warn", "title": "t", "summary": "s",
                })
                # 任何云端写入或删除方法都不得被调用
                fake_sync.set_doc.assert_not_called()
                fake_sync.delete_doc.assert_not_called()
            finally:
                db.close()

    # ------------------------------------------------------------------
    # 5) 1m 分时新浪回退与缺失日期不伪造当日
    # ------------------------------------------------------------------
    def test_5_sina_1m_fallback_and_missing_date_not_faked(self):
        sina_rows = [
            {"day": "2026-05-18 09:30:00", "open": "10.0", "high": "10.1", "low": "10.0", "close": "10.0", "volume": "50000"},
            {"day": "2026-05-18 09:31:00", "open": "10.0", "high": "10.2", "low": "10.0", "close": "10.2", "volume": "100000"},
        ]
        bars, pc, dt_str = parse_sina_1m_bars(sina_rows, prev_close=10.0)
        self.assertEqual(dt_str, "2026-05-18")
        self.assertEqual(len(bars), 2)
        self.assertEqual(bars[0]["vol_hands"], 500.0)   # 50000 股 -> 500 手
        self.assertEqual(bars[1]["vol_hands"], 1000.0)  # 100000 股 -> 1000 手

        adapter = MarketDataAdapter()
        sina_resp = MagicMock(status_code=200)
        sina_resp.json.return_value = sina_rows
        with patch("app.market_data.http_client.get", side_effect=[requests.Timeout("qq timeout"), sina_resp]):
            res = adapter.fetch_minute_series("300750", ttl_sec=0.0)
            self.assertTrue(res["available"])
            self.assertEqual(res["source"], "sina_1m")
            self.assertEqual(res["trade_date"], "2026-05-18")
            self.assertEqual(len(res["bars"]), 2)

        # 腾讯返回缺失 date 字段时不得伪造当日
        qq_no_date = MagicMock(status_code=200)
        qq_no_date.json.return_value = {
            "data": {
                "sz300750": {
                    "qt": {"sz300750": ["51", "宁德时代", "300750", "200.0", "198.0"]},
                    "data": {"date": "", "data": ["0930 200.0 100 2000000"]},
                }
            }
        }
        with patch("app.market_data.http_client.get", return_value=qq_no_date):
            res2 = adapter.fetch_minute_series("300750", ttl_sec=0.0)
            self.assertEqual(res2["trade_date"], "")

    # ------------------------------------------------------------------
    # 6) 休市分段休眠在开盘切换时立刻唤醒
    # ------------------------------------------------------------------
    def test_6_interruptible_offhours_sleep_wakes_on_session_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Storage(Path(tmp) / "loop.db")
            try:
                mon = MonitorService(db)
                # 模拟 12:59:50 进入休眠，第一次 chunk 后变为 13:00:05（已开盘）
                times = [
                    datetime(2026, 5, 18, 12, 59, 50),  # start_slot check
                    datetime(2026, 5, 18, 13, 0, 5),    # after 1st chunk -> active!
                ]
                with patch("app.monitor.now_cn", side_effect=times):
                    with patch.object(mon._stop_event, "wait", return_value=False) as mock_wait:
                        stopped = mon._wait_interruptible(600.0, chunk_sec=20.0, digest_enabled=True)
                        self.assertFalse(stopped)
                        # 只睡了 1 个 20s 分段就提前唤醒，绝非睡满 600s
                        self.assertEqual(mock_wait.call_count, 1)
                        mock_wait.assert_called_with(20.0)
            finally:
                db.close()

    # ------------------------------------------------------------------
    # 7) Webhook / Bark SSRF 防护
    # ------------------------------------------------------------------
    def test_7_ssrf_protection_blocks_private_loopback_metadata_and_http(self):
        blocked_urls = [
            "http://hooks.example.com/hook",            # 默认禁明文 HTTP
            "https://127.0.0.1/admin",
            "https://localhost:8080/api/health",
            "https://169.254.169.254/computeMetadata/v1/",
            "https://metadata.google.internal/computeMetadata/v1/",
            "https://10.0.0.1/internal",
            "https://192.168.1.10/hook",
            "https://[::1]/loopback",
        ]
        for bad_u in blocked_urls:
            with self.assertRaises(ValueError, msg=f"Expected blocked URL: {bad_u}"):
                validate_public_url(bad_u)
            with self.assertRaises(ValueError, msg=f"Expected blocked channel: {bad_u}"):
                validate_channel_target("webhook", bad_u)

        # 合法公网 HTTPS 通道通过校验（不抛异常）
        validate_channel_target("feishu", "https://open.feishu.cn/open-apis/bot/v2/hook/abc123")
        validate_channel_target("bark", "https://api.day.app/mykey")
        validate_channel_target("webhook", "https://hooks.example.com/ivn")


if __name__ == "__main__":
    unittest.main()
