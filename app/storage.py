"""
SQLite (WAL 模式) 持久化存储层：
管理自选盯盘标的、告警规则配置、多通道通知配置、异动历史事件与重启不丢失的冷却状态。
纯标准库 sqlite3 实现，单文件占用 < 2 MiB，零外部数据库依赖。
"""
from __future__ import annotations

import json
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
    "minute_spike_enabled": True,
    "minute_spike_ratio": 3.00,
    "minute_min_amount_wan": 300.0,
    "rapid_move_enabled": True,
    "rapid_move_pct": 1.50,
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

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else settings.db_path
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

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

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
            # 首次初始化写入默认规则与示例自选池（仅当空表且尚未初始化过）
            row = conn.execute("SELECT value FROM settings_kv WHERE key='initialized_v1'").fetchone()
            now_s = now_cn().strftime("%Y-%m-%d %H:%M:%S")
            if row is None:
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
        }
        for k, (typ, lo, hi) in bounds.items():
            if k not in patch or patch[k] is None:
                continue
            val = patch[k]
            if typ is bool:
                cur[k] = bool(val)
            elif typ is int:
                iv = int(val)
                if lo is not None:
                    iv = max(int(lo), iv)
                if hi is not None:
                    iv = min(int(hi), iv)
                cur[k] = iv
            elif typ is float:
                fv = float(val)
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
            v = float(raw)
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
        return res

    def update_stock_name_if_empty(self, code: str, name: str) -> None:
        norm = normalize_stock_code(code)
        clean = str(name or "").strip()[:24]
        if not norm or not clean:
            return
        with self._lock:
            conn = self._connect()
            conn.execute(
                "UPDATE watchlist SET name = ? WHERE code = ? AND (name = '' OR name = code)",
                (clean, norm),
            )
            conn.commit()

    def delete_watchlist_item(self, code: str) -> bool:
        norm = normalize_stock_code(code)
        if not norm:
            return False
        with self._lock:
            conn = self._connect()
            cur = conn.execute("DELETE FROM watchlist WHERE code = ?", (norm,))
            conn.commit()
            return cur.rowcount > 0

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

    def delete_channel(self, channel_id: int) -> bool:
        with self._lock:
            conn = self._connect()
            cur = conn.execute("DELETE FROM notify_channels WHERE id = ?", (int(channel_id),))
            conn.commit()
            return cur.rowcount > 0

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
        return saved

    def update_event_notified(self, event_id: int, channels: List[str]) -> None:
        with self._lock:
            conn = self._connect()
            conn.execute(
                "UPDATE alert_events SET notified_channels = ? WHERE id = ?",
                (json.dumps(channels, ensure_ascii=False), int(event_id)),
            )
            conn.commit()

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
        with self._lock:
            conn = self._connect()
            if simulated_only:
                cur = conn.execute("DELETE FROM alert_events WHERE is_simulated = 1")
            else:
                cur = conn.execute("DELETE FROM alert_events")
            conn.commit()
            return cur.rowcount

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
        return {
            "watchlist_total": wl_total,
            "watchlist_enabled": wl_enabled,
            "channels_enabled": ch_enabled,
            "events_today": ev_today,
            "events_total": ev_total,
            "db_size_kb": db_size_kb,
        }
