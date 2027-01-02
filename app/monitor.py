"""
单线程低内存后台巡检调度器（MonitorService）：
- 严格串行巡检（绝无并发线程风暴），每次巡检结束后主动回收内存；
- 盘中交易时段按用户配置间隔（默认 25s）自动轮询；非交易时段降频休眠，不耗 CPU、不发垃圾告警；
- 支持三时段定时简报（盘前 09:15–09:29 / 午间 11:31–11:55 / 收盘 15:01–15:30）、同标的并发规则合并、
  异动后 +5m/+15m/+30m 收益自动回填、外围×五指数共振背离告警与单标的临时静音；
- 维护内存最新快照，确保前台 Web / API 查询毫秒级返回；
- 内置一键模拟异动演练（不污染冷却表，可选同步测试外部 Webhook 通道）。
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from app.anomaly_engine import confirm_radar_recent_activity, detect_stock_anomalies, evaluate_active_radar
from app.calendar_cn import get_market_session, is_cn_trading_day, now_cn, now_cn_aware
from app.config import get_rss_mb, release_memory, settings
from app.global_radar import (
    GlobalRadarService,
    detect_cross_market_resonance,
    extract_global_anomalies,
    global_radar,
)
from app.market_data import MarketDataAdapter, market_data
from app.notifier import NotificationDispatcher
from app.pulse_engine import (
    IndexPulseService,
    extract_index_cumulative_anomalies,
    extract_index_pulse_anomalies,
    pulse_service,
)
from app.realtime import RealtimeBroker, realtime_broker
from app.storage import Storage

logger = logging.getLogger(__name__)

_SEVERITY_RANK = {"critical": 3, "warn": 2, "info": 1}

_DIGEST_SLOT_LABELS = {
    "premarket": "盘前速览",
    "midday": "午间复盘",
    "close": "收盘汇总",
    "manual": "即时简报",
}


def detect_digest_slot(now_dt: datetime) -> Optional[str]:
    """
    判定北京时间是否处于 A 股交易日三大定时简报窗口：
    - premarket: 09:15–09:29
    - midday:    11:31–11:55
    - close:     15:01–15:30
    """
    if not is_cn_trading_day(now_dt.date()):
        return None
    hhmm = now_dt.hour * 100 + now_dt.minute
    if 915 <= hhmm <= 929:
        return "premarket"
    if 1131 <= hhmm <= 1155:
        return "midday"
    if 1501 <= hhmm <= 1530:
        return "close"
    return None


def merge_same_symbol_events(events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    同轮次同标的同方向的 stock/radar 多规则并发告警合并：
    - 保留最高 severity 对应的主事件；
    - 标题追加「(并发N项)」，摘要合并各规则要点；
    - metrics 记录 merged_rules / merged_count，内部字段 _constituent_keys 记录全部成员 event_key 供统一写冷却。
    """
    if len(events) <= 1:
        return list(events)

    grouped: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    order: List[Tuple[str, Any]] = []  # ("raw", ev) | ("group", (symbol, direction))

    for ev in events:
        scope = ev.get("scope")
        sym = str(ev.get("symbol") or "")
        direction = str(ev.get("direction") or "neutral")
        if scope in ("stock", "radar") and sym:
            gkey = (sym, direction)
            if gkey not in grouped:
                grouped[gkey] = []
                order.append(("group", gkey))
            grouped[gkey].append(ev)
        else:
            order.append(("raw", ev))

    out: List[Dict[str, Any]] = []
    for kind, payload in order:
        if kind == "raw":
            out.append(payload)
            continue
        grp = grouped[payload]
        if len(grp) == 1:
            out.append(grp[0])
            continue

        # 按级别降序选主事件（稳定排序保留先触发者）
        ranked = sorted(grp, key=lambda e: _SEVERITY_RANK.get(str(e.get("severity") or "warn"), 2), reverse=True)
        primary = dict(ranked[0])
        rules_list: List[str] = []
        keys_list: List[str] = []
        summaries: List[str] = []
        for e in grp:
            rt = str(e.get("rule_type") or "")
            if rt and rt not in rules_list:
                rules_list.append(rt)
            ek = str(e.get("event_key") or "")
            if ek and ek not in keys_list:
                keys_list.append(ek)
            sm = str(e.get("summary") or "").strip()
            if sm and sm not in summaries:
                summaries.append(sm)

        base_title = str(primary.get("title") or "")
        suffix = f" (并发{len(grp)}项)"
        primary["title"] = (base_title[: max(1, 140 - len(suffix))] + suffix) if suffix not in base_title else base_title
        primary["summary"] = "；".join(summaries)[:480]
        metrics = dict(primary.get("metrics") or {})
        metrics["merged_rules"] = rules_list
        metrics["merged_count"] = len(grp)
        primary["metrics"] = metrics
        primary["_constituent_keys"] = keys_list
        out.append(primary)
    return out


def build_digest_event(
    slot: str,
    cur_naive: datetime,
    *,
    pulse_snap: Optional[Dict[str, Any]] = None,
    global_snap: Optional[Dict[str, Any]] = None,
    breadth_snap: Optional[Dict[str, Any]] = None,
    watchlist_snaps: Optional[List[Dict[str, Any]]] = None,
    today_events_count: int = 0,
    is_manual: bool = False,
) -> Dict[str, Any]:
    """合成盘前/午间/收盘三时段市场速览简报事件。"""
    slot_label = _DIGEST_SLOT_LABELS.get(slot, "盘中简报")
    trade_date = cur_naive.strftime("%Y-%m-%d")
    event_time = cur_naive.strftime("%H:%M:%S")
    sections: List[str] = []

    # 1) 外围风向
    g_sum = (global_snap or {}).get("summary") or {}
    if g_sum.get("parts_text"):
        sections.append(f"外围：{g_sum['parts_text']}（{g_sum.get('mood_label', '外围中性')}）")

    # 2) A 股五指数
    ov = ((pulse_snap or {}).get("cross_summary") or {}).get("overview") or []
    idx_parts: List[str] = []
    for x in ov[:4]:
        if isinstance(x, dict) and x.get("today_cum_pct") is not None:
            idx_parts.append(f"{x.get('name', '')}{float(x['today_cum_pct']):+.2f}%")
    if idx_parts:
        sections.append(f"指数：{' / '.join(idx_parts)}")

    # 3) 市场宽度
    if isinstance(breadth_snap, dict) and breadth_snap.get("total"):
        lu = breadth_snap.get("limit_up")
        ld = breadth_snap.get("limit_down")
        lim_txt = f"，涨停{lu}/跌停{ld}" if (lu is not None and ld is not None) else ""
        sections.append(f"宽度：涨{breadth_snap.get('up', 0)}/跌{breadth_snap.get('down', 0)}{lim_txt}")

    # 4) 自选领涨/领跌 + 今日异动数
    wl_valid = [w for w in (watchlist_snaps or []) if isinstance(w, dict) and w.get("change_pct") is not None]
    if wl_valid:
        top_w = max(wl_valid, key=lambda x: float(x["change_pct"]))
        bot_w = min(wl_valid, key=lambda x: float(x["change_pct"]))
        sections.append(
            f"自选：领涨{top_w.get('name', top_w.get('code'))}({float(top_w['change_pct']):+.2f}%)，"
            f"领跌{bot_w.get('name', bot_w.get('code'))}({float(bot_w['change_pct']):+.2f}%)"
        )
    sections.append(f"今日累计异动 {today_events_count} 条")

    prefix = "[手动] " if is_manual else ""
    dedup_key = f"digest:manual:{int(time.time())}" if is_manual else f"digest:{trade_date}:{slot}"
    return {
        "event_key": dedup_key,
        "trade_date": trade_date,
        "event_time": event_time,
        "scope": "digest",
        "symbol": slot.upper(),
        "name": slot_label,
        "rule_type": f"digest_{slot}",
        "direction": "neutral",
        "severity": "warn",
        "title": f"{prefix}{trade_date} {slot_label}",
        "summary": "；".join(sections)[:490],
        "price": None,
        "change_pct": None,
        "vol_ratio": None,
        "amount_wan": None,
        "metrics": {
            "digest_slot": slot,
            "events_today": today_events_count,
            "manual": is_manual,
        },
        "is_simulated": False,
    }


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
        self._breadth_snapshot: Optional[Dict[str, Any]] = None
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

    def _wait_interruptible(self, total_wait_sec: float, *, chunk_sec: float = 20.0, digest_enabled: bool = True) -> bool:
        """
        分段可打断休眠（休市/午休使用）：每 20s 重检一次交易时段与简报窗口，
        一旦进入 09:15 集合竞价、13:00 午后开盘或定时简报窗口立即唤醒，不再睡满 600s。
        返回 True 表示收到停止信号应退出循环。
        """
        remaining = max(0.0, float(total_wait_sec))
        start_slot = detect_digest_slot(now_cn()) if digest_enabled else None
        while remaining > 0.0:
            step = min(chunk_sec, remaining)
            if self._stop_event.wait(step):
                return True
            remaining -= step
            cur_now = now_cn()
            if get_market_session(cur_now)["is_monitor_active"]:
                return False
            if digest_enabled:
                cur_slot = detect_digest_slot(cur_now)
                if cur_slot is not None and cur_slot != start_slot:
                    return False
        return False

    def _loop(self) -> None:
        if not self._stop_event.wait(0.8):
            try:
                self.run_cycle(force=False, allow_notify=None)
            except Exception as exc:
                logger.warning("Initial warm cycle failed: %s", exc)

        while not self._stop_event.is_set():
            rules = self.storage.get_rules()
            cur = now_cn()
            session = get_market_session(cur)
            digest_on = bool(rules.get("digest_enabled", True))
            if session["is_monitor_active"]:
                wait_sec = max(10, int(rules.get("poll_interval_sec") or settings.poll_interval_sec))
                if self._stop_event.wait(wait_sec):
                    break
            else:
                if digest_on and detect_digest_slot(cur) is not None:
                    wait_sec = min(120, settings.offhours_interval_sec)
                else:
                    wait_sec = settings.offhours_interval_sec
                if self._wait_interruptible(wait_sec, chunk_sec=20.0, digest_enabled=digest_on):
                    break

            # 醒来后重新获取最新交易时段，避免沿用休眠前的旧 session
            fresh_session = get_market_session(now_cn())
            try:
                self.run_cycle(force=fresh_session["is_monitor_active"], allow_notify=None)
            except Exception as exc:
                logger.warning("Monitor cycle error: %s", exc)
                with self._state_lock:
                    self._last_error = str(exc)[:160]

    def backfill_event_outcomes(
        self,
        cur_naive: datetime,
        *,
        quotes: Optional[Dict[str, Dict[str, Any]]] = None,
        pulse_snap: Optional[Dict[str, Any]] = None,
        global_snap: Optional[Dict[str, Any]] = None,
        radar_quotes: Optional[List[Dict[str, Any]]] = None,
        now_ts: Optional[float] = None,
    ) -> int:
        """
        复用本轮已拉取的实时行情，为当日历史告警自动回填 +5m / +15m / +30m 后续涨跌幅。
        零额外网络请求，直接持久化至 alert_events.metrics_json。
        """
        price_map: Dict[str, float] = {}
        for code, q in (quotes or {}).items():
            if isinstance(q, dict) and q.get("price") and float(q["price"]) > 0:
                price_map[str(code)] = float(q["price"])
        for rq in radar_quotes or []:
            if isinstance(rq, dict) and rq.get("code") and rq.get("price") and float(rq["price"]) > 0:
                price_map.setdefault(str(rq["code"]), float(rq["price"]))
        for sym, idx_data in ((pulse_snap or {}).get("indices") or {}).items():
            if isinstance(idx_data, dict):
                bars = idx_data.get("bars") or []
                if bars and bars[-1].get("close"):
                    price_map[str(sym)] = float(bars[-1]["close"])
        for it in (global_snap or {}).get("items") or []:
            if isinstance(it, dict) and it.get("status") == "ok" and it.get("price") and float(it["price"]) > 0:
                key = str(it.get("key") or "").upper()
                if key:
                    price_map[key] = float(it["price"])

        if not price_map:
            return 0

        ts_now = time.time() if now_ts is None else float(now_ts)
        trade_date = cur_naive.strftime("%Y-%m-%d")
        recent_evs = self.storage.list_recent_events_for_outcome(trade_date, limit=120)
        updated = 0

        for ev in recent_evs:
            sym = str(ev.get("symbol") or "")
            base_px = ev.get("price")
            cur_px = price_map.get(sym)
            if cur_px is None or base_px is None or float(base_px) <= 0:
                continue
            elapsed_min = (ts_now - float(ev.get("created_ts") or ts_now)) / 60.0
            if elapsed_min < 5.0:
                continue

            metrics = dict(ev.get("metrics") or {})
            outcomes = dict(metrics.get("outcomes") or {})
            changed = False
            for slot_key, min_m in (("ret_5m", 5.0), ("ret_15m", 15.0), ("ret_30m", 30.0)):
                if slot_key not in outcomes and elapsed_min >= min_m:
                    outcomes[slot_key] = round((cur_px / float(base_px) - 1.0) * 100.0, 2)
                    changed = True

            if changed:
                metrics["outcomes"] = outcomes
                self.storage.update_event_metrics(int(ev["id"]), metrics)
                updated += 1
        return updated

    def run_cycle(
        self,
        *,
        force: bool = False,
        allow_notify: Optional[bool] = None,
        now_dt: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        执行一轮完整的串行巡检：
        1. 五指数 5m 去 U 脉搏 + 外围 6 标的 + 跨市场共振背离 + 全市场涨跌宽度
        2. 自选盯盘 1m 分时 + 日内折算倍量 + 防守/目标价
        3. 全市场活跃 TOP 60 放量雷达
        4. 静音过滤 + 冷却去重 + 同标的并发规则合并 + 落库 + SSE 广播 + 外部多通道分发
        5. 三时段定时简报（绕过非交易静默，每日每档 24h 去重）+ 异动后收益回填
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
                can_notify = bool(session["is_trading"] or not rules.get("quiet_non_trading", True))
            else:
                can_notify = bool(allow_notify)

            candidate_events: List[Dict[str, Any]] = []

            # 1) 五指数 5m 脉搏
            pulse_snap = self.pulse.get_snapshot(force=force, now_sh=cur_aware)
            with self._state_lock:
                self._pulse_snapshot = pulse_snap
            candidate_events.extend(extract_index_pulse_anomalies(pulse_snap, rules, expected_date=cur_naive.strftime("%Y-%m-%d")))
            candidate_events.extend(extract_index_cumulative_anomalies(pulse_snap, rules, expected_date=cur_naive.strftime("%Y-%m-%d")))

            # 1b) 外围风向（6 标的：纳指期 / 富时A50 / VIX / 离岸RMB / 韩国KOSPI / 恒生科技）+ 跨市场共振/背离
            global_snap: Optional[Dict[str, Any]] = None
            try:
                global_snap = self.global_svc.get_snapshot(force=force, now_sh=cur_aware, rules=rules)
                with self._state_lock:
                    self._global_snapshot = global_snap
                candidate_events.extend(extract_global_anomalies(global_snap, rules))
                candidate_events.extend(detect_cross_market_resonance(global_snap, pulse_snap, rules))
            except Exception as exc:
                logger.warning("Global radar snapshot failed: %s", exc)

            # 1c) 全市场涨跌平家数 & 涨跌停宽度（异常隔离）
            breadth_snap: Optional[Dict[str, Any]] = None
            try:
                breadth_snap = self.adapter.fetch_market_breadth(ttl_sec=0.0 if force else 45.0)
                if breadth_snap is not None:
                    with self._state_lock:
                        self._breadth_snapshot = breadth_snap
            except Exception as exc:
                logger.debug("Market breadth fetch failed: %s", exc)

            # 2) 自选盯盘（按序拉取，单批次快照 + 单股 1m 分时）
            wl_items = self.storage.list_watchlist(enabled_only=False)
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

            # 3) 活跃 TOP 60 放量雷达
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
                    if self.storage.is_symbol_muted(code, now_ts=now_check_ts):
                        continue
                    if (
                        self.storage.is_in_cooldown(f"radar:{code}:radar_volume_surge:up", cooldown_min, now_ts=now_check_ts)
                        or self.storage.is_in_cooldown(f"radar:{code}:radar_volume_surge:down", cooldown_min, now_ts=now_check_ts)
                    ):
                        continue
                    checked += 1
                    m_data = self.adapter.fetch_minute_series(code, ttl_sec=0.0 if force else 18.0)
                    confirmed = confirm_radar_recent_activity(cand, m_data, rules, now_dt=cur_naive)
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

            # 4) 静音过滤 + 冷却去重 + 同标的并发规则合并 + 落库 + 实时广播 + 外部通知
            emitted: List[Dict[str, Any]] = []
            now_ts = time.time()
            if can_notify:
                eligible: List[Dict[str, Any]] = []
                key_cooldowns: Dict[str, int] = {}
                for ev in candidate_events:
                    sym = str(ev.get("symbol") or "")
                    if sym and self.storage.is_symbol_muted(sym, now_ts=now_ts):
                        continue
                    tier_prefix = ev.pop("_dedup_tier_prefix", None)
                    tier_val = ev.pop("_dedup_tier", None)
                    eff_cooldown = int(ev.pop("_dedup_cooldown_minutes", cooldown_min) or cooldown_min)
                    dedup_key = str(ev.get("event_key") or "")
                    if tier_prefix and tier_val is not None:
                        # 单调高水位去重：若当天已发过 >= 当前阶梯的提醒（如 t6），衰减到 t5/t4/t3/t2 一律抑制
                        if any(
                            self.storage.is_in_cooldown(f"{tier_prefix}{k}", eff_cooldown, now_ts=now_ts)
                            for k in range(int(tier_val), 11)
                        ):
                            continue
                    elif dedup_key and self.storage.is_in_cooldown(dedup_key, eff_cooldown, now_ts=now_ts):
                        continue
                    if dedup_key:
                        key_cooldowns[dedup_key] = max(key_cooldowns.get(dedup_key, 0), eff_cooldown)
                    eligible.append(ev)

                final_events = (
                    merge_same_symbol_events(eligible)
                    if rules.get("merge_same_symbol_alerts", True)
                    else eligible
                )

                def _dispatch_event(ev_obj: Dict[str, Any]) -> Tuple[List[str], int]:
                    fn = getattr(self.dispatcher, "dispatch_detailed", None)
                    if callable(fn):
                        return fn(ev_obj)
                    sent_only = self.dispatcher.dispatch(ev_obj)
                    return sent_only, (len(sent_only) if sent_only else 0)

                for ev in final_events:
                    constituent_keys = ev.pop("_constituent_keys", None) or []
                    dedup_key = str(ev.get("event_key") or "")
                    saved = self.storage.save_event(ev)
                    sent_channels, attempted_ext = _dispatch_event(saved)
                    if sent_channels:
                        saved["notified_channels"] = sent_channels
                        self.storage.update_event_notified(saved["id"], sent_channels)
                    keys_to_mark = set(constituent_keys)
                    if dedup_key:
                        keys_to_mark.add(dedup_key)
                    # 已启用外部通道全部失败时仅写 45s 短冷却，下一轮自动补发；无外部通道或至少 1 条成功则写完整冷却
                    for k in keys_to_mark:
                        if attempted_ext > 0 and not sent_channels:
                            k_cd = key_cooldowns.get(k, cooldown_min)
                            mark_ts = now_ts - max(0.0, k_cd * 60.0 - 45.0)
                        else:
                            mark_ts = now_ts
                        self.storage.mark_cooldown(k, now_ts=mark_ts)
                    self.broker.publish("alert", {"event": saved})
                    emitted.append(saved)

            # 4b) 三时段定时简报（盘前 09:15–09:29 / 午间 11:31–11:55 / 收盘 15:01–15:30；绕过非交易静默，每日每档仅推 1 次）
            if rules.get("digest_enabled", True) and allow_notify is not False:
                slot = detect_digest_slot(cur_naive)
                if slot is not None:
                    trade_date_str = cur_naive.strftime("%Y-%m-%d")
                    digest_key = f"digest:{trade_date_str}:{slot}"
                    if not self.storage.is_in_cooldown(digest_key, 1440, now_ts=now_ts):
                        today_cnt = self.storage.stats().get("events_today", 0)
                        digest_ev = build_digest_event(
                            slot,
                            cur_naive,
                            pulse_snap=pulse_snap,
                            global_snap=global_snap,
                            breadth_snap=breadth_snap,
                            watchlist_snaps=wl_snapshots,
                            today_events_count=today_cnt,
                            is_manual=False,
                        )
                        saved_digest = self.storage.save_event(digest_ev)
                        fn_d = getattr(self.dispatcher, "dispatch_detailed", None)
                        if callable(fn_d):
                            sent_ch, attempted_d = fn_d(saved_digest)
                        else:
                            sent_ch = self.dispatcher.dispatch(saved_digest)
                            attempted_d = len(sent_ch) if sent_ch else 0
                        if sent_ch:
                            saved_digest["notified_channels"] = sent_ch
                            self.storage.update_event_notified(saved_digest["id"], sent_ch)
                        if attempted_d > 0 and not sent_ch:
                            digest_mark_ts = now_ts - max(0.0, 1440 * 60.0 - 60.0)
                        else:
                            digest_mark_ts = now_ts
                        self.storage.mark_cooldown(digest_key, now_ts=digest_mark_ts)
                        self.broker.publish("alert", {"event": saved_digest})
                        emitted.append(saved_digest)

            # 4c) 异动后 +5m / +15m / +30m 后续涨跌幅自动回填（零额外网络请求）
            outcomes_updated = 0
            try:
                outcomes_updated = self.backfill_event_outcomes(
                    cur_naive,
                    quotes=quotes,
                    pulse_snap=pulse_snap,
                    global_snap=global_snap,
                    radar_quotes=radar_quotes,
                    now_ts=now_ts,
                )
            except Exception as exc:
                logger.debug("Outcome backfill failed: %s", exc)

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
                "outcomes_updated": outcomes_updated,
                "rss_mb": rss,
            }
        finally:
            self._cycle_lock.release()

    def send_digest(self, *, slot: Optional[str] = None, dispatch_external: bool = True) -> Dict[str, Any]:
        """手动即时触发一次市场速览简报（不污染定时简报的 24h 冷却键）。"""
        cur = now_cn()
        eff_slot = slot if slot in ("premarket", "midday", "close") else (detect_digest_slot(cur) or "manual")
        pulse_snap = self.get_pulse_snapshot(force=False)
        global_snap = self.get_global_snapshot(force=False)
        breadth_snap = self.get_breadth_snapshot(force=False)
        wl_snaps = self.get_watchlist_snapshots()
        today_cnt = self.storage.stats().get("events_today", 0)
        ev = build_digest_event(
            eff_slot,
            cur,
            pulse_snap=pulse_snap,
            global_snap=global_snap,
            breadth_snap=breadth_snap,
            watchlist_snaps=wl_snaps,
            today_events_count=today_cnt,
            is_manual=True,
        )
        saved = self.storage.save_event(ev)
        if dispatch_external:
            sent = self.dispatcher.dispatch(saved)
            if sent:
                saved["notified_channels"] = sent
                self.storage.update_event_notified(saved["id"], sent)
        self.broker.publish("alert", {"event": saved})
        return saved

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
                            "parts_text": "纳指期 -- · 富时A50 -- · VIX -- · 离岸RMB -- · 韩国KOSPI -- · 恒生科技 --",
                            "mood_code": "unavailable",
                            "mood_label": "外围数据暂缺",
                            "mood_tone": "neutral",
                            "valid_count": 0,
                        },
                        "items": [],
                    }
        return snap

    def get_breadth_snapshot(self, force: bool = False) -> Optional[Dict[str, Any]]:
        with self._state_lock:
            snap = self._breadth_snapshot
        if force or snap is None:
            try:
                fresh = self.adapter.fetch_market_breadth(ttl_sec=0.0 if force else 45.0)
                if fresh is not None:
                    with self._state_lock:
                        self._breadth_snapshot = fresh
                    return fresh
            except Exception as exc:
                logger.debug("Market breadth on-demand fetch failed: %s", exc)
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
