"""
超轻量线程安全 HTTP 客户端（专为 1C/512MB 与海外/国内双环境设计）：
- 强制 trust_env=False（绕开本地/系统代理干扰国内财经接口，支持 IVN_HTTP_PROXY 显式配置）
- 连接/读取超时分离，防 TCP 黑洞长期挂死
- 子域名级节流、半开熔断器与最近 60 次健康度统计
- 严格受控的连接池（pool_size=4）与小容量故障缓存，杜绝堆内存膨胀
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from contextlib import contextmanager
from typing import Any, Deque, Dict, Iterator, Optional, Tuple
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter

from app.config import settings

logger = logging.getLogger(__name__)

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


class CircuitOpenError(RuntimeError):
    """目标域名处于熔断窗口时快速失败。"""


class HostGuard:
    """子域名级限流、半开熔断与健康度统计。"""

    RULES: Tuple[Tuple[str, Tuple[int, float]], ...] = (
        ("qt.gtimg.cn", (4, 0.04)),
        ("proxy.finance.qq.com", (3, 0.06)),
        ("money.finance.sina.com.cn", (3, 0.08)),
        ("vip.stock.finance.sina.com.cn", (2, 0.10)),
        ("hq.sinajs.cn", (4, 0.05)),
        ("query1.finance.yahoo.com", (2, 0.08)),
    )

    def __init__(self, failure_threshold: int = 5, recovery_timeout: float = 30.0, window: int = 60) -> None:
        self._failure_threshold = max(1, int(failure_threshold))
        self._recovery_timeout = max(2.0, float(recovery_timeout))
        self._window = max(10, int(window))
        self._lock = threading.Lock()
        self._buckets: Dict[str, Dict[str, Any]] = {}
        self._failures: Dict[str, int] = {}
        self._opened_until: Dict[str, float] = {}
        self._records: Dict[str, Deque[Tuple[bool, float]]] = {}
        self._last_error: Dict[str, Tuple[float, str]] = {}

    @classmethod
    def _bucket_and_rule(cls, url: str) -> Tuple[str, int, float]:
        host = (urlparse(str(url or "")).hostname or "default").lower()
        for suf, (max_conc, min_gap) in cls.RULES:
            if host == suf or host.endswith("." + suf):
                return suf, max_conc, min_gap
        return host or "default", 4, 0.03

    def _get_bucket(self, bucket: str, max_conc: int) -> Dict[str, Any]:
        with self._lock:
            st = self._buckets.get(bucket)
            if st is None:
                st = {
                    "sem": threading.Semaphore(max_conc),
                    "gap_lock": threading.Lock(),
                    "last_ts": 0.0,
                }
                self._buckets[bucket] = st
            return st

    def _check_circuit(self, bucket: str) -> None:
        now = time.monotonic()
        with self._lock:
            until = self._opened_until.get(bucket, 0.0)
            if until > now:
                raise CircuitOpenError(f"Circuit open for {bucket} ({until - now:.1f}s remaining)")

    def _record(self, bucket: str, ok: bool, elapsed_ms: float, err_msg: str = "") -> None:
        now = time.monotonic()
        with self._lock:
            dq = self._records.setdefault(bucket, deque(maxlen=self._window))
            dq.append((ok, max(0.0, elapsed_ms)))
            if ok:
                self._failures.pop(bucket, None)
                self._opened_until.pop(bucket, None)
            else:
                if err_msg:
                    self._last_error[bucket] = (time.time(), err_msg[:160])
                cnt = self._failures.get(bucket, 0) + 1
                self._failures[bucket] = cnt
                if cnt >= self._failure_threshold:
                    self._opened_until[bucket] = now + self._recovery_timeout

    @contextmanager
    def guard(self, url: str) -> Iterator[None]:
        bucket, max_conc, min_gap = self._bucket_and_rule(url)
        self._check_circuit(bucket)
        st = self._get_bucket(bucket, max_conc)
        t0 = time.monotonic()
        with st["sem"]:
            if min_gap > 0:
                with st["gap_lock"]:
                    wait_s = st["last_ts"] + min_gap - time.monotonic()
                    if wait_s > 0:
                        time.sleep(wait_s)
                    st["last_ts"] = time.monotonic()
            try:
                yield
                self._record(bucket, True, (time.monotonic() - t0) * 1000.0)
            except Exception as exc:
                self._record(bucket, False, (time.monotonic() - t0) * 1000.0, str(exc))
                raise

    def snapshot(self) -> Dict[str, Dict[str, Any]]:
        now = time.monotonic()
        out: Dict[str, Dict[str, Any]] = {}
        with self._lock:
            for bucket, dq in sorted(self._records.items()):
                n = len(dq)
                if not n:
                    continue
                ok_cnt = sum(1 for ok, _ in dq if ok)
                lats = sorted(ms for _, ms in dq)
                p95 = lats[min(n - 1, int(n * 0.95))]
                sr = round(ok_cnt / n * 100.0, 1)
                until = self._opened_until.get(bucket, 0.0)
                cb_open = until > now
                err_info = self._last_error.get(bucket)
                out[bucket] = {
                    "samples": n,
                    "ok": ok_cnt,
                    "error": n - ok_cnt,
                    "success_rate_pct": sr,
                    "status": "down" if cb_open else ("healthy" if sr >= 85.0 else ("degraded" if sr >= 50.0 else "down")),
                    "circuit_open_sec": round(until - now, 1) if cb_open else 0.0,
                    "avg_ms": round(sum(lats) / n, 1),
                    "p95_ms": round(p95, 1),
                    "last_error": err_info[1] if err_info else None,
                }
        return out

    def reset(self) -> None:
        with self._lock:
            self._failures.clear()
            self._opened_until.clear()
            self._records.clear()
            self._last_error.clear()


host_guard = HostGuard()


class LightHttpClient:
    """线程局部 Session + 自动重置断连连接池。"""

    def __init__(self, pool_size: int = 4, timeout: Tuple[float, float] = (3.0, 6.0)) -> None:
        self._pool_size = max(2, int(pool_size))
        self._timeout = timeout
        self._tls = threading.local()

    def session(self) -> requests.Session:
        sess = getattr(self._tls, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.trust_env = settings.trust_env_proxy
            if settings.http_proxy:
                sess.proxies = {"http": settings.http_proxy, "https": settings.http_proxy}
            adapter = HTTPAdapter(pool_connections=self._pool_size, pool_maxsize=self._pool_size)
            sess.mount("http://", adapter)
            sess.mount("https://", adapter)
            sess.headers.update({"User-Agent": DEFAULT_UA})
            self._tls.session = sess
        return sess

    def reset_session(self) -> None:
        sess = getattr(self._tls, "session", None)
        if sess is not None:
            try:
                sess.close()
            except Exception:
                pass
            self._tls.session = None

    def get(
        self,
        url: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[Tuple[float, float]] = None,
        retries: int = 1,
    ) -> requests.Response:
        eff_timeout = timeout or self._timeout
        attempts = max(1, int(retries) + 1)
        last_exc: Optional[Exception] = None
        for idx in range(attempts):
            req_headers = dict(headers or {})
            if idx > 0:
                req_headers["Connection"] = "close"
            try:
                with host_guard.guard(url):
                    resp = self.session().get(url, params=params, headers=req_headers, timeout=eff_timeout)
                    if resp.status_code == 429 or resp.status_code >= 500:
                        resp.raise_for_status()
                    return resp
            except CircuitOpenError:
                raise
            except requests.RequestException as exc:
                last_exc = exc
                self.reset_session()
                if idx + 1 < attempts:
                    time.sleep(0.25 * (idx + 1))
                else:
                    raise
        assert last_exc is not None
        raise last_exc

    def post_json(
        self,
        url: str,
        payload: Dict[str, Any],
        *,
        headers: Optional[Dict[str, str]] = None,
        timeout: Tuple[float, float] = (3.5, 8.0),
        retries: int = 1,
    ) -> requests.Response:
        import json

        base_headers = {"Content-Type": "application/json; charset=utf-8"}
        if headers:
            base_headers.update(headers)
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        attempts = max(1, int(retries) + 1)
        last_exc: Optional[Exception] = None
        last_resp: Optional[requests.Response] = None
        for idx in range(attempts):
            req_headers = dict(base_headers)
            if idx > 0:
                req_headers["Connection"] = "close"
            try:
                resp = self.session().post(url, data=body, headers=req_headers, timeout=timeout)
                last_resp = resp
                if (resp.status_code == 429 or resp.status_code >= 500) and idx + 1 < attempts:
                    self.reset_session()
                    time.sleep(0.3 * (idx + 1))
                    continue
                return resp
            except requests.RequestException as exc:
                last_exc = exc
                self.reset_session()
                if idx + 1 < attempts:
                    time.sleep(0.3 * (idx + 1))
                else:
                    raise
        if last_resp is not None:
            return last_resp
        assert last_exc is not None
        raise last_exc


http_client = LightHttpClient()
