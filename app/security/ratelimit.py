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


class RedisWindowLimiter:
    """Redis 版限流器：多副本共享计数，用 INCR + EXPIRE 做固定窗口。

    为什么是固定窗口而非滑动：Redis 做精确滑动窗口要 ZSET（按时间戳排序），
    成本更高；固定窗口用 INCR 计数、首次 KEY 不存在时设 EXPIRE，足够挡住
    "单租户打爆 LLM 配额"这个核心目标。边界效应（窗口衔接处最多 2 倍）
    在分钟级配额下可接受。

    redis 包延迟导入：只有选了这个后端才需要装，prototype/CI 档零依赖。
    """

    def __init__(self, max_calls: int, window_seconds: int,
                 redis_url: str | None = None):
        try:
            import redis  # 延迟导入
        except ImportError as exc:
            raise RuntimeError(
                "RATE_LIMIT_BACKEND=redis 需要安装 redis 包：pip install redis"
            ) from exc
        self.max_calls = max_calls
        self.window = window_seconds
        self._client = redis.Redis.from_url(redis_url or settings.REDIS_URL)

    def _key(self, key: str) -> str:
        return f"kb:ratelimit:{key}"

    def allow(self, key: str) -> bool:
        rkey = self._key(key)
        count = self._client.incr(rkey)
        if count == 1:
            # 首次计数才设过期，避免每次请求都重置窗口（那样永远不过期）
            self._client.expire(rkey, self.window)
        return count <= self.max_calls

    def reset(self, key: str | None = None) -> None:
        if key is None:
            # 生产需要 SCAN + DELETE 批量清；测试隔离用具体 key 即可
            raise NotImplementedError("Redis 档不支持无参 reset（全量清空）")
        self._client.delete(self._key(key))


# 模块级单例：与 API 的其它组件一样全进程共享计数。
_limiter: RateLimiter | None = None


def get_limiter() -> RateLimiter:
    global _limiter
    if _limiter is None:
        if settings.RATE_LIMIT_BACKEND == "redis":
            _limiter = RedisWindowLimiter(
                max_calls=settings.RATE_LIMIT_PER_MINUTE,
                window_seconds=settings.RATE_LIMIT_WINDOW_SECONDS,
            )
        elif settings.RATE_LIMIT_BACKEND == "memory":
            _limiter = SlidingWindowLimiter(
                max_calls=settings.RATE_LIMIT_PER_MINUTE,
                window_seconds=settings.RATE_LIMIT_WINDOW_SECONDS,
            )
        else:
            raise ValueError(f"未知 RATE_LIMIT_BACKEND: {settings.RATE_LIMIT_BACKEND}")
    return _limiter


# 登录失败防护：独立的限流器实例，按 IP + 用户名分桶。
# 不复用 get_limiter()：那个按租户 60 次/分钟，对暴力破解太宽松，而且登录前还没有租户身份。
# 后端跟随 RATE_LIMIT_BACKEND（生产用 redis 多副本共享）；窗口内成功/失败都计数，
# 上限 LOGIN_MAX_ATTEMPTS（默认 10 次/分钟）足够防脚本撞库又不影响正常用户。
_login_limiter: RateLimiter | None = None


def get_login_limiter() -> RateLimiter:
    global _login_limiter
    if _login_limiter is None:
        max_calls = settings.LOGIN_MAX_ATTEMPTS
        window = settings.LOGIN_WINDOW_SECONDS
        if settings.RATE_LIMIT_BACKEND == "redis":
            _login_limiter = RedisWindowLimiter(max_calls=max_calls, window_seconds=window)
        elif settings.RATE_LIMIT_BACKEND == "memory":
            _login_limiter = SlidingWindowLimiter(max_calls=max_calls, window_seconds=window)
        else:
            raise ValueError(f"未知 RATE_LIMIT_BACKEND: {settings.RATE_LIMIT_BACKEND}")
    return _login_limiter


def _reset_login_limiter() -> None:
    """仅供测试：清空登录限流器单例。"""
    global _login_limiter
    _login_limiter = None


# MFA 二次验证限流：6 位数字码只有 100 万种，没有限流等于允许线上枚举。
# 按 IP + 用户名分桶，默认 5 次/分钟；独立于登录限流，避免正常用户改密后验证被误伤。
_mfa_limiter: RateLimiter | None = None


def get_mfa_limiter() -> RateLimiter:
    global _mfa_limiter
    if _mfa_limiter is None:
        max_calls = settings.MFA_MAX_ATTEMPTS
        window = settings.MFA_WINDOW_SECONDS
        if settings.RATE_LIMIT_BACKEND == "redis":
            _mfa_limiter = RedisWindowLimiter(max_calls=max_calls, window_seconds=window)
        elif settings.RATE_LIMIT_BACKEND == "memory":
            _mfa_limiter = SlidingWindowLimiter(max_calls=max_calls, window_seconds=window)
        else:
            raise ValueError(f"未知 RATE_LIMIT_BACKEND: {settings.RATE_LIMIT_BACKEND}")
    return _mfa_limiter


def _reset_mfa_limiter() -> None:
    """仅供测试：清空 MFA 限流器单例。"""
    global _mfa_limiter
    _mfa_limiter = None


# 找回密码 / 邮箱验证发送限流：按 IP 分桶，防止拿接口刷邮件轰炸别人邮箱。
# 独立于登录限流：忘记密码的用户不应该因为之前登录失败被一起挡掉。
_email_limiter: RateLimiter | None = None


def get_email_limiter() -> RateLimiter:
    global _email_limiter
    if _email_limiter is None:
        max_calls = settings.EMAIL_MAX_ATTEMPTS
        window = settings.EMAIL_WINDOW_SECONDS
        if settings.RATE_LIMIT_BACKEND == "redis":
            _email_limiter = RedisWindowLimiter(max_calls=max_calls, window_seconds=window)
        elif settings.RATE_LIMIT_BACKEND == "memory":
            _email_limiter = SlidingWindowLimiter(max_calls=max_calls, window_seconds=window)
        else:
            raise ValueError(f"未知 RATE_LIMIT_BACKEND: {settings.RATE_LIMIT_BACKEND}")
    return _email_limiter


def _reset_email_limiter() -> None:
    """仅供测试：清空邮件发送限流器单例。"""
    global _email_limiter
    _email_limiter = None
