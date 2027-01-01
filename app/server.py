"""
分时通知系统 (Intraday Volume Notifier) FastAPI 主应用入口。
- 面向 1 vCPU / 512 MiB 轻量化云主机与容器优化；
- 提供完整 REST API、SSE 实时异动流、CSV 导出与零构建单页前端；
- 可选 IVN_API_TOKEN 保护写接口与业务接口（/api/health 始终免鉴权）。
"""
from __future__ import annotations

import asyncio
import csv
import hashlib
import hmac
import io
import logging
import time
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app import __version__
from app.anomaly_engine import annotate_minute_series
from app.calendar_cn import get_market_session, now_cn
from app.config import WEB_DIR, get_rss_mb, settings
from app.http_client import host_guard
from app.market_data import market_data
from app.monitor import MonitorService
from app.notifier import NotificationDispatcher
from app.pulse_engine import pulse_service
from app.realtime import realtime_broker
from app.storage import Storage, normalize_stock_code

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger("intraday-volume-notifier")

_STARTED_AT = time.monotonic()


class WatchlistUpsertBody(BaseModel):
    code: str = Field(..., min_length=6, max_length=12)
    name: Optional[str] = None
    group_name: Optional[str] = "默认自选"
    enabled: Optional[bool] = True
    minute_spike_ratio: Optional[float] = None
    minute_min_amount_wan: Optional[float] = None
    daily_proj_ratio: Optional[float] = None
    defense_price: Optional[float] = None
    target_price: Optional[float] = None
    note: Optional[str] = ""


class ChannelCreateBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=40)
    channel_type: str
    enabled: bool = True
    min_severity: str = "warn"
    target: str = Field(..., min_length=1)
    secret: str = ""
    extra: Dict[str, Any] = Field(default_factory=dict)


class ChannelUpdateBody(BaseModel):
    name: Optional[str] = None
    channel_type: Optional[str] = None
    enabled: Optional[bool] = None
    min_severity: Optional[str] = None
    target: Optional[str] = None
    secret: Optional[str] = None
    extra: Optional[Dict[str, Any]] = None


class SimulateAlertBody(BaseModel):
    symbol: str = "300750"
    name: str = "宁德时代"
    direction: str = "up"
    dispatch_external: bool = False


class DigestSendBody(BaseModel):
    slot: Optional[str] = None
    dispatch_external: bool = True


class MuteSymbolBody(BaseModel):
    symbol: str = Field(..., min_length=1, max_length=24)
    minutes: int = Field(60, ge=1, le=1440)


class AuthLoginBody(BaseModel):
    token: str = Field(..., min_length=1, max_length=512)


AUTH_COOKIE_NAME = "ivn_session"
_AUTH_EXEMPT_PATHS = {"/api/health", "/api/auth/status", "/api/auth/login", "/api/auth/logout"}


def _session_cookie_value(api_token: str) -> str:
    return hmac.new(api_token.encode("utf-8"), b"ivn-session-cookie-v1", hashlib.sha256).hexdigest()


def _is_request_authenticated(request: Request, required: str) -> bool:
    if not required:
        return True
    provided = (request.headers.get("x-api-token") or "").strip()
    if not provided:
        auth_h = request.headers.get("authorization") or ""
        if auth_h.lower().startswith("bearer "):
            provided = auth_h[7:].strip()
    if not provided:
        provided = (request.query_params.get("token") or "").strip()
    if provided and hmac.compare_digest(provided, required):
        return True
    cookie_val = (request.cookies.get(AUTH_COOKIE_NAME) or "").strip()
    if cookie_val and hmac.compare_digest(cookie_val, _session_cookie_value(required)):
        return True
    return False


def create_app(
    *,
    storage: Optional[Storage] = None,
    monitor: Optional[MonitorService] = None,
    enable_background_monitor: Optional[bool] = None,
) -> FastAPI:
    db = storage or Storage()
    dispatcher = NotificationDispatcher(db)
    mon = monitor or MonitorService(db, adapter=market_data, pulse=pulse_service, dispatcher=dispatcher, broker=realtime_broker)
    auto_start = settings.auto_monitor_enabled if enable_background_monitor is None else bool(enable_background_monitor)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        realtime_broker.reopen()
        if auto_start:
            mon.start()
        yield
        mon.stop()
        realtime_broker.close_all()
        db.close()

    app = FastAPI(
        title="分时通知系统 (Intraday Volume Notifier)",
        version=__version__,
        lifespan=lifespan,
    )
    app.state.storage = db
    app.state.monitor = mon
    app.state.dispatcher = dispatcher

    # 可选极简访问令牌中间件（配置 IVN_API_TOKEN 时保护所有业务 /api/*，支持 Header / Bearer / Query / HttpOnly Cookie）
    @app.middleware("http")
    async def optional_token_guard(request: Request, call_next):
        required = settings.api_token
        path = request.url.path
        if not required or path in _AUTH_EXEMPT_PATHS or not path.startswith("/api/"):
            return await call_next(request)
        if not _is_request_authenticated(request, required):
            return JSONResponse(status_code=401, content={"status": "error", "message": "Unauthorized: 缺少或无效的访问令牌"})
        return await call_next(request)

    @app.get("/api/auth/status")
    def api_auth_status(request: Request):
        required = settings.api_token
        return {
            "status": "ok",
            "auth_required": bool(required),
            "authenticated": _is_request_authenticated(request, required),
        }

    @app.post("/api/auth/login")
    def api_auth_login(body: AuthLoginBody, request: Request):
        required = settings.api_token
        if not required:
            return {"status": "ok", "auth_required": False, "authenticated": True}
        if not hmac.compare_digest(body.token.strip(), required):
            raise HTTPException(status_code=401, detail="访问口令错误，请重试")
        is_https = (
            request.url.scheme == "https"
            or (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower() == "https"
        )
        resp = JSONResponse({"status": "ok", "auth_required": True, "authenticated": True})
        resp.set_cookie(
            key=AUTH_COOKIE_NAME,
            value=_session_cookie_value(required),
            max_age=30 * 86400,
            httponly=True,
            samesite="lax",
            secure=is_https,
            path="/",
        )
        return resp

    @app.post("/api/auth/logout")
    def api_auth_logout():
        resp = JSONResponse({"status": "ok", "authenticated": False})
        resp.delete_cookie(key=AUTH_COOKIE_NAME, path="/")
        return resp

    # ------------------------------------------------------------------
    # 系统健康与概览
    # ------------------------------------------------------------------
    @app.get("/api/health", tags=["system"])
    def health():
        http_health = host_guard.snapshot()
        degraded = [k for k, v in http_health.items() if v.get("status") != "healthy"]
        return {
            "status": "degraded" if degraded else "ok",
            "version": __version__,
            "cn_time": now_cn().strftime("%Y-%m-%d %H:%M:%S"),
            "uptime_seconds": round(time.monotonic() - _STARTED_AT, 1),
            "rss_mb": get_rss_mb(),
            "session": get_market_session(),
            "monitor": mon.status_summary(),
            "db": db.stats(),
            "degraded_sources": degraded,
            "http_health": http_health,
        }

    @app.get("/api/overview", tags=["dashboard"])
    def overview():
        return {
            "status": "success",
            "data": {
                "session": get_market_session(),
                "monitor": mon.status_summary(),
                "db": db.stats(),
                "rules": db.get_rules(),
                "pulse": mon.get_pulse_snapshot(force=False),
                "breadth": mon.get_breadth_snapshot(force=False),
                "global": mon.get_global_snapshot(force=False),
                "watchlist": mon.get_watchlist_snapshots(),
                "radar": mon.get_radar_snapshot(),
                "recent_events": db.list_events(limit=40),
            },
        }

    # ------------------------------------------------------------------
    # 五指数 5m 去 U 脉搏
    # ------------------------------------------------------------------
    @app.get("/api/pulse", tags=["pulse"])
    def get_pulse(force: bool = Query(False)):
        data = mon.get_pulse_snapshot(force=force)
        return {"status": "success", "data": data}

    @app.get("/api/global", tags=["global"])
    def get_global(force: bool = Query(False)):
        data = mon.get_global_snapshot(force=force)
        return {"status": "success", "data": data}

    # ------------------------------------------------------------------
    # 自选盯盘与个股 1m 分时详情
    # ------------------------------------------------------------------
    @app.get("/api/watchlist", tags=["watchlist"])
    def get_watchlist():
        return {"status": "success", "data": mon.get_watchlist_snapshots()}

    @app.post("/api/watchlist", tags=["watchlist"])
    def upsert_watchlist(body: WatchlistUpsertBody):
        try:
            payload = body.model_dump(exclude_unset=True)
            item = db.upsert_watchlist_item(payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        # 若未填写名称，尽力做一次轻量快照反查
        if not item.get("name"):
            try:
                q_map = mon.adapter.fetch_batch_quotes([item["code"]])
                q = q_map.get(item["code"])
                if q and q.get("name"):
                    db.update_stock_name_if_empty(item["code"], q["name"])
                    item["name"] = q["name"]
            except Exception:
                pass
        return {"status": "success", "data": item}

    @app.delete("/api/watchlist/{code}", tags=["watchlist"])
    def delete_watchlist(code: str):
        norm = normalize_stock_code(code)
        if not norm:
            raise HTTPException(status_code=400, detail="无效证券代码")
        deleted = db.delete_watchlist_item(norm)
        if not deleted:
            raise HTTPException(status_code=404, detail="标的未在盯盘列表中")
        mon.remove_watchlist_snapshot(norm)
        return {"status": "success", "code": norm}

    @app.get("/api/stock/{code}/minute", tags=["watchlist"])
    def get_stock_minute(code: str, force: bool = Query(False)):
        norm = normalize_stock_code(code)
        if not norm:
            raise HTTPException(status_code=400, detail="无效证券代码")
        rules = db.get_rules()
        watch_item = db.get_watchlist_item(norm) or {}
        spike_thr = float(watch_item.get("minute_spike_ratio") or rules.get("minute_spike_ratio", 3.0))
        min_amt = float(watch_item.get("minute_min_amount_wan") or rules.get("minute_min_amount_wan", 300.0))
        raw = mon.adapter.fetch_minute_series(norm, ttl_sec=0.0 if force else 15.0)
        bars = annotate_minute_series(raw.get("bars") or [], spike_ratio=spike_thr, min_amount_wan=min_amt)
        return {
            "status": "success",
            "data": {
                **raw,
                "bars": bars,
                "spike_ratio_threshold": spike_thr,
                "min_amount_wan_threshold": min_amt,
                "defense_price": watch_item.get("defense_price"),
                "target_price": watch_item.get("target_price"),
                "spike_count": sum(1 for b in bars if b.get("anomaly") is not None),
            },
        }

    # ------------------------------------------------------------------
    # 活跃 TOP 60 放量雷达
    # ------------------------------------------------------------------
    @app.get("/api/radar", tags=["radar"])
    def get_radar():
        return {"status": "success", "data": mon.get_radar_snapshot()}

    # ------------------------------------------------------------------
    # 异动事件历史、手动巡检与模拟演练
    # ------------------------------------------------------------------
    @app.get("/api/events", tags=["events"])
    def list_events(
        limit: int = Query(80, ge=1, le=500),
        symbol: Optional[str] = None,
        scope: Optional[str] = None,
        severity: Optional[str] = None,
        direction: Optional[str] = None,
        trade_date: Optional[str] = None,
    ):
        rows = db.list_events(
            limit=limit,
            symbol=symbol,
            scope=scope,
            severity=severity,
            direction=direction,
            trade_date=trade_date,
        )
        return {"status": "success", "data": rows}

    @app.get("/api/events/export.csv", tags=["events"])
    def export_events_csv(limit: int = Query(300, ge=1, le=2000)):
        rows = db.list_events(limit=limit)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["ID", "日期", "时间", "来源", "代码", "名称", "规则", "方向", "级别", "价格", "涨跌幅%", "量比", "成交额(万)", "+5m涨跌%", "+15m涨跌%", "+30m涨跌%", "标题", "详情"])
        for r in rows:
            outcomes = ((r.get("metrics") or {}).get("outcomes") or {}) if isinstance(r.get("metrics"), dict) else {}
            writer.writerow([
                r.get("id"),
                r.get("trade_date"),
                r.get("event_time"),
                r.get("scope"),
                r.get("symbol"),
                r.get("name"),
                r.get("rule_type"),
                r.get("direction"),
                r.get("severity"),
                r.get("price"),
                r.get("change_pct"),
                r.get("vol_ratio"),
                r.get("amount_wan"),
                outcomes.get("ret_5m"),
                outcomes.get("ret_15m"),
                outcomes.get("ret_30m"),
                r.get("title"),
                r.get("summary"),
            ])
        return PlainTextResponse(
            content="\ufeff" + buf.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="intraday_alerts.csv"'},
        )

    @app.delete("/api/events", tags=["events"])
    def clear_events(simulated_only: bool = Query(False)):
        removed = db.clear_events(simulated_only=simulated_only)
        return {"status": "success", "deleted": removed}

    @app.post("/api/scan/now", tags=["monitor"])
    def trigger_scan_now(notify: bool = Query(False)):
        res = mon.run_cycle(force=True, allow_notify=notify)
        return {"status": "success", "data": res}

    @app.post("/api/alerts/simulate", tags=["monitor"])
    def simulate_alert(body: SimulateAlertBody):
        ev = mon.trigger_simulated_alert(
            symbol=normalize_stock_code(body.symbol) or "300750",
            name=(body.name or "宁德时代").strip()[:24],
            direction="down" if body.direction == "down" else "up",
            dispatch_external=bool(body.dispatch_external),
        )
        return {"status": "success", "data": ev}

    @app.post("/api/digest/send", tags=["monitor"])
    def send_digest_now(body: DigestSendBody = DigestSendBody()):
        ev = mon.send_digest(slot=body.slot, dispatch_external=bool(body.dispatch_external))
        return {"status": "success", "data": ev}

    @app.post("/api/alerts/mute", tags=["events"])
    def mute_alert_symbol(body: MuteSymbolBody):
        try:
            info = db.mute_symbol(body.symbol, minutes=body.minutes)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"status": "success", "data": info}

    # ------------------------------------------------------------------
    # 规则配置
    # ------------------------------------------------------------------
    @app.get("/api/rules", tags=["rules"])
    def get_rules():
        return {"status": "success", "data": db.get_rules()}

    @app.put("/api/rules", tags=["rules"])
    def update_rules(patch: Dict[str, Any]):
        try:
            updated = db.update_rules(patch or {})
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"status": "success", "data": updated}

    # ------------------------------------------------------------------
    # 多通道通知管理
    # ------------------------------------------------------------------
    @app.get("/api/channels", tags=["channels"])
    def list_channels():
        return {"status": "success", "data": db.list_channels(mask_secrets=True)}

    @app.post("/api/channels", tags=["channels"])
    def create_channel(body: ChannelCreateBody):
        from app.notifier import validate_channel_target

        try:
            validate_channel_target(body.channel_type, body.target, body.secret, body.extra)
            ch = db.create_channel(body.model_dump())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"status": "success", "data": ch}

    @app.put("/api/channels/{channel_id}", tags=["channels"])
    def update_channel(channel_id: int, body: ChannelUpdateBody):
        from app.notifier import validate_channel_target

        existing = db.get_channel(channel_id, mask_secrets=False)
        if existing is None:
            raise HTTPException(status_code=404, detail="通知通道不存在")
        patch = body.model_dump(exclude_unset=True)
        eff_type = patch.get("channel_type") or existing["channel_type"]
        eff_target = (patch.get("target") or "").strip() or existing["target"]
        eff_secret = (patch.get("secret") or "").strip() or existing["secret"] if "secret" in patch and patch["secret"] is not None else existing["secret"]
        eff_extra = patch.get("extra") if isinstance(patch.get("extra"), dict) else existing["extra"]
        try:
            validate_channel_target(eff_type, eff_target, eff_secret, eff_extra)
            ch = db.update_channel(channel_id, patch)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"status": "success", "data": ch}

    @app.delete("/api/channels/{channel_id}", tags=["channels"])
    def delete_channel(channel_id: int):
        if not db.delete_channel(channel_id):
            raise HTTPException(status_code=404, detail="通知通道不存在")
        return {"status": "success", "id": channel_id}

    @app.post("/api/channels/{channel_id}/test", tags=["channels"])
    def test_channel(channel_id: int):
        ch = db.get_channel(channel_id, mask_secrets=False)
        if ch is None:
            raise HTTPException(status_code=404, detail="通知通道不存在")
        cur = now_cn()
        test_event = {
            "trade_date": cur.strftime("%Y-%m-%d"),
            "event_time": cur.strftime("%H:%M:%S"),
            "scope": "system",
            "symbol": "TEST",
            "name": "连通性测试",
            "rule_type": "channel_test",
            "direction": "up",
            "severity": "warn",
            "title": "分时通知系统 · 通道连通性测试",
            "summary": f"如果您收到此消息，说明通知通道「{ch['name']}」配置成功，盘中异动将实时推送至此。",
            "price": None,
            "change_pct": None,
            "vol_ratio": 3.20,
            "amount_wan": 880.0,
        }
        ok, msg = dispatcher.send_single(ch, test_event)
        return {"status": "success" if ok else "error", "ok": ok, "message": msg}

    # ------------------------------------------------------------------
    # SSE 实时异动与心跳推送流
    # ------------------------------------------------------------------
    @app.get("/api/stream", tags=["realtime"])
    async def stream_events(request: Request, once: bool = Query(False)):
        async def _gen():
            sub, queue = realtime_broker.subscribe()
            try:
                yield realtime_broker.format_sse(
                    "hello",
                    {
                        "version": __version__,
                        "session": get_market_session(),
                        "rss_mb": get_rss_mb(),
                    },
                )
                if once:
                    return
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        item = await asyncio.wait_for(queue.get(), timeout=15.0)
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    if item is None:
                        break
                    ev_name, payload = item
                    yield realtime_broker.format_sse(ev_name, payload)
            except asyncio.CancelledError:
                return
            finally:
                realtime_broker.unsubscribe(sub)

        return StreamingResponse(
            _gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # ------------------------------------------------------------------
    # 静态前端托管（仅 4 个轻量静态文件，零构建工具）
    # ------------------------------------------------------------------
    if WEB_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

        @app.get("/", include_in_schema=False)
        def serve_index():
            return FileResponse(
                str(WEB_DIR / "index.html"),
                headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
            )

    return app


app = create_app()
