"""一次性邮件令牌：找回密码、邮箱验证链接里的那一串随机凭证。

与 refresh token / SSO ticket 同一条安全原则：
- 不透明随机串，存储里只存 SHA-256 哈希；
- 带用途（purpose）与有效期，消费一次即删（单次有效）；
- 记录签发时的账号 token_version 与邮箱：改密后旧重置链接失效、改邮箱后旧验证链接失效；
- 存储跟随 RATE_LIMIT_BACKEND：prototype 用进程内字典，生产档走 Redis 多副本共享。
"""
from __future__ import annotations

import hashlib
import json
import secrets
import threading
import time
from dataclasses import asdict, dataclass
from typing import Optional

from app.config import settings

PURPOSE_PASSWORD_RESET = "password_reset"
PURPOSE_EMAIL_VERIFY = "email_verify"


@dataclass
class EmailTokenRecord:
    purpose: str
    username: str
    email: str
    token_version: int
    expires_at: float


def hash_email_token(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


class InMemoryEmailTokenStore:
    """进程内令牌表：零依赖，原型/单测用。"""

    def __init__(self):
        self._items: dict[str, EmailTokenRecord] = {}
        self._lock = threading.Lock()

    def save(self, token_hash: str, record: EmailTokenRecord) -> None:
        with self._lock:
            now = time.time()
            # 顺手清理过期条目，避免内存无限增长
            self._items = {k: v for k, v in self._items.items() if v.expires_at > now}
            self._items[token_hash] = record

    def consume(self, token_hash: str) -> Optional[EmailTokenRecord]:
        with self._lock:
            record = self._items.pop(token_hash or "", None)
        if record is None or record.expires_at <= time.time():
            return None
        return record

    def peek(self, token_hash: str) -> Optional[EmailTokenRecord]:
        with self._lock:
            record = self._items.get(token_hash or "")
        if record is None or record.expires_at <= time.time():
            return None
        return record


class RedisEmailTokenStore:
    """Redis 版令牌表：多副本共享，键带 TTL 自动过期，GET+DEL 一次性消费。"""

    def __init__(self, redis_url: Optional[str] = None):
        try:
            import redis  # 延迟导入：只有选 redis 后端才需要装
        except ImportError as exc:
            raise RuntimeError(
                "RATE_LIMIT_BACKEND=redis 时邮件令牌需要 redis 包：pip install redis"
            ) from exc
        self._client = redis.Redis.from_url(redis_url or settings.REDIS_URL)

    @staticmethod
    def _key(token_hash: str) -> str:
        return f"kb:emailtoken:{token_hash}"

    def save(self, token_hash: str, record: EmailTokenRecord) -> None:
        ttl = max(1, int(record.expires_at - time.time()))
        self._client.setex(self._key(token_hash), ttl,
                           json.dumps(asdict(record), ensure_ascii=False))

    def consume(self, token_hash: str) -> Optional[EmailTokenRecord]:
        key = self._key(token_hash or "")
        pipe = self._client.pipeline()
        pipe.get(key)
        pipe.delete(key)
        raw = pipe.execute()[0]
        if not raw:
            return None
        try:
            record = EmailTokenRecord(**json.loads(raw))
        except (TypeError, ValueError):
            return None
        if record.expires_at <= time.time():
            return None
        return record

    def peek(self, token_hash: str) -> Optional[EmailTokenRecord]:
        raw = self._client.get(self._key(token_hash or ""))
        if not raw:
            return None
        try:
            record = EmailTokenRecord(**json.loads(raw))
        except (TypeError, ValueError):
            return None
        if record.expires_at <= time.time():
            return None
        return record


_token_store = None


def _get_token_store():
    global _token_store
    if _token_store is None:
        if settings.RATE_LIMIT_BACKEND == "redis":
            _token_store = RedisEmailTokenStore()
        else:
            _token_store = InMemoryEmailTokenStore()
    return _token_store


def _reset_email_token_store() -> None:
    """仅供测试：清空令牌存储单例。"""
    global _token_store
    _token_store = None


def issue_email_token(purpose: str, username: str, email: str,
                      token_version: int, *, ttl_seconds: Optional[int] = None) -> str:
    """签发一次性邮件令牌：返回原始 token（只出现在邮件链接里），存储只留哈希。"""
    ttl = int(ttl_seconds or settings.EMAIL_TOKEN_TTL_SECONDS)
    token = secrets.token_urlsafe(32)
    record = EmailTokenRecord(
        purpose=purpose,
        username=username,
        email=email,
        token_version=int(token_version),
        expires_at=time.time() + ttl,
    )
    _get_token_store().save(hash_email_token(token), record)
    return token


def consume_email_token(purpose: str, token: str) -> Optional[EmailTokenRecord]:
    """消费令牌：单次有效，返回记录（用途不匹配返回 None，且令牌同样被消费作废）。"""
    record = _get_token_store().consume(hash_email_token(token))
    if record is None or record.purpose != purpose:
        return None
    return record


def peek_email_token(purpose: str, token: str) -> Optional[EmailTokenRecord]:
    """只读查看令牌（不消费）：用于先校验新口令策略，避免口令不合法就把链接烧掉。"""
    record = _get_token_store().peek(hash_email_token(token))
    if record is None or record.purpose != purpose:
        return None
    return record
