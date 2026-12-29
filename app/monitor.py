"""
单线程低内存后台巡检调度器（MonitorService）：
- 严格串行巡检（绝无并发线程风暴），每次巡检结束后主动回收内存；
- 盘中交易时段按用户配置间隔（默认 25s）自动轮询；非交易时段降频休眠，不耗 CPU、不发垃圾告警；
- 维护内存最新快照，确保前台 Web / API 查询毫秒级返回；
- 内置一键模拟异动演练（不污染冷却表，可选同步测试外部 Webhook 通道）。
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from app.anomaly_engine import confirm_radar_recent_activity, detect_stock_anomalies, evaluate_active_radar
from app.calendar_cn import get_market_session, now_cn, now_cn_aware
from app.config import get_rss_mb, release_memory, settings
from app.market_data import MarketDataAdapter, market_data
from app.notifier import NotificationDispatcher
from app.global_radar import GlobalRadarService, extract_global_anomalies, global_radar
from app.pulse_engine import IndexPulseService, extract_index_pulse_anomalies, pulse_service
from app.realtime import RealtimeBroker, realtime_broker
from app.storage import Storage

logger = logging.getLogger(__name__)


class MonitorService:
    """盘中分时量能巡检主控服务。"""

    def __init__(
        self,
        storage: Storage,
        *,
        adapter: Optional[MarketDataAdapter] = None,
        pulse: Optional[IndexPulseService] = None,
        global_svc: Optional[GlobalRadarService] = None,
        dispatcher: Optional[NotificationDispatcher] = None,
        broker: Optional[RealtimeBroker] = None,
    ) -> None:
        self.storage = storage
        self.adapter = adapter or market_data
        self.pulse = pulse or pulse_service
        self.global_svc = global_svc or global_radar
        self.dispatcher = dispatcher or NotificationDispatcher(storage)
        self.broker = broker or realtime_broker

        self._state_lock = threading.RLock()
        self._cycle_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._pulse_snapshot: Optional[Dict[str, Any]] = None
        self._global_snapshot: Optional[Dict[str, Any]] = None
        self._watchlist_snapshots: List[Dict[str, Any]] = []
        self._radar_snapshot: Dict[str, Any] = {"items": [], "hit_count": 0, "updated_at": None}
        self._last_scan_ts: float = 0.0
        self._last_scan_at: Optional[str] = None
        self._last_scan_elapsed: float = 0.0
        self._last_error: Optional[str] = None
        self._cycle_count: int = 0
        self._last_prune_ts: float = 0.0

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="ivn-monitor")
        self._thread.start()
        logger.info("MonitorService background thread started")

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)

    def _loop(self) -> None:
        # 启动后做一次非打扰式冷启动预热（拉取最新交易日快照供首屏展示，非交易时段不触发外部告警）
        if not self._stop_event.wait(0.8):
            try:
                self.run_cycle(force=False, allow_notify=None)
            except Exception as exc:
                logger.warning("Initial warm cycle failed: %s", exc)

        while not self._stop_event.is_set():
            rules = self.storage.get_rules()
            session = get_market_session()
            if session["is_monitor_active"]:
                wait_sec = max(10, int(rules.get("poll_interval_sec") or settings.poll_interval_sec))
            else:
                wait_sec = settings.offhours_interval_sec

            if self._stop_event.wait(wait_sec):
                break
            try:
                self.run_cycle(force=session["is_monitor_active"], allow_notify=None)
            except Exception as exc:
                logger.warning("Monitor cycle error: %s", exc)
                with self._state_lock:
                    self._last_error = str(exc)[:160]

    def run_cycle(
        self,
        *,
        force: bool = False,
        allow_notify: Optional[bool] = None,
        now_dt: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        执行一轮完整的串行巡检：
        1. 五指数 5m 去 U 脉搏
        2. 自选盯盘 1m 分时 + 日内折算倍量 + 防守/目标价
        3. 全市场活跃 TOP 60 放量雷达
        4. 冷却去重 + 落库 + SSE 实时广播 + 外部多通道分发
        """
        if not self._cycle_lock.acquire(blocking=False):
            return {"status": "busy", "message": "已有巡检轮次进行中"}

        t0 = time.monotonic()
        try:
            cur_naive = now_dt if now_dt is not None else now_cn()
            cur_aware = now_cn_aware() if now_dt is None else now_dt
            session = get_market_session(cur_naive)
            rules = self.storage.get_rules()
            if allow_notify is None:
                # 若开启非交易时段静默，仅在盘中交易时段触发新告警推送
                can_notify = bool(session["is_trading"] or not rules.get("quiet_non_trading", True))
            else:
                can_notify = bool(allow_notify)

            candidate_events: List[Dict[str, Any]] = []

            # 1) 五指数 5m 脉搏
            pulse_snap = self.pulse.get_snapshot(force=force, now_sh=cur_aware)
            with self._state_lock:
                self._pulse_snapshot = pulse_snap
            candidate_events.extend(extract_index_pulse_anomalies(pulse_snap, rules))

            # 1b) 外围风向（纳指期货 / VIX / 韩国KOSPI / 恒生科技；异常隔离不阻塞 A 股主流程）
            try:
                global_snap = self.global_svc.get_snapshot(force=force, now_sh=cur_aware, rules=rules)
                with self._state_lock:
                    self._global_snapshot = global_snap
                candidate_events.extend(extract_global_anomalies(global_snap, rules))
            except Exception as exc:
                logger.warning("Global radar snapshot failed: %s", exc)

            # 2) 自选盯盘（按序拉取，单批次快照 + 单股 1m 分时）
            wl_items = self.storage.list_watchlist(enabled_only=False)
            enabled_items = [x for x in wl_items if x.get("enabled")]
            all_codes = [x["code"] for x in wl_items]
            quotes = self.adapter.fetch_batch_quotes(all_codes) if all_codes else {}

            wl_snapshots: List[Dict[str, Any]] = []
            for item in wl_items:
                code = item["code"]
                q = quotes.get(code)
                if q and q.get("name"):
                    self.storage.update_stock_name_if_empty(code, q["name"])
                if not item.get("enabled"):
                    wl_snapshots.append({
                        **item,
                        "name": (q.get("name") if q else None) or item.get("name") or code,
                        "price": q.get("price") if q else None,
                        "change_pct": q.get("change_pct") if q else None,
                        "amount_yi": q.get("amount_yi") if q else None,
                        "turnover": q.get("turnover") if q else None,
                        "projected_daily_ratio": q.get("qq_vol_ratio") if q else None,
                        "latest_1m_ratio": None,
                        "latest_1m_amount_wan": None,
                        "vwap": None,
                        "vwap_bias_pct": None,
                        "spike_count_today": 0,
                        "price_alert": "paused",
                        "quote_time": q.get("quote_time") if q else None,
                        "trade_date": q.get("trade_date") if q else None,
                        "active_alerts": [],
                        "has_anomaly": False,
                    })
                    continue

                minute_data = self.adapter.fetch_minute_series(code, ttl_sec=0.0 if force else 18.0)
                trade_d = (q or {}).get("trade_date") or (minute_data or {}).get("trade_date")
                avg5 = self.adapter.fetch_prev_5d_avg_volume(code, today_date=trade_d)
                snap, evs = detect_stock_anomalies(item, q, minute_data, avg5, rules, now_dt=cur_naive)
                wl_snapshots.append(snap)
                candidate_events.extend(evs)

            with self._state_lock:
                self._watchlist_snapshots = wl_snapshots

            # 3) 活跃 TOP 60 放量雷达（对未在冷却期内的候选做真实 1m/3m 二次确认，过滤早盘累计高量但当下缩量横盘/回落的假警报）
            radar_quotes = self.adapter.fetch_active_top60(ttl_sec=0.0 if force else 60.0)
            radar_items, radar_events = evaluate_active_radar(radar_quotes, rules, now_dt=cur_naive)
            cooldown_min = int(rules.get("cooldown_minutes", 15))
            if can_notify and rules.get("radar_enabled", True) and radar_events:
                now_check_ts = time.time()
                checked = 0
                confirmed_count = 0
                for cand in radar_events:
                    if checked >= 8 or confirmed_count >= 5:
                        break
                    code = cand["symbol"]
                    # 跳过已知在任一方向冷却期内的雷达标的，避免无谓 1m 请求
                    if (
                        self.storage.is_in_cooldown(f"radar:{code}:radar_volume_surge:up", cooldown_min, now_ts=now_check_ts)
                        or self.storage.is_in_cooldown(f"radar:{code}:radar_volume_surge:down", cooldown_min, now_ts=now_check_ts)
                    ):
                        continue
                    checked += 1
                    m_data = self.adapter.fetch_minute_series(code, ttl_sec=0.0 if force else 18.0)
                    confirmed = confirm_radar_recent_activity(cand, m_data, rules)
                    if confirmed is not None:
                        candidate_events.append(confirmed)
                        confirmed_count += 1
            radar_snap = {
                "updated_at": cur_naive.strftime("%Y-%m-%d %H:%M:%S"),
                "total": len(radar_items),
                "hit_count": sum(1 for x in radar_items if x.get("is_hit")),
                "min_ratio": rules.get("radar_min_ratio", 2.2),
                "min_amount_yi": rules.get("radar_min_amount_yi", 3.0),
                "items": radar_items,
            }
            with self._state_lock:
                self._radar_snapshot = radar_snap

            # 4) 冷却去重 + 落库 + 实时广播 + 外部通知
            emitted: List[Dict[str, Any]] = []
            if can_notify:
                now_ts = time.time()
                for ev in candidate_events:
                    dedup_key = str(ev.get("event_key") or "")
                    if dedup_key and self.storage.is_in_cooldown(dedup_key, cooldown_min, now_ts=now_ts):
                        continue
                    saved = self.storage.save_event(ev)
                    if dedup_key:
                        self.storage.mark_cooldown(dedup_key, now_ts=now_ts)
                    sent_channels = self.dispatcher.dispatch(saved)
                    if sent_channels:
                        saved["notified_channels"] = sent_channels
                        self.storage.update_event_notified(saved["id"], sent_channels)
                    self.broker.publish("alert", {"event": saved})
                    emitted.append(saved)

            # 5) 定期清理过期事件 + 内存回收
            now_m = time.monotonic()
            if (now_m - self._last_prune_ts) > 3600.0:
                self.storage.prune_old_records()
                self._last_prune_ts = now_m

            elapsed = round(time.monotonic() - t0, 2)
            rss = release_memory()
            with self._state_lock:
                self._last_scan_ts = time.time()
                self._last_scan_at = cur_naive.strftime("%Y-%m-%d %H:%M:%S")
                self._last_scan_elapsed = elapsed
                self._last_error = None
                self._cycle_count += 1

            self.broker.publish(
                "tick",
                {
                    "updated_at": self._last_scan_at,
                    "session": session,
                    "emitted_count": len(emitted),
                    "rss_mb": rss,
                },
            )
            return {
                "status": "ok",
                "updated_at": self._last_scan_at,
                "elapsed_sec": elapsed,
                "session": session,
                "can_notify": can_notify,
                "candidates": len(candidate_events),
                "emitted": len(emitted),
                "rss_mb": rss,
            }
        finally:
            self._cycle_lock.release()

    def trigger_simulated_alert(
        self,
        *,
        symbol: str = "300750",
        name: str = "宁德时代",
        direction: str = "up",
        dispatch_external: bool = False,
    ) -> Dict[str, Any]:
        """生成一条带模拟标记的演练异动，便于休市时段端到端测试 SSE/声音/桌面通知/Webhook。"""
        cur = now_cn()
        is_up = direction != "down"
        ev = {
            "event_key": f"sim:{symbol}:{int(time.time())}",
            "trade_date": cur.strftime("%Y-%m-%d"),
            "event_time": cur.strftime("%H:%M:%S"),
            "scope": "stock",
            "symbol": symbol,
            "name": name,
            "rule_type": "minute_volume_spike",
            "direction": "up" if is_up else "down",
            "severity": "critical",
            "title": f"[演练] {name}({symbol}) 1m {'放量拉升' if is_up else '放量下杀'} 4.35x",
            "summary": (
                f"{cur.strftime('%H:%M')} 单分钟量比 4.35x（对照日内前序滚动中位量），"
                f"单分钟成交 1,280 万，1m 变动 {'+1.42%' if is_up else '-1.38%'}，"
                f"用于验证站内提醒、提示音及外部通道连通性。"
            ),
            "price": 258.60 if is_up else 246.20,
            "change_pct": 3.26 if is_up else -2.14,
            "vol_ratio": 4.35,
            "amount_wan": 1280.0,
            "metrics": {"simulated": True, "vol_ratio_1m": 4.35, "amount_wan_1m": 1280.0},
            "is_simulated": True,
        }
        saved = self.storage.save_event(ev)
        if dispatch_external:
            sent = self.dispatcher.dispatch(saved)
            if sent:
                saved["notified_channels"] = sent
                self.storage.update_event_notified(saved["id"], sent)
        self.broker.publish("alert", {"event": saved})
        return saved

    def get_global_snapshot(self, force: bool = False) -> Dict[str, Any]:
        with self._state_lock:
            snap = self._global_snapshot
        if force or snap is None:
            try:
                rules = self.storage.get_rules()
                snap = self.global_svc.get_snapshot(force=force, rules=rules)
                with self._state_lock:
                    self._global_snapshot = snap
            except Exception as exc:
                logger.warning("Global radar fetch failed: %s", exc)
                if snap is None:
                    return {
                        "generated_at": now_cn().strftime("%Y-%m-%d %H:%M:%S"),
                        "is_daytime_window": False,
                        "stale": True,
                        "summary": {
                            "summary_line": "外围风向：数据暂不可用（外围数据暂缺）",
                            "parts_text": "纳指期 -- · VIX -- · 韩国KOSPI -- · 恒生科技 --",
                            "mood_code": "unavailable",
                            "mood_label": "外围数据暂缺",
                            "mood_tone": "neutral",
                            "valid_count": 0,
                        },
                        "items": [],
                    }
        return snap

    def get_pulse_snapshot(self, force: bool = False) -> Dict[str, Any]:
        with self._state_lock:
            snap = self._pulse_snapshot
        if force or snap is None:
            snap = self.pulse.get_snapshot(force=force)
            with self._state_lock:
                self._pulse_snapshot = snap
        return snap

    def remove_watchlist_snapshot(self, code: str) -> None:
        with self._state_lock:
            if self._watchlist_snapshots:
                self._watchlist_snapshots = [x for x in self._watchlist_snapshots if x.get("code") != code]

    def get_watchlist_snapshots(self) -> List[Dict[str, Any]]:
        rows = self.storage.list_watchlist()
        with self._state_lock:
            cached_map = {x["code"]: x for x in self._watchlist_snapshots if isinstance(x, dict) and x.get("code")}

        out: List[Dict[str, Any]] = []
        for x in rows:
            cached = cached_map.get(x["code"])
            if cached:
                merged = {**cached, **x}
                # 保留已解析到的实时名称（若 SQLite 中仍为空或等于代码）
                if (not x.get("name") or x.get("name") == x["code"]) and cached.get("name"):
                    merged["name"] = cached["name"]
                if not x.get("enabled"):
                    merged["price_alert"] = "paused"
                    merged["active_alerts"] = []
                    merged["has_anomaly"] = False
                elif merged.get("price_alert") == "paused":
                    merged["price_alert"] = "normal"
                out.append(merged)
            else:
                out.append({
                    **x,
                    "price": None,
                    "change_pct": None,
                    "amount_yi": None,
                    "turnover": None,
                    "projected_daily_ratio": None,
                    "latest_1m_ratio": None,
                    "latest_1m_amount_wan": None,
                    "vwap": None,
                    "vwap_bias_pct": None,
                    "spike_count_today": 0,
                    "price_alert": "normal" if x.get("enabled") else "paused",
                    "active_alerts": [],
                    "has_anomaly": False,
                })
        return out

    def get_radar_snapshot(self) -> Dict[str, Any]:
        with self._state_lock:
            return dict(self._radar_snapshot)

    def status_summary(self) -> Dict[str, Any]:
        with self._state_lock:
            return {
                "running": bool(self._thread is not None and self._thread.is_alive()),
                "cycle_count": self._cycle_count,
                "last_scan_at": self._last_scan_at,
                "last_scan_elapsed_sec": self._last_scan_elapsed,
                "last_error": self._last_error,
                "sse_subscribers": self.broker.subscriber_count(),
                "rss_mb": get_rss_mb(),
            }
