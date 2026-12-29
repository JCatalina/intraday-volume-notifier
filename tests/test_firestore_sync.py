"""
离线回归测试：Firestore + SQLite 双模式同步、冷启动恢复（模拟 Cloud Run 缩容重启）与故障保护。
"""
from __future__ import annotations

import copy
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.firestore_sync import FirestoreSyncClient, FirestoreSyncError
from app.storage import Storage


class _InMemoryFirestore(FirestoreSyncClient):
    """内存伪造 Firestore 客户端，精确模拟集合文档的读写、删除与重启保留。"""

    def __init__(self, store: Optional[Dict[Tuple[str, str], Dict[str, Any]]] = None, fail_get: bool = False) -> None:
        super().__init__(
            database_id="intraday-notifier-db",
            project_id="test-project",
            token_provider=lambda: ("fake-token", time.time() + 3600),
        )
        self.store: Dict[Tuple[str, str], Dict[str, Any]] = store if store is not None else {}
        self.fail_get = fail_get

    def get_doc(self, collection: str, doc_id: str) -> Optional[Dict[str, Any]]:
        if self.fail_get:
            raise FirestoreSyncError("simulated network error")
        v = self.store.get((collection, doc_id))
        return copy.deepcopy(v) if v is not None else None

    def list_docs(self, collection: str, page_size: int = 200) -> List[Tuple[str, Dict[str, Any]]]:
        if self.fail_get:
            raise FirestoreSyncError("simulated network error")
        return [(did, copy.deepcopy(val)) for (c, did), val in self.store.items() if c == collection]

    def set_doc(self, collection: str, doc_id: str, data: Dict[str, Any], retries: int = 1) -> bool:
        self.store[(collection, doc_id)] = copy.deepcopy(data)
        self._mark_ok()
        return True

    def delete_doc(self, collection: str, doc_id: str, retries: int = 1) -> bool:
        self.store.pop((collection, doc_id), None)
        self._mark_ok()
        return True


class TestFirestoreDualMode(unittest.TestCase):
    def test_cold_restart_preserves_dingtalk_watchlist_rules_cooldown_and_events(self):
        cloud_store: Dict[Tuple[str, str], Dict[str, Any]] = {}

        # 第 1 个容器实例：空 Firestore 启动 -> 自动播种默认数据
        with tempfile.TemporaryDirectory() as tmp1:
            fs1 = _InMemoryFirestore(store=cloud_store)
            db1 = Storage(Path(tmp1) / "notifier.db", sync_client=fs1)
            try:
                self.assertTrue(fs1.hydrated)
                self.assertEqual(db1.stats()["backend"], "firestore+sqlite")
                self.assertEqual(len(db1.list_watchlist()), 8)

                # 用户配置钉钉机器人 + 删掉茅台 + 新增平安银行 + 修改规则 + 写入冷却和告警
                ch = db1.create_channel({
                    "name": "钉钉盯盘群",
                    "channel_type": "dingtalk",
                    "min_severity": "warn",
                    "target": "https://oapi.dingtalk.com/robot/send?access_token=abc123",
                    "secret": "SEC_TEST_SECRET",
                })
                db1.delete_watchlist_item("600519")
                db1.upsert_watchlist_item({"code": "000001", "name": "平安银行", "group_name": "银行"})
                db1.update_rules({"cooldown_minutes": 25, "minute_spike_ratio": 3.8})
                now_ts = time.time()
                db1.mark_cooldown("stock:000001:minute_volume_spike:up", now_ts=now_ts)
                ev = db1.save_event({
                    "event_key": "stock:000001:minute_volume_spike:up",
                    "scope": "stock",
                    "symbol": "000001",
                    "name": "平安银行",
                    "rule_type": "minute_volume_spike",
                    "direction": "up",
                    "severity": "warn",
                    "title": "平安银行 1m 放量",
                    "summary": "测试持久化事件",
                    "price": 12.34,
                    "change_pct": 1.5,
                    "vol_ratio": 3.9,
                    "amount_wan": 500.0,
                })
                db1.update_event_notified(ev["id"], ["钉钉盯盘群"])
            finally:
                db1.close()

        # 模拟 Cloud Run 缩容重启：全新空本地磁盘 + 新 SQLite 文件
        with tempfile.TemporaryDirectory() as tmp2:
            fs2 = _InMemoryFirestore(store=cloud_store)
            db2 = Storage(Path(tmp2) / "notifier.db", sync_client=fs2)
            try:
                self.assertTrue(fs2.hydrated)
                # 1) 自选池：600519 保持已删除，000001 已恢复
                codes = [x["code"] for x in db2.list_watchlist()]
                self.assertNotIn("600519", codes)
                self.assertIn("000001", codes)
                self.assertEqual(len(codes), 8)

                # 2) 钉钉机器人完整恢复（含 secret）
                raw_ch = db2.get_channel(ch["id"], mask_secrets=False)
                self.assertIsNotNone(raw_ch)
                self.assertEqual(raw_ch["name"], "钉钉盯盘群")
                self.assertEqual(raw_ch["channel_type"], "dingtalk")
                self.assertEqual(raw_ch["secret"], "SEC_TEST_SECRET")

                # 3) 新增通道 ID 不冲突
                ch2 = db2.create_channel({
                    "name": "飞书备用",
                    "channel_type": "feishu",
                    "target": "https://open.feishu.cn/open-apis/bot/v2/hook/xyz",
                })
                self.assertGreater(ch2["id"], ch["id"])

                # 4) 规则与冷却状态完整恢复
                rules = db2.get_rules()
                self.assertEqual(rules["cooldown_minutes"], 25)
                self.assertEqual(rules["minute_spike_ratio"], 3.8)
                self.assertTrue(db2.is_in_cooldown("stock:000001:minute_volume_spike:up", 25, now_ts=now_ts + 60))

                # 5) 告警事件及其已推通道完整恢复
                events = db2.list_events(limit=10)
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["notified_channels"], ["钉钉盯盘群"])
            finally:
                db2.close()

    def test_hydration_failure_does_not_overwrite_cloud_store(self):
        existing_cloud = {
            ("ivn_meta", "state"): {"initialized_v1": "1"},
            ("ivn_channels", "1"): {
                "id": 1, "name": "原有钉钉", "channel_type": "dingtalk",
                "target": "https://oapi.dingtalk.com/robot/send?access_token=keep",
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            failing_fs = _InMemoryFirestore(store=existing_cloud, fail_get=True)
            db = Storage(Path(tmp) / "notifier.db", sync_client=failing_fs)
            try:
                self.assertFalse(failing_fs.hydrated)
                # 云端原有数据未被空默认种子覆盖
                self.assertIn(("ivn_channels", "1"), existing_cloud)
                self.assertEqual(existing_cloud[("ivn_channels", "1")]["name"], "原有钉钉")
            finally:
                db.close()

    def test_sqlite_only_mode_when_no_firestore_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Storage(Path(tmp) / "notifier.db")
            try:
                self.assertIsNone(db.sync_client)
                self.assertEqual(db.stats()["backend"], "sqlite")
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
