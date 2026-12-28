"""
离线回归测试：7 类多通道通知载荷、HMAC 签名算法、严重度过滤与单通道故障隔离。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from app.notifier import (
    NotificationDispatcher,
    build_channel_request,
    should_send_for_severity,
)
from app.storage import Storage

SAMPLE_EVENT = {
    "trade_date": "2026-05-18",
    "event_time": "10:15:00",
    "scope": "stock",
    "symbol": "300750",
    "name": "宁德时代",
    "rule_type": "minute_volume_spike",
    "direction": "up",
    "severity": "critical",
    "title": "宁德时代(300750) 1m 放量拉升 4.20x",
    "summary": "10:15 单分钟量比 4.20x，单分钟成交 1280 万",
    "price": 258.6,
    "change_pct": 3.2,
    "vol_ratio": 4.2,
    "amount_wan": 1280.0,
}


class TestNotifierChannels(unittest.TestCase):
    def test_severity_rank_filtering(self):
        self.assertTrue(should_send_for_severity("critical", "warn"))
        self.assertTrue(should_send_for_severity("warn", "warn"))
        self.assertFalse(should_send_for_severity("info", "warn"))
        self.assertFalse(should_send_for_severity("warn", "critical"))

    def test_all_seven_channel_payloads_and_signatures(self):
        ts = 1779000000

        # 1. Feishu with signing secret
        url, body, _ = build_channel_request(
            {"channel_type": "feishu", "target": "https://open.feishu.cn/open-apis/bot/v2/hook/abc", "secret": "fs_sec"},
            SAMPLE_EVENT,
            ts=ts,
        )
        self.assertEqual(body["msg_type"], "interactive")
        self.assertEqual(body["card"]["header"]["template"], "red")
        self.assertEqual(body["timestamp"], str(ts))
        self.assertTrue(body["sign"])

        # 2. DingTalk with HMAC query sign
        url, body, _ = build_channel_request(
            {"channel_type": "dingtalk", "target": "https://oapi.dingtalk.com/robot/send?access_token=tok", "secret": "SEC123"},
            SAMPLE_EVENT,
            ts=ts,
        )
        self.assertIn(f"&timestamp={ts * 1000}&sign=", url)
        self.assertEqual(body["msgtype"], "markdown")

        # 3. WeCom
        url, body, _ = build_channel_request(
            {"channel_type": "wecom", "target": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k1"},
            SAMPLE_EVENT,
            ts=ts,
        )
        self.assertEqual(body["msgtype"], "markdown")
        self.assertIn("客观分时量能监测信号", body["markdown"]["content"])

        # 4. ServerChan (bare SendKey expansion)
        url, body, _ = build_channel_request({"channel_type": "serverchan", "target": "SCT123456"}, SAMPLE_EVENT, ts=ts)
        self.assertEqual(url, "https://sctapi.ftqq.com/SCT123456.send")
        self.assertLessEqual(len(body["title"]), 32)

        # 5. Bark
        url, body, _ = build_channel_request({"channel_type": "bark", "target": "https://api.day.app/mykey/"}, SAMPLE_EVENT, ts=ts)
        self.assertEqual(url, "https://api.day.app/mykey")
        self.assertEqual(body["level"], "timeSensitive")

        # 6. Telegram
        url, body, _ = build_channel_request(
            {"channel_type": "telegram", "target": "123456:ABCDEF", "secret": "-100999888"},
            SAMPLE_EVENT,
            ts=ts,
        )
        self.assertEqual(url, "https://api.telegram.org/bot123456:ABCDEF/sendMessage")
        self.assertEqual(body["chat_id"], "-100999888")

        # 7. Generic Webhook with HMAC-SHA256 verification
        url, body, headers = build_channel_request(
            {"channel_type": "webhook", "target": "https://hooks.example.com/ivn", "secret": "wh_secret"},
            SAMPLE_EVENT,
            ts=ts,
        )
        raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        expected_sig = hmac.new(b"wh_secret", raw, hashlib.sha256).hexdigest()
        self.assertEqual(headers["X-Signature-SHA256"], expected_sig)

    def test_dispatcher_isolates_failures_and_records_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Storage(Path(tmp) / "test.db")
            try:
                c1 = db.create_channel({
                    "name": "坏通道",
                    "channel_type": "wecom",
                    "min_severity": "warn",
                    "target": "https://bad.example.com/hook",
                })
                c2 = db.create_channel({
                    "name": "好通道",
                    "channel_type": "feishu",
                    "min_severity": "warn",
                    "target": "https://good.example.com/hook",
                })
                c3 = db.create_channel({
                    "name": "仅强异动通道",
                    "channel_type": "bark",
                    "min_severity": "critical",
                    "target": "https://api.day.app/testkey",
                })

                def fake_post(url, payload, headers=None, timeout=None):
                    if "bad.example.com" in url:
                        raise RuntimeError("connection timeout")
                    resp = MagicMock()
                    resp.status_code = 200
                    resp.text = "ok"
                    return resp

                dispatcher = NotificationDispatcher(db)
                warn_event = dict(SAMPLE_EVENT, severity="warn")
                with patch("app.notifier.http_client.post_json", side_effect=fake_post):
                    sent = dispatcher.dispatch(warn_event)

                self.assertEqual(sent, ["好通道"])
                # c1 应记录异常但不影响 c2
                ch1 = db.get_channel(c1["id"], mask_secrets=True)
                ch2 = db.get_channel(c2["id"], mask_secrets=True)
                ch3 = db.get_channel(c3["id"], mask_secrets=True)
                self.assertIn("异常", ch1["last_status"])
                self.assertIn("OK", ch2["last_status"])
                self.assertEqual(ch3["last_status"], "")
            finally:
                db.close()

    def test_host_guard_circuit_breaker_and_webhook_body_hmac_match(self):
        from app.http_client import CircuitOpenError, HostGuard, LightHttpClient

        guard = HostGuard(failure_threshold=2, recovery_timeout=10.0)
        for _ in range(2):
            with self.assertRaises(RuntimeError):
                with guard.guard("https://qt.gtimg.cn/q=sh600519"):
                    raise RuntimeError("boom")
        with self.assertRaises(CircuitOpenError):
            with guard.guard("https://qt.gtimg.cn/q=sh600519"):
                pass
        snap = guard.snapshot()
        self.assertEqual(snap["qt.gtimg.cn"]["status"], "down")

        # 验证 post_json 发送的原始字节与 build_channel_request 计算的 HMAC-SHA256 完全一致
        url, body, headers = build_channel_request(
            {"channel_type": "webhook", "target": "https://hooks.example.com/ivn", "secret": "s3cr3t"},
            SAMPLE_EVENT,
            ts=1779000001,
        )
        captured = {}

        def fake_post(u, data=None, headers=None, timeout=None):
            captured["data"] = data
            captured["headers"] = headers
            resp = MagicMock()
            resp.status_code = 200
            return resp

        client = LightHttpClient()
        with patch.object(client.session(), "post", side_effect=fake_post):
            client.post_json(url, body, headers=headers)
        actual_sig = hmac.new(b"s3cr3t", captured["data"], hashlib.sha256).hexdigest()
        self.assertEqual(actual_sig, captured["headers"]["X-Signature-SHA256"])


if __name__ == "__main__":
    unittest.main()
