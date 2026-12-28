"""
轻量级内存 SSE 实时广播中心（零线程池占用，优雅退出防 shutdown 挂起）。
同时广播两类事件：
- alert: 新增分时量能异动通知（驱动浏览器 Toast、桌面通知与提示音）
- tick:  监控快照更新（驱动指数脉搏、自选盯盘、活跃雷达自动局部刷新）
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import Any, Dict, Optional, Set, Tuple


class _Subscriber:
    __slots__ = ("loop", "queue")

    def __init__(self, loop: asyncio.AbstractEventLoop, queue: "asyncio.Queue[Optional[Tuple[str, Dict[str, Any]]]]") -> None:
        self.loop = loop
        self.queue = queue


class RealtimeBroker:
    def __init__(self, max_queue_size: int = 64) -> None:
        self._lock = threading.Lock()
        self._subscribers: Set[_Subscriber] = set()
        self._max_queue_size = max(16, int(max_queue_size))
        self._closed = False
        self._seq = 0

    def subscribe(self) -> Tuple[_Subscriber, "asyncio.Queue[Optional[Tuple[str, Dict[str, Any]]]]"]:
        loop = asyncio.get_running_loop()
        q: "asyncio.Queue[Optional[Tuple[str, Dict[str, Any]]]]" = asyncio.Queue(maxsize=self._max_queue_size)
        sub = _Subscriber(loop, q)
        with self._lock:
            if self._closed:
                q.put_nowait(None)
            else:
                self._subscribers.add(sub)
        return sub, q

    def unsubscribe(self, sub: _Subscriber) -> None:
        with self._lock:
            self._subscribers.discard(sub)

    def publish(self, event_name: str, payload: Dict[str, Any]) -> int:
        with self._lock:
            if self._closed:
                return self._seq
            self._seq += 1
            seq = self._seq
            item = (event_name, {"seq": seq, "ts": round(time.time(), 3), **payload})
            subs = list(self._subscribers)

        for sub in subs:
            self._enqueue(sub, item)
        return seq

    def _enqueue(self, sub: _Subscriber, item: Optional[Tuple[str, Dict[str, Any]]]) -> None:
        if sub.loop.is_closed():
            with self._lock:
                self._subscribers.discard(sub)
            return

        def _put() -> None:
            try:
                if sub.queue.full():
                    try:
                        sub.queue.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                sub.queue.put_nowait(item)
            except Exception:
                pass

        try:
            sub.loop.call_soon_threadsafe(_put)
        except RuntimeError:
            with self._lock:
                self._subscribers.discard(sub)

    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)

    def reopen(self) -> None:
        with self._lock:
            self._closed = False

    def close_all(self) -> None:
        with self._lock:
            self._closed = True
            subs = list(self._subscribers)
            self._subscribers.clear()
        for sub in subs:
            self._enqueue(sub, None)

    @staticmethod
    def format_sse(event_name: str, payload: Dict[str, Any]) -> str:
        return f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


realtime_broker = RealtimeBroker()
