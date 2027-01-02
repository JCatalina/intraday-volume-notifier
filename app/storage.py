"""
SQLite (WAL 模式) 持久化存储层：
管理自选盯盘标的、告警规则配置、多通道通知配置、异动历史事件与重启不丢失的冷却状态。
纯标准库 sqlite3 实现，单文件占用 < 2 MiB，零外部数据库依赖。
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.calendar_cn import now_cn
from app.config import mask_secret, settings
from app.firestore_sync import (
    COLL_CHANNELS,
    COLL_COOLDOWNS,
    COLL_EVENTS,
    COLL_META,
    COLL_SETTINGS,
    COLL_WATCHLIST,
    FirestoreSyncClient,
    FirestoreSyncError,
    cooldown_doc_id,
)

logger = logging.getLogger(__name__)

DEFAULT_WATCHLIST: List[Dict[str, Any]] = [
    {"code": "600519", "name": "贵州茅台", "group_name": "核心蓝筹", "note": "权重风向标"},
    {"code": "300750", "name": "宁德时代", "group_name": "核心成长", "note": "创业板权重"},
    {"code": "002594", "name": "比亚迪", "group_name": "核心成长", "note": "新能源整车龙头"},
    {"code": "300059", "name": "东方财富", "group_name": "市场人气", "note": "金融科技情绪锚"},
    {"code": "300308", "name": "中际旭创", "group_name": "科技主线", "note": "算力容量核心"},
    {"code": "002475", "name": "立讯精密", "group_name": "科技主线", "note": "消费电子中军"},
    {"code": "600900", "name": "长江电力", "group_name": "红利防守", "note": "低波防守锚"},
    {"code": "601899", "name": "紫金矿业", "group_name": "周期资源", "note": "有色资源龙头"},
]

DEFAULT_RULES: Dict[str, Any] = {
    "index_pulse_enabled": True,
    "index_pulse_ratio": 1.50,
    "index_pulse_min_ret_pct": 0.15,
    "index_cum_enabled": True,
    "index_cum_step_pct": 1.00,
    "minute_spike_enabled": True,
    "minute_spike_ratio": 2.50,
    "minute_min_amount_wan": 300.0,
    "rapid_move_enabled": True,
    "rapid_move_pct": 1.00,
    "rapid_move_vol_ratio": 1.80,
    "daily_surge_enabled": True,
    "daily_proj_ratio": 2.00,
    "daily_min_amount_yi": 1.0,
    "vwap_cross_enabled": True,
    "vwap_cross_vol_ratio": 2.00,
    "radar_enabled": True,
    "radar_min_ratio": 2.20,
    "radar_min_amount_yi": 3.0,
    "cooldown_minutes": 15,
    "quiet_non_trading": True,
    "poll_interval_sec": 25,
    "global_enabled": True,
    "global_move_pct": 0.45,
    "global_vix_move_pct": 3.0,
    "digest_enabled": True,
    "merge_same_symbol_alerts": True,
}

SUPPORTED_CHANNEL_TYPES = (
    "feishu",
    "dingtalk",
    "wecom",
    "serverchan",
    "bark",
    "telegram",
    "webhook",
)


def normalize_stock_code(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    m = re.search(r"(\d{6})", s)
    return m.group(1) if m else ""


class Storage:
    """线程安全 SQLite 存储（WAL 模式 + 单连接串行锁，极低内存占用）。"""

    def __init__(
        self,
        db_path: Optional[Path] = None,
        *,
        sync_client: Optional[FirestoreSyncClient] = None,
    ) -> None:
        self.db_path = Path(db_path) if db_path is not None else settings.db_path
        self.sync_client: Optional[FirestoreSyncClient] = (
            sync_client if sync_client is not None else FirestoreSyncClient.from_env()
        )
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=15.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA temp_store=MEMORY;")
            conn.execute("PRAGMA cache_size=-2000;")  # ~2 MiB page cache cap
            self._conn = conn
        return self._conn

    def _can_sync_cloud(self) -> bool:
        """仅当 Firestore 冷启动恢复成功后才允许回写云端，防止降级本地种子覆盖云端真实配置。"""
        return bool(self.sync_client is not None and self.sync_client.hydrated)

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    def _seed_local_defaults(self, conn: sqlite3.Connection) -> str:
        now_s = now_cn().strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            "INSERT OR REPLACE INTO settings_kv(key, value, updated_at) VALUES (?, ?, ?)",
            ("rules", json.dumps(DEFAULT_RULES, ensure_ascii=False), now_s),
        )
        for item in DEFAULT_WATCHLIST:
            conn.execute(
                """
                INSERT OR IGNORE INTO watchlist
                (code, name, group_name, enabled, note, created_at, updated_at)
                VALUES (?, ?, ?, 1, ?, ?, ?)
                """,
                (item["code"], item["name"], item["group_name"], item["note"], now_s, now_s),
            )
        conn.execute(
            "INSERT OR REPLACE INTO settings_kv(key, value, updated_at) VALUES (?, ?, ?)",
            ("initialized_v1", "1", now_s),
        )
        return now_s

    def _hydrate_from_firestore(self, conn: sqlite3.Connection) -> None:
        """冷启动从 Firestore 恢复全部配置与近期状态到 SQLite；空库时上传默认种子。"""
        assert self.sync_client is not None
        meta = self.sync_client.get_doc(COLL_META, "state")
        now_s = now_cn().strftime("%Y-%m-%d %H:%M:%S")

        if meta is None:
            # 首次在全新空 Firestore 上启动：写入本地默认规则/自选并同步至云端
            self._seed_local_defaults(conn)
            conn.commit()
            self.sync_client.set_doc(COLL_SETTINGS, "rules", dict(DEFAULT_RULES))
            for item in self.list_watchlist():
                self.sync_client.set_doc(COLL_WATCHLIST, item["code"], item)
            self.sync_client.set_doc(COLL_META, "state", {"initialized_v1": "1", "seeded_at": now_s})
            self.sync_client.hydrated = True
            logger.info("Firestore empty: seeded default rules and %d watchlist items", len(DEFAULT_WATCHLIST))
            return

        # Firestore 已有权威数据：以云端为准重建本地 SQLite 视图
        rules_doc = self.sync_client.get_doc(COLL_SETTINGS, "rules")
        wl_docs = self.sync_client.list_docs(COLL_WATCHLIST)
        ch_docs = self.sync_client.list_docs(COLL_CHANNELS)
        cd_docs = self.sync_client.list_docs(COLL_COOLDOWNS)
        ev_docs = self.sync_client.list_docs(COLL_EVENTS)

        conn.execute("DELETE FROM watchlist")
        conn.execute("DELETE FROM notify_channels")
        conn.execute("DELETE FROM cooldowns")
        conn.execute("DELETE FROM alert_events")

        merged_rules = dict(DEFAULT_RULES)
        if isinstance(rules_doc, dict):
            merged_rules.update(rules_doc)
        conn.execute(
            "INSERT OR REPLACE INTO settings_kv(key, value, updated_at) VALUES (?, ?, ?)",
            ("rules", json.dumps(merged_rules, ensure_ascii=False), now_s),
        )

        for _doc_id, item in wl_docs:
            code = normalize_stock_code(item.get("code") or _doc_id)
            if not code:
                continue
            conn.execute(
                """
                INSERT OR REPLACE INTO watchlist (
                    code, name, group_name, enabled,
                    minute_spike_ratio, minute_min_amount_wan, daily_proj_ratio,
                    defense_price, target_price, note, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    code,
                    str(item.get("name") or ""),
                    str(item.get("group_name") or "默认自选"),
                    1 if item.get("enabled", True) else 0,
                    item.get("minute_spike_ratio"),
                    item.get("minute_min_amount_wan"),
                    item.get("daily_proj_ratio"),
                    item.get("defense_price"),
                    item.get("target_price"),
                    str(item.get("note") or ""),
                    str(item.get("created_at") or now_s),
                    str(item.get("updated_at") or now_s),
                ),
            )

        max_ch_id = 0
        for doc_id, ch in ch_docs:
            cid = int(ch.get("id") or doc_id)
            max_ch_id = max(max_ch_id, cid)
            extra_obj = ch.get("extra") if isinstance(ch.get("extra"), dict) else {}
            conn.execute(
                """
                INSERT OR REPLACE INTO notify_channels (
                    id, name, channel_type, enabled, min_severity,
                    target, secret, extra_json, last_status, last_sent_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    str(ch.get("name") or ""),
                    str(ch.get("channel_type") or "webhook"),
                    1 if ch.get("enabled", True) else 0,
                    str(ch.get("min_severity") or "warn"),
                    str(ch.get("target") or ""),
                    str(ch.get("secret") or ""),
                    json.dumps(extra_obj, ensure_ascii=False),
                    str(ch.get("last_status") or ""),
                    str(ch.get("last_sent_at") or ""),
                    str(ch.get("created_at") or now_s),
                    str(ch.get("updated_at") or now_s),
                ),
            )

        cd_cutoff = time.time() - 2 * 86400.0
        for _doc_id, cd in cd_docs:
            dk = str(cd.get("dedup_key") or "")
            last_ts = float(cd.get("last_ts") or 0.0)
            if not dk or last_ts < cd_cutoff:
                continue
            conn.execute(
                "INSERT OR REPLACE INTO cooldowns(dedup_key, last_ts, last_time) VALUES (?, ?, ?)",
                (dk, last_ts, str(cd.get("last_time") or now_s)),
            )

        ev_rows = sorted(
            (ev for _doc_id, ev in ev_docs if isinstance(ev, dict)),
            key=lambda x: float(x.get("created_ts") or 0.0),
            reverse=True,
        )[:120]
        max_ev_id = 0
        for ev in ev_rows:
            eid = int(ev.get("id") or 0)
            if eid <= 0:
                continue
            max_ev_id = max(max_ev_id, eid)
            metrics = ev.get("metrics") if isinstance(ev.get("metrics"), dict) else {}
            notified = ev.get("notified_channels") if isinstance(ev.get("notified_channels"), list) else []
            conn.execute(
                """
                INSERT OR REPLACE INTO alert_events (
                    id, event_key, trade_date, event_time, created_ts,
                    scope, symbol, name, rule_type, direction, severity,
                    title, summary, price, change_pct, vol_ratio, amount_wan,
                    metrics_json, notified_channels, is_simulated
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    eid,
                    str(ev.get("event_key") or ""),
                    str(ev.get("trade_date") or ""),
                    str(ev.get("event_time") or ""),
                    float(ev.get("created_ts") or 0.0),
                    str(ev.get("scope") or "stock"),
                    str(ev.get("symbol") or ""),
                    str(ev.get("name") or ""),
                    str(ev.get("rule_type") or ""),
                    str(ev.get("direction") or "neutral"),
                    str(ev.get("severity") or "warn"),
                    str(ev.get("title") or ""),
                    str(ev.get("summary") or ""),
                    ev.get("price"),
                    ev.get("change_pct"),
                    ev.get("vol_ratio"),
                    ev.get("amount_wan"),
                    json.dumps(metrics, ensure_ascii=False),
                    json.dumps(notified, ensure_ascii=False),
                    1 if ev.get("is_simulated") else 0,
                ),
            )

        if max_ch_id > 0:
            conn.execute(
                "INSERT OR REPLACE INTO sqlite_sequence(name, seq) VALUES ('notify_channels', ?)",
                (max_ch_id,),
            )
        if max_ev_id > 0:
            conn.execute(
                "INSERT OR REPLACE INTO sqlite_sequence(name, seq) VALUES ('alert_events', ?)",
                (max_ev_id,),
            )
        conn.execute(
            "INSERT OR REPLACE INTO settings_kv(key, value, updated_at) VALUES (?, ?, ?)",
            ("initialized_v1", "1", now_s),
        )
        conn.commit()
        self.sync_client.hydrated = True
        logger.info(
            "Hydrated from Firestore (%s): %d watchlist, %d channels, %d events",
            self.sync_client.database_id,
            len(wl_docs),
            len(ch_docs),
            len(ev_rows),
        )

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS watchlist (
                    code TEXT PRIMARY KEY,
                    name TEXT NOT NULL DEFAULT '',
                    group_name TEXT NOT NULL DEFAULT '默认自选',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    minute_spike_ratio REAL,
                    minute_min_amount_wan REAL,
                    daily_proj_ratio REAL,
                    defense_price REAL,
                    target_price REAL,
                    note TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS settings_kv (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS notify_channels (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    channel_type TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    min_severity TEXT NOT NULL DEFAULT 'warn',
                    target TEXT NOT NULL,
                    secret TEXT NOT NULL DEFAULT '',
                    extra_json TEXT NOT NULL DEFAULT '{}',
                    last_status TEXT NOT NULL DEFAULT '',
                    last_sent_at TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS alert_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_key TEXT NOT NULL,
                    trade_date TEXT NOT NULL,
                    event_time TEXT NOT NULL,
                    created_ts REAL NOT NULL,
                    scope TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    name TEXT NOT NULL,
                    rule_type TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    title TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    price REAL,
                    change_pct REAL,
                    vol_ratio REAL,
                    amount_wan REAL,
                    metrics_json TEXT NOT NULL DEFAULT '{}',
                    notified_channels TEXT NOT NULL DEFAULT '[]',
                    is_simulated INTEGER NOT NULL DEFAULT 0
                );

                CREATE INDEX IF NOT EXISTS idx_events_created_ts ON alert_events(created_ts DESC);
                CREATE INDEX IF NOT EXISTS idx_events_trade_date ON alert_events(trade_date DESC);
                CREATE INDEX IF NOT EXISTS idx_events_symbol ON alert_events(symbol);

                CREATE TABLE IF NOT EXISTS cooldowns (
                    dedup_key TEXT PRIMARY KEY,
                    last_ts REAL NOT NULL,
                    last_time TEXT NOT NULL
                );
                """
            )
            if self.sync_client is not None:
                try:
                    self._hydrate_from_firestore(conn)
                    return
                except FirestoreSyncError as exc:
                    logger.warning("Firestore hydration failed, falling back to local SQLite seed: %s", exc)
            row = conn.execute("SELECT value FROM settings_kv WHERE key='initialized_v1'").fetchone()
            if row is None:
                self._seed_local_defaults(conn)
            conn.commit()

    # ------------------------------------------------------------------
    # 规则配置
    # ------------------------------------------------------------------
    def get_rules(self) -> Dict[str, Any]:
        with self._lock:
            row = self._connect().execute("SELECT value FROM settings_kv WHERE key='rules'").fetchone()
        merged = dict(DEFAULT_RULES)
        if row:
            try:
                saved = json.loads(row["value"])
                if isinstance(saved, dict):
                    merged.update(saved)
            except Exception:
                pass
        return merged

    def update_rules(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        cur = self.get_rules()
        bounds: Dict[str, Tuple[type, Optional[float], Optional[float]]] = {
            "index_pulse_enabled": (bool, None, None),
            "index_pulse_ratio": (float, 1.1, 6.0),
            "index_pulse_min_ret_pct": (float, 0.02, 5.0),
            "index_cum_enabled": (bool, None, None),
            "index_cum_step_pct": (float, 0.3, 5.0),
            "minute_spike_enabled": (bool, None, None),
            "minute_spike_ratio": (float, 1.5, 15.0),
            "minute_min_amount_wan": (float, 10.0, 50000.0),
            "rapid_move_enabled": (bool, None, None),
            "rapid_move_pct": (float, 0.5, 9.0),
            "rapid_move_vol_ratio": (float, 1.1, 10.0),
            "daily_surge_enabled": (bool, None, None),
            "daily_proj_ratio": (float, 1.2, 10.0),
            "daily_min_amount_yi": (float, 0.1, 200.0),
            "vwap_cross_enabled": (bool, None, None),
            "vwap_cross_vol_ratio": (float, 1.2, 10.0),
            "radar_enabled": (bool, None, None),
            "radar_min_ratio": (float, 1.2, 10.0),
            "radar_min_amount_yi": (float, 0.5, 200.0),
            "cooldown_minutes": (int, 1, 240),
            "quiet_non_trading": (bool, None, None),
            "poll_interval_sec": (int, 10, 300),
            "global_enabled": (bool, None, None),
            "global_move_pct": (float, 0.1, 5.0),
            "global_vix_move_pct": (float, 0.5, 20.0),
            "digest_enabled": (bool, None, None),
            "merge_same_symbol_alerts": (bool, None, None),
        }
        for k, (typ, lo, hi) in bounds.items():
            if k not in patch or patch[k] is None:
                continue
            val = patch[k]
            if typ is bool:
                cur[k] = bool(val)
            elif typ is int:
                try:
                    fv = float(val)
                except (TypeError, ValueError):
                    raise ValueError(f"规则参数 {k} 必须为有效整数")
                if not math.isfinite(fv):
                    raise ValueError(f"规则参数 {k} 必须为有限数值")
                iv = int(round(fv))
                if lo is not None:
                    iv = max(int(lo), iv)
                if hi is not None:
                    iv = min(int(hi), iv)
                cur[k] = iv
            elif typ is float:
                try:
                    fv = float(val)
                except (TypeError, ValueError):
                    raise ValueError(f"规则参数 {k} 必须为有效数字")
                if not math.isfinite(fv):
                    raise ValueError(f"规则参数 {k} 必须为有限数值")
                if lo is not None:
                    fv = max(float(lo), fv)
                if hi is not None:
                    fv = min(float(hi), fv)
                cur[k] = round(fv, 3)

        now_s = now_cn().strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            conn = self._connect()
            conn.execute(
                "INSERT OR REPLACE INTO settings_kv(key, value, updated_at) VALUES (?, ?, ?)",
                ("rules", json.dumps(cur, ensure_ascii=False), now_s),
            )
            conn.commit()
        if self._can_sync_cloud():
            self.sync_client.set_doc(COLL_SETTINGS, "rules", cur)
        return cur

    # ------------------------------------------------------------------
    # 自选盯盘标的
    # ------------------------------------------------------------------
    def list_watchlist(self, enabled_only: bool = False) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM watchlist"
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY created_at ASC, code ASC"
        with self._lock:
            rows = self._connect().execute(sql).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["enabled"] = bool(d["enabled"])
            out.append(d)
        return out

    def get_watchlist_item(self, code: str) -> Optional[Dict[str, Any]]:
        norm = normalize_stock_code(code)
        if not norm:
            return None
        with self._lock:
            row = self._connect().execute("SELECT * FROM watchlist WHERE code = ?", (norm,)).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["enabled"] = bool(d["enabled"])
        return d

    def upsert_watchlist_item(self, item: Dict[str, Any]) -> Dict[str, Any]:
        code = normalize_stock_code(item.get("code"))
        if not code or len(code) != 6:
            raise ValueError("请输入有效的 6 位 A 股证券代码")
        existing = self.get_watchlist_item(code)
        now_s = now_cn().strftime("%Y-%m-%d %H:%M:%S")

        def _opt_pos_float(key: str, default: Optional[float] = None) -> Optional[float]:
            if key not in item:
                return default
            raw = item.get(key)
            if raw is None or str(raw).strip() == "":
                return None
            try:
                v = float(raw)
            except (TypeError, ValueError):
                raise ValueError(f"字段 {key} 必须为有效数字")
            if not math.isfinite(v):
                raise ValueError(f"字段 {key} 必须为有限数值")
            return round(v, 3) if v > 0 else None

        name = str(item.get("name") if "name" in item else (existing["name"] if existing else "")).strip()[:24]
        group_name = str(
            item.get("group_name") if "group_name" in item else (existing["group_name"] if existing else "默认自选")
        ).strip()[:20] or "默认自选"
        enabled = bool(item["enabled"]) if "enabled" in item else (existing["enabled"] if existing else True)
        note = str(item.get("note") if "note" in item else (existing["note"] if existing else "")).strip()[:120]

        minute_spike_ratio = _opt_pos_float(
            "minute_spike_ratio", existing["minute_spike_ratio"] if existing else None
        )
        minute_min_amount_wan = _opt_pos_float(
            "minute_min_amount_wan", existing["minute_min_amount_wan"] if existing else None
        )
        daily_proj_ratio = _opt_pos_float("daily_proj_ratio", existing["daily_proj_ratio"] if existing else None)
        defense_price = _opt_pos_float("defense_price", existing["defense_price"] if existing else None)
        target_price = _opt_pos_float("target_price", existing["target_price"] if existing else None)
        created_at = existing["created_at"] if existing else now_s

        with self._lock:
            conn = self._connect()
            conn.execute(
                """
                INSERT INTO watchlist (
                    code, name, group_name, enabled,
                    minute_spike_ratio, minute_min_amount_wan, daily_proj_ratio,
                    defense_price, target_price, note, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(code) DO UPDATE SET
                    name=excluded.name,
                    group_name=excluded.group_name,
                    enabled=excluded.enabled,
                    minute_spike_ratio=excluded.minute_spike_ratio,
                    minute_min_amount_wan=excluded.minute_min_amount_wan,
                    daily_proj_ratio=excluded.daily_proj_ratio,
                    defense_price=excluded.defense_price,
                    target_price=excluded.target_price,
                    note=excluded.note,
                    updated_at=excluded.updated_at
                """,
                (
                    code,
                    name,
                    group_name,
                    1 if enabled else 0,
                    minute_spike_ratio,
                    minute_min_amount_wan,
                    daily_proj_ratio,
                    defense_price,
                    target_price,
                    note,
                    created_at,
                    now_s,
                ),
            )
            conn.commit()
        res = self.get_watchlist_item(code)
        assert res is not None
        if self._can_sync_cloud():
            self.sync_client.set_doc(COLL_WATCHLIST, code, res)
        return res

    def update_stock_name_if_empty(self, code: str, name: str) -> None:
        norm = normalize_stock_code(code)
        clean = str(name or "").strip()[:24]
        if not norm or not clean:
            return
        changed = False
        with self._lock:
            conn = self._connect()
            cur = conn.execute(
                "UPDATE watchlist SET name = ? WHERE code = ? AND (name = '' OR name = code)",
                (clean, norm),
            )
            changed = cur.rowcount > 0
            conn.commit()
        if changed and self._can_sync_cloud():
            item = self.get_watchlist_item(norm)
            if item is not None:
                self.sync_client.set_doc(COLL_WATCHLIST, norm, item)

    def delete_watchlist_item(self, code: str) -> bool:
        norm = normalize_stock_code(code)
        if not norm:
            return False
        with self._lock:
            conn = self._connect()
            cur = conn.execute("DELETE FROM watchlist WHERE code = ?", (norm,))
            conn.commit()
            deleted = cur.rowcount > 0
        if deleted and self._can_sync_cloud():
            self.sync_client.delete_doc(COLL_WATCHLIST, norm)
        return deleted

    # ------------------------------------------------------------------
    # 通知通道配置
    # ------------------------------------------------------------------
    @staticmethod
    def _serialize_channel(row: sqlite3.Row, mask_secrets: bool = True) -> Dict[str, Any]:
        d = dict(row)
        d["enabled"] = bool(d["enabled"])
        try:
            d["extra"] = json.loads(d.pop("extra_json") or "{}")
        except Exception:
            d["extra"] = {}
        raw_target = d.get("target") or ""
        raw_secret = d.get("secret") or ""
        if mask_secrets:
            d["target_masked"] = mask_secret(raw_target)
            d["has_secret"] = bool(raw_secret)
            d.pop("target", None)
            d.pop("secret", None)
        return d

    def list_channels(self, mask_secrets: bool = True, enabled_only: bool = False) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM notify_channels"
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY id ASC"
        with self._lock:
            rows = self._connect().execute(sql).fetchall()
        return [self._serialize_channel(r, mask_secrets=mask_secrets) for r in rows]

    def get_channel(self, channel_id: int, mask_secrets: bool = False) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._connect().execute("SELECT * FROM notify_channels WHERE id = ?", (int(channel_id),)).fetchone()
        if row is None:
            return None
        return self._serialize_channel(row, mask_secrets=mask_secrets)

    def create_channel(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        ctype = str(payload.get("channel_type") or "").strip().lower()
        if ctype not in SUPPORTED_CHANNEL_TYPES:
            raise ValueError(f"不支持的通道类型: {ctype}")
        name = str(payload.get("name") or ctype).strip()[:40]
        target = str(payload.get("target") or "").strip()
        if not target:
            raise ValueError("通知目标地址 / Token 不能为空")
        secret = str(payload.get("secret") or "").strip()
        enabled = bool(payload.get("enabled", True))
        min_sev = str(payload.get("min_severity") or "warn").strip().lower()
        if min_sev not in ("info", "warn", "critical"):
            min_sev = "warn"
        extra = payload.get("extra") if isinstance(payload.get("extra"), dict) else {}
        now_s = now_cn().strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            conn = self._connect()
            cur = conn.execute(
                """
                INSERT INTO notify_channels
                (name, channel_type, enabled, min_severity, target, secret, extra_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    ctype,
                    1 if enabled else 0,
                    min_sev,
                    target,
                    secret,
                    json.dumps(extra, ensure_ascii=False),
                    now_s,
                    now_s,
                ),
            )
            conn.commit()
            cid = int(cur.lastrowid)
        if self._can_sync_cloud():
            raw_res = self.get_channel(cid, mask_secrets=False)
            if raw_res is not None:
                self.sync_client.set_doc(COLL_CHANNELS, str(cid), raw_res)
        res = self.get_channel(cid, mask_secrets=True)
        assert res is not None
        return res

    def update_channel(self, channel_id: int, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        existing = self.get_channel(channel_id, mask_secrets=False)
        if existing is None:
            return None
        name = str(payload.get("name", existing["name"])).strip()[:40] or existing["name"]
        ctype = str(payload.get("channel_type", existing["channel_type"])).strip().lower()
        if ctype not in SUPPORTED_CHANNEL_TYPES:
            raise ValueError(f"不支持的通道类型: {ctype}")
        enabled = bool(payload["enabled"]) if "enabled" in payload else existing["enabled"]
        min_sev = str(payload.get("min_severity", existing["min_severity"])).strip().lower()
        if min_sev not in ("info", "warn", "critical"):
            min_sev = existing["min_severity"]
        # 仅当显式传入非空 target / secret 时覆盖，防止前端脱敏态误清空密钥
        target = str(payload.get("target") or "").strip() or existing["target"]
        if "secret" in payload and payload["secret"] is not None:
            sec_raw = str(payload["secret"]).strip()
            secret = sec_raw if sec_raw else existing["secret"]
        else:
            secret = existing["secret"]
        extra = payload["extra"] if isinstance(payload.get("extra"), dict) else existing["extra"]
        now_s = now_cn().strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            conn = self._connect()
            conn.execute(
                """
                UPDATE notify_channels
                SET name=?, channel_type=?, enabled=?, min_severity=?, target=?, secret=?, extra_json=?, updated_at=?
                WHERE id=?
                """,
                (
                    name,
                    ctype,
                    1 if enabled else 0,
                    min_sev,
                    target,
                    secret,
                    json.dumps(extra, ensure_ascii=False),
                    now_s,
                    int(channel_id),
                ),
            )
            conn.commit()
        if self._can_sync_cloud():
            raw_res = self.get_channel(channel_id, mask_secrets=False)
            if raw_res is not None:
                self.sync_client.set_doc(COLL_CHANNELS, str(channel_id), raw_res)
        return self.get_channel(channel_id, mask_secrets=True)

    def record_channel_delivery(self, channel_id: int, status_text: str) -> None:
        now_s = now_cn().strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            conn = self._connect()
            conn.execute(
                "UPDATE notify_channels SET last_status=?, last_sent_at=? WHERE id=?",
                (str(status_text)[:160], now_s, int(channel_id)),
            )
            conn.commit()
        if self._can_sync_cloud():
            raw_res = self.get_channel(channel_id, mask_secrets=False)
            if raw_res is not None:
                self.sync_client.set_doc(COLL_CHANNELS, str(channel_id), raw_res)

    def delete_channel(self, channel_id: int) -> bool:
        with self._lock:
            conn = self._connect()
            cur = conn.execute("DELETE FROM notify_channels WHERE id = ?", (int(channel_id),))
            conn.commit()
            deleted = cur.rowcount > 0
        if deleted and self._can_sync_cloud():
            self.sync_client.delete_doc(COLL_CHANNELS, str(channel_id))
        return deleted

    # ------------------------------------------------------------------
    # 冷却去重与异动事件记录
    # ------------------------------------------------------------------
    def is_in_cooldown(self, dedup_key: str, cooldown_minutes: int, now_ts: Optional[float] = None) -> bool:
        ts = time.time() if now_ts is None else float(now_ts)
        window = max(1, int(cooldown_minutes)) * 60.0
        with self._lock:
            row = self._connect().execute(
                "SELECT last_ts FROM cooldowns WHERE dedup_key = ?", (dedup_key,)
            ).fetchone()
        if row is None:
            return False
        return (ts - float(row["last_ts"])) < window

    def mark_cooldown(self, dedup_key: str, now_ts: Optional[float] = None) -> None:
        ts = time.time() if now_ts is None else float(now_ts)
        now_s = now_cn().strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            conn = self._connect()
            conn.execute(
                "INSERT OR REPLACE INTO cooldowns(dedup_key, last_ts, last_time) VALUES (?, ?, ?)",
                (dedup_key, ts, now_s),
            )
            conn.commit()
        if self._can_sync_cloud():
            self.sync_client.set_doc(
                COLL_COOLDOWNS,
                cooldown_doc_id(dedup_key),
                {"dedup_key": dedup_key, "last_ts": ts, "last_time": now_s},
                retries=0,
            )

    def mute_symbol(self, symbol: str, minutes: int = 60, now_ts: Optional[float] = None) -> Dict[str, Any]:
        """临时静音指定标的（复用 cooldowns 表，零 schema 迁移，重启不丢失）。"""
        sym = str(symbol or "").strip().upper()
        if not sym:
            raise ValueError("标的符号不能为空")
        mins = max(1, min(1440, int(minutes)))
        ts = time.time() if now_ts is None else float(now_ts)
        until_ts = ts + mins * 60.0
        until_str = (now_cn() + timedelta(minutes=mins)).strftime("%Y-%m-%d %H:%M:%S")
        dk = f"mute:{sym}"
        with self._lock:
            conn = self._connect()
            conn.execute(
                "INSERT OR REPLACE INTO cooldowns(dedup_key, last_ts, last_time) VALUES (?, ?, ?)",
                (dk, until_ts, until_str),
            )
            conn.commit()
        if self._can_sync_cloud():
            self.sync_client.set_doc(
                COLL_COOLDOWNS,
                cooldown_doc_id(dk),
                {"dedup_key": dk, "last_ts": until_ts, "last_time": until_str},
                retries=0,
            )
        return {"symbol": sym, "minutes": mins, "until_ts": until_ts, "until_time": until_str}

    def is_symbol_muted(self, symbol: str, now_ts: Optional[float] = None) -> bool:
        sym = str(symbol or "").strip().upper()
        if not sym:
            return False
        ts = time.time() if now_ts is None else float(now_ts)
        dk = f"mute:{sym}"
        with self._lock:
            row = self._connect().execute(
                "SELECT last_ts FROM cooldowns WHERE dedup_key = ?", (dk,)
            ).fetchone()
        if row is None:
            return False
        return float(row["last_ts"]) > ts

    def unmute_symbol(self, symbol: str) -> bool:
        sym = str(symbol or "").strip().upper()
        if not sym:
            return False
        dk = f"mute:{sym}"
        with self._lock:
            conn = self._connect()
            cur = conn.execute("DELETE FROM cooldowns WHERE dedup_key = ?", (dk,))
            conn.commit()
            removed = cur.rowcount > 0
        if removed and self._can_sync_cloud():
            self.sync_client.delete_doc(COLL_COOLDOWNS, cooldown_doc_id(dk), retries=0)
        return removed

    def save_event(self, event: Dict[str, Any]) -> Dict[str, Any]:
        now_dt = now_cn()
        ts = float(event.get("created_ts") or time.time())
        trade_date = str(event.get("trade_date") or now_dt.strftime("%Y-%m-%d"))[:10]
        event_time = str(event.get("event_time") or now_dt.strftime("%H:%M:%S"))[:19]
        metrics = event.get("metrics") if isinstance(event.get("metrics"), dict) else {}
        notified = event.get("notified_channels") if isinstance(event.get("notified_channels"), list) else []

        with self._lock:
            conn = self._connect()
            cur = conn.execute(
                """
                INSERT INTO alert_events (
                    event_key, trade_date, event_time, created_ts,
                    scope, symbol, name, rule_type, direction, severity,
                    title, summary, price, change_pct, vol_ratio, amount_wan,
                    metrics_json, notified_channels, is_simulated
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(event.get("event_key") or ""),
                    trade_date,
                    event_time,
                    ts,
                    str(event.get("scope") or "stock"),
                    str(event.get("symbol") or ""),
                    str(event.get("name") or ""),
                    str(event.get("rule_type") or ""),
                    str(event.get("direction") or "neutral"),
                    str(event.get("severity") or "warn"),
                    str(event.get("title") or "")[:140],
                    str(event.get("summary") or "")[:500],
                    event.get("price"),
                    event.get("change_pct"),
                    event.get("vol_ratio"),
                    event.get("amount_wan"),
                    json.dumps(metrics, ensure_ascii=False),
                    json.dumps(notified, ensure_ascii=False),
                    1 if event.get("is_simulated") else 0,
                ),
            )
            conn.commit()
            eid = int(cur.lastrowid)
        saved = dict(event)
        saved["id"] = eid
        saved["trade_date"] = trade_date
        saved["event_time"] = event_time
        saved["created_ts"] = ts
        saved["metrics"] = metrics
        saved["notified_channels"] = notified
        saved["is_simulated"] = bool(event.get("is_simulated"))
        if self._can_sync_cloud():
            self.sync_client.set_doc(COLL_EVENTS, str(eid), saved, retries=0)
        return saved

    def update_event_notified(self, event_id: int, channels: List[str]) -> None:
        with self._lock:
            conn = self._connect()
            conn.execute(
                "UPDATE alert_events SET notified_channels = ? WHERE id = ?",
                (json.dumps(channels, ensure_ascii=False), int(event_id)),
            )
            conn.commit()
        if self._can_sync_cloud():
            with self._lock:
                row = self._connect().execute("SELECT * FROM alert_events WHERE id = ?", (int(event_id),)).fetchone()
            if row is not None:
                d = dict(row)
                try:
                    d["metrics"] = json.loads(d.pop("metrics_json") or "{}")
                except Exception:
                    d["metrics"] = {}
                d["notified_channels"] = list(channels)
                d["is_simulated"] = bool(d.get("is_simulated"))
                self.sync_client.set_doc(COLL_EVENTS, str(event_id), d, retries=0)

    def update_event_metrics(self, event_id: int, metrics: Dict[str, Any]) -> None:
        """更新告警事件的 metrics_json（用于异动后 +5m/+15m/+30m 收益回填）。"""
        payload_str = json.dumps(metrics if isinstance(metrics, dict) else {}, ensure_ascii=False)
        with self._lock:
            conn = self._connect()
            conn.execute(
                "UPDATE alert_events SET metrics_json = ? WHERE id = ?",
                (payload_str, int(event_id)),
            )
            conn.commit()
        if self._can_sync_cloud():
            with self._lock:
                row = self._connect().execute("SELECT * FROM alert_events WHERE id = ?", (int(event_id),)).fetchone()
            if row is not None:
                d = dict(row)
                d.pop("metrics_json", None)
                d["metrics"] = dict(metrics) if isinstance(metrics, dict) else {}
                try:
                    d["notified_channels"] = json.loads(d.get("notified_channels") or "[]")
                except Exception:
                    d["notified_channels"] = []
                d["is_simulated"] = bool(d.get("is_simulated"))
                self.sync_client.set_doc(COLL_EVENTS, str(event_id), d, retries=0)

    def list_recent_events_for_outcome(self, trade_date: str, limit: int = 120) -> List[Dict[str, Any]]:
        """拉取当日待回填 +5m/+15m/+30m 后续涨跌幅的非模拟实盘事件。"""
        with self._lock:
            rows = self._connect().execute(
                """
                SELECT * FROM alert_events
                WHERE trade_date = ? AND is_simulated = 0 AND scope != 'digest'
                  AND price IS NOT NULL AND price > 0
                ORDER BY created_ts DESC, id DESC LIMIT ?
                """,
                (str(trade_date)[:10], max(1, min(300, int(limit)))),
            ).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["metrics"] = json.loads(d.pop("metrics_json") or "{}")
            except Exception:
                d["metrics"] = {}
            out.append(d)
        return out

    def list_events(
        self,
        *,
        limit: int = 80,
        symbol: Optional[str] = None,
        scope: Optional[str] = None,
        severity: Optional[str] = None,
        direction: Optional[str] = None,
        trade_date: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        args: List[Any] = []
        if symbol:
            s = str(symbol).strip()
            clauses.append("(symbol = ? OR symbol LIKE ?)")
            args.extend([s, f"%{s}%"])
        if scope and scope != "all":
            clauses.append("scope = ?")
            args.append(scope)
        if severity and severity != "all":
            clauses.append("severity = ?")
            args.append(severity)
        if direction and direction != "all":
            clauses.append("direction = ?")
            args.append(direction)
        if trade_date:
            clauses.append("trade_date = ?")
            args.append(str(trade_date).strip()[:10])

        sql = "SELECT * FROM alert_events"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_ts DESC, id DESC LIMIT ?"
        args.append(max(1, min(500, int(limit))))

        with self._lock:
            rows = self._connect().execute(sql, tuple(args)).fetchall()

        out: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["metrics"] = json.loads(d.pop("metrics_json") or "{}")
            except Exception:
                d["metrics"] = {}
            try:
                d["notified_channels"] = json.loads(d.get("notified_channels") or "[]")
            except Exception:
                d["notified_channels"] = []
            d["is_simulated"] = bool(d.get("is_simulated"))
            out.append(d)
        return out

    def clear_events(self, simulated_only: bool = False) -> int:
        deleted_ids: List[int] = []
        with self._lock:
            conn = self._connect()
            if simulated_only:
                deleted_ids = [int(r[0]) for r in conn.execute("SELECT id FROM alert_events WHERE is_simulated = 1").fetchall()]
                cur = conn.execute("DELETE FROM alert_events WHERE is_simulated = 1")
            else:
                deleted_ids = [int(r[0]) for r in conn.execute("SELECT id FROM alert_events").fetchall()]
                cur = conn.execute("DELETE FROM alert_events")
            conn.commit()
            count = cur.rowcount
        if self._can_sync_cloud() and deleted_ids:
            for eid in deleted_ids[:120]:
                self.sync_client.delete_doc(COLL_EVENTS, str(eid), retries=0)
        return count

    def prune_old_records(self, retention_days: Optional[int] = None, max_rows: Optional[int] = None) -> int:
        """定期清理超期事件与过期冷却记录，防止 SQLite 在小内存容器内无限增长。"""
        days = retention_days if retention_days is not None else settings.event_retention_days
        cap = max_rows if max_rows is not None else settings.max_events_stored
        cutoff_ts = time.time() - max(1, int(days)) * 86400.0
        cd_cutoff = time.time() - 2 * 86400.0
        deleted = 0
        with self._lock:
            conn = self._connect()
            c1 = conn.execute("DELETE FROM alert_events WHERE created_ts < ?", (cutoff_ts,))
            deleted += c1.rowcount
            c2 = conn.execute(
                """
                DELETE FROM alert_events
                WHERE id NOT IN (SELECT id FROM alert_events ORDER BY created_ts DESC, id DESC LIMIT ?)
                """,
                (max(100, int(cap)),),
            )
            deleted += c2.rowcount
            conn.execute("DELETE FROM cooldowns WHERE last_ts < ?", (cd_cutoff,))
            conn.commit()
        return deleted

    def stats(self) -> Dict[str, Any]:
        today = now_cn().strftime("%Y-%m-%d")
        with self._lock:
            conn = self._connect()
            wl_total = conn.execute("SELECT COUNT(*) FROM watchlist").fetchone()[0]
            wl_enabled = conn.execute("SELECT COUNT(*) FROM watchlist WHERE enabled = 1").fetchone()[0]
            ch_enabled = conn.execute("SELECT COUNT(*) FROM notify_channels WHERE enabled = 1").fetchone()[0]
            ev_today = conn.execute("SELECT COUNT(*) FROM alert_events WHERE trade_date = ?", (today,)).fetchone()[0]
            ev_total = conn.execute("SELECT COUNT(*) FROM alert_events").fetchone()[0]
        db_size_kb = round(self.db_path.stat().st_size / 1024.0, 1) if self.db_path.exists() else 0.0
        info: Dict[str, Any] = {
            "backend": "firestore+sqlite" if self.sync_client is not None else "sqlite",
            "watchlist_total": wl_total,
            "watchlist_enabled": wl_enabled,
            "channels_enabled": ch_enabled,
            "events_today": ev_today,
            "events_total": ev_total,
            "db_size_kb": db_size_kb,
        }
        if self.sync_client is not None:
            info["firestore"] = self.sync_client.status()
            info["firestore_readonly_degraded"] = not bool(self.sync_client.hydrated)
        return info
