"""per-tenant 请求限流：防止单租户无限刷 /ask 打爆 LLM 配额。

为什么用滑动窗口而非固定窗口？
    固定窗口在边界会漏（59s 打 N 次 + 61s 再打 N 次，2 秒内 2N 次）。
    滑动窗口记录每次请求的时间戳，只统计"最近 window 秒内"的次数，
    任意时刻的滚动区间都受 max_calls 约束，边界不漏。

为什么按 tenant_id 分桶而不是全局？
    全局限流会让大租户挤掉小租户；按租户分桶才能做到公平配额。

并发安全：API 路由是同步 def（跑在线程池），多线程会同时读写窗口，
用 threading.Lock 保护；单进程内正确。

生产升级路径：多副本部署时进程内状态不一致（每个副本各记各的），
应换成 Redis 令牌桶。协议抽象在 RateLimiter，换实现不改调用方。
"""
from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from typing import Protocol, runtime_checkable

from app.config import settings


@runtime_checkable
class RateLimiter(Protocol):
    """限流器契约：allow 返回 True 表示放行、False 表示超限。"""

    def allow(self, key: str) -> bool: ...

    def reset(self, key: str | None = None) -> None: ...


class SlidingWindowLimiter:
    """进程内滑动窗口限流器。key 用 tenant_id。"""

    def __init__(self, max_calls: int, window_seconds: int):
        self.max_calls = max_calls
        self.window = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            bucket = self._hits[key]
            # 淘汰窗口外的旧时间戳：monotonic 不受系统时间回拨影响
            cutoff = now - self.window
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.max_calls:
                return False
            bucket.append(now)
            return True

    def reset(self, key: str | None = None) -> None:
        """清空计数：测试隔离用，或运维手动解封某租户。"""
        with self._lock:
            if key is None:
                self._hits.clear()
            else:
                self._hits.pop(key, None)


# 模块级单例：与 API 的其它组件一样全进程共享计数。
_limiter: SlidingWindowLimiter | None = None


def get_limiter() -> SlidingWindowLimiter:
    global _limiter
    if _limiter is None:
        _limiter = SlidingWindowLimiter(
            max_calls=settings.RATE_LIMIT_PER_MINUTE,
            window_seconds=settings.RATE_LIMIT_WINDOW_SECONDS,
        )
    return _limiter
