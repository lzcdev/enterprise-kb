"""刷新令牌（Refresh Token）：短期 access token + 长期可轮换刷新令牌。

为什么需要 refresh token？
    access token 一旦签发在有效期内不可撤销（无状态 JWT 的代价）。配合账号体系后
    虽然每次请求会回查账号状态，但把 access token 有效期拉长仍会放大泄露风险；
    正确做法是 access token 短效（生产建议 15 分钟左右）+ refresh token 长效。
    刷新时才访问服务端，换取新的 access token。

设计要点（对齐 OAuth 2.0 安全最佳实践）：
- 不透明随机串而非 JWT：既然每次刷新都要查存储，存查表更简单，也避免把身份信息
  散落在两个 token 里；存储里只放 SHA-256 哈希，数据库/Redis 泄露也拿不到原 token。
- 每次刷新轮换（rotation）：旧 refresh token 立即标记已用，签发同家族的新 token。
- 重放检测：已用过的 token 再次出现，说明凭据可能被窃取（合法用户已轮换到新 token），
  立即吊销整个会话家族（family），强制重新登录。并发刷新中落后的那个请求也会触发，
  但宁可多登一次也不能放过重放。
- 绑定账号状态：token 记录签发时的 token_version，改密/停用/重置 MFA 后
  token_version 变化，旧 refresh token 全部失效（与 access token 同一套版本机制）。
- 存储跟随 RATE_LIMIT_BACKEND：prototype 档用进程内字典，生产档（redis）多副本共享。
"""
from __future__ import annotations

import hashlib
import json
import secrets
import threading
import time
import uuid
from dataclasses import dataclass, replace
from typing import Optional, Protocol, runtime_checkable

from app.config import settings
from app.observability.tracing import log_event
from app.security.users import User, UserService


class InvalidRefreshTokenError(Exception):
    """refresh token 无效（不存在 / 过期 / 已吊销 / 被重放）。

    reused=True 表示检测到已轮换 token 被再次使用（疑似窃取），API 层据此记录审计事件。
    """

    def __init__(self, message: str, *, reused: bool = False, username: str = ""):
        super().__init__(message)
        self.reused = reused
        self.username = username


@dataclass
class RefreshTokenRecord:
    token_hash: str
    username: str
    tenant_id: str
    token_version: int
    family_id: str        # 同一登录会话（一次登录 + 后续轮换）共享的家族 ID
    issued_at: float
    expires_at: float
    used_at: float = 0.0  # 非 0 表示已轮换过（再次出现即重放）
    revoked: bool = False


def hash_refresh_token(token: str) -> str:
    """只存哈希：存储泄露也无法还原出可用 token。"""
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


@runtime_checkable
class RefreshTokenStore(Protocol):
    def save(self, record: RefreshTokenRecord) -> None: ...
    def get(self, token_hash: str) -> Optional[RefreshTokenRecord]: ...
    def mark_used(self, token_hash: str, expires_at: float) -> bool: ...  # 原子：已用/已吊销返回 False
    def revoke_family(self, family_id: str) -> None: ...


class InMemoryRefreshTokenStore:
    """进程内刷新令牌表：零依赖，原型与单测用。"""

    def __init__(self, family_ttl_seconds: int):
        self.family_ttl_seconds = family_ttl_seconds
        self._records: dict[str, RefreshTokenRecord] = {}
        self._revoked_families: dict[str, float] = {}  # family_id -> 吊销截止时间
        self._lock = threading.RLock()

    def _prune(self, now: float) -> None:
        if len(self._records) > 1000:
            self._records = {k: v for k, v in self._records.items()
                             if v.expires_at > now}
        self._revoked_families = {k: v for k, v in self._revoked_families.items()
                                  if v > now}

    def save(self, record: RefreshTokenRecord) -> None:
        with self._lock:
            self._prune(time.time())
            self._records[record.token_hash] = replace(record)

    def get(self, token_hash: str) -> Optional[RefreshTokenRecord]:
        with self._lock:
            rec = self._records.get(token_hash)
            if rec is None:
                return None
            now = time.time()
            rec = replace(rec)
            if self._revoked_families.get(rec.family_id, 0) > now:
                rec.revoked = True
            return rec

    def mark_used(self, token_hash: str, expires_at: float) -> bool:
        with self._lock:
            rec = self._records.get(token_hash)
            if rec is None or rec.revoked or rec.used_at:
                return False
            self._records[token_hash] = replace(rec, used_at=time.time())
            return True

    def revoke_family(self, family_id: str) -> None:
        with self._lock:
            self._revoked_families[family_id] = time.time() + self.family_ttl_seconds


class RedisRefreshTokenStore:
    """Redis 版刷新令牌表：多副本共享，键带 TTL 自动清理。

    三个键前缀：
    - kb:rt:<hash>            记录本体（JSON），TTL = token 剩余有效期
    - kb:rt:used:<hash>       已轮换标记（SET NX 原子抢占），TTL 同 token
    - kb:rt:revoked:<family>  家族吊销标记，TTL = refresh token 最长有效期
    """

    def __init__(self, family_ttl_seconds: int, redis_url: Optional[str] = None):
        try:
            import redis  # 延迟导入：只有选 redis 后端才需要装
        except ImportError as exc:
            raise RuntimeError(
                "RATE_LIMIT_BACKEND=redis 时 refresh token 需要 redis 包：pip install redis"
            ) from exc
        self.family_ttl_seconds = family_ttl_seconds
        self._client = redis.Redis.from_url(redis_url or settings.REDIS_URL)

    @staticmethod
    def _record_key(token_hash: str) -> str:
        return f"kb:rt:{token_hash}"

    @staticmethod
    def _used_key(token_hash: str) -> str:
        return f"kb:rt:used:{token_hash}"

    @staticmethod
    def _revoked_key(family_id: str) -> str:
        return f"kb:rt:revoked:{family_id}"

    def save(self, record: RefreshTokenRecord) -> None:
        ttl = max(1, int(record.expires_at - time.time()))
        self._client.setex(self._record_key(record.token_hash), ttl,
                           json.dumps(record.__dict__))

    def get(self, token_hash: str) -> Optional[RefreshTokenRecord]:
        raw = self._client.get(self._record_key(token_hash))
        if not raw:
            return None
        try:
            rec = RefreshTokenRecord(**json.loads(raw))
        except (TypeError, ValueError):
            return None
        if self._client.exists(self._revoked_key(rec.family_id)):
            rec.revoked = True
        if self._client.exists(self._used_key(token_hash)):
            # Redis 版不存具体 used_at 时间，只关心"是否已用过"
            rec.used_at = 1.0
        return rec

    def mark_used(self, token_hash: str, expires_at: float) -> bool:
        ttl = max(1, int(expires_at - time.time()))
        # SET NX 原子：并发刷新时只有一个请求能抢到，其余视为重放
        return bool(self._client.set(self._used_key(token_hash), "1", nx=True, ex=ttl))

    def revoke_family(self, family_id: str) -> None:
        self._client.setex(self._revoked_key(family_id), self.family_ttl_seconds, "1")


class RefreshTokenService:
    """刷新令牌签发 / 轮换 / 吊销。只依赖 store 与 UserService，不碰 HTTP。"""

    def __init__(self, store: RefreshTokenStore, ttl_seconds: int):
        self._store = store
        self._ttl = ttl_seconds

    def issue(self, user: User, *, family_id: Optional[str] = None,
              ttl_seconds: Optional[int] = None) -> tuple[str, int]:
        """签发新 refresh token，返回 (原始 token, 有效秒数)。原始 token 只出现这一次。"""
        ttl = int(ttl_seconds or self._ttl)
        token = secrets.token_urlsafe(48)
        now = time.time()
        record = RefreshTokenRecord(
            token_hash=hash_refresh_token(token),
            username=user.username,
            tenant_id=user.tenant_id,
            token_version=user.token_version,
            family_id=family_id or uuid.uuid4().hex,
            issued_at=now,
            expires_at=now + ttl,
        )
        self._store.save(record)
        return token, ttl

    def rotate(self, token: str, user_service: UserService) -> tuple[User, str, int]:
        """用 refresh token 换新的一对（用户身份、新 refresh token、有效秒数）。

        失败一律抛 InvalidRefreshTokenError；检测到重放时吊销整个家族。
        """
        if not token:
            raise InvalidRefreshTokenError("refresh token 无效或已过期")
        rec = self._store.get(hash_refresh_token(token))
        if rec is None:
            raise InvalidRefreshTokenError("refresh token 无效或已过期")
        now = time.time()
        if rec.revoked or rec.expires_at <= now:
            raise InvalidRefreshTokenError("refresh token 已失效，请重新登录",
                                           username=rec.username)
        if rec.used_at:
            self._reuse_detected(rec)
        # 原子标记已用：并发刷新/重放只有一个能成功
        if not self._store.mark_used(rec.token_hash, rec.expires_at):
            self._reuse_detected(rec)

        user = user_service.get(rec.username)
        if (user is None or user.status != "active"
                or user.token_version != rec.token_version):
            # 改密/停用/重置 MFA 后 token_version 变化：旧 refresh token 一律失效
            self._store.revoke_family(rec.family_id)
            raise InvalidRefreshTokenError("refresh token 已失效，请重新登录",
                                           username=rec.username)

        new_token, ttl = self.issue(user, family_id=rec.family_id)
        return user, new_token, ttl

    def revoke(self, token: str) -> Optional[str]:
        """吊销该 refresh token 所属的整个会话家族（退出登录）。返回账号名（找不到返回 None）。"""
        if not token:
            return None
        rec = self._store.get(hash_refresh_token(token))
        if rec is None:
            return None
        self._store.revoke_family(rec.family_id)
        return rec.username

    def _reuse_detected(self, rec: RefreshTokenRecord) -> None:
        self._store.revoke_family(rec.family_id)
        log_event("refresh_token_reuse_detected", username=rec.username,
                  family_id=rec.family_id)
        raise InvalidRefreshTokenError(
            "refresh token 已失效，请重新登录", reused=True, username=rec.username)


_refresh_service: Optional[RefreshTokenService] = None


def build_refresh_service() -> RefreshTokenService:
    backend = (settings.RATE_LIMIT_BACKEND or "memory").lower()
    ttl = int(settings.REFRESH_TOKEN_TTL_SECONDS)
    if backend == "redis":
        store: RefreshTokenStore = RedisRefreshTokenStore(family_ttl_seconds=ttl)
    elif backend == "memory":
        store = InMemoryRefreshTokenStore(family_ttl_seconds=ttl)
    else:
        raise ValueError(f"未知 RATE_LIMIT_BACKEND: {backend}（refresh token 存储不支持）")
    return RefreshTokenService(store, ttl_seconds=ttl)


def get_refresh_service() -> RefreshTokenService:
    global _refresh_service
    if _refresh_service is None:
        _refresh_service = build_refresh_service()
    return _refresh_service


def _reset_refresh_tokens() -> None:
    """仅供测试：清空单例与内存中的令牌。"""
    global _refresh_service
    _refresh_service = None
