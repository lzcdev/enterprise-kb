"""会话记忆实现。

设计要点：
1. 为什么不在前端传历史：前端传的历史可被篡改（伪造 assistant 消息注入 prompt），
   必须由服务端存。这也是为什么 SessionStore 的 key 带 tenant_id。
2. 为什么要截断：token 窗口有限、成本随历史线性增长。保留最近 N 轮是标准做法，
   生产还会做摘要压缩（把老对话压成一段 summary）。
3. 为什么要 TTL 和容量上限：只截断单会话轮数不够——会话条目本身永不清理会
   导致内存单调增长（被遗弃的 session_id 永远占着）。TTL 让闲置会话自动过期，
   max_sessions 限制总条目数（超限时淘汰最久未活动的）。
4. 多副本部署要用 Redis 档：进程内实现各副本不共享，同一 session_id 打到不同
   副本会丢上下文。Redis 实现走同一 SessionStore 协议，调用方无感。
"""
from collections import defaultdict
from threading import Lock
import time

from app.config import settings
from app.interfaces import SessionStore


class InMemorySessionStore(SessionStore):
    """进程内会话存储。key = (tenant_id, session_id) 复合键强制租户隔离。"""

    def __init__(self, max_turns: int = 6, *, ttl_seconds: int | None = None,
                 max_sessions: int | None = None):
        self._data: dict[tuple[str, str], list[dict]] = defaultdict(list)
        self._last_access: dict[tuple[str, str], float] = {}
        self.max_turns = max_turns
        # None 表示不启用（兼容老测试），工厂构造时注入配置值
        self.ttl_seconds = ttl_seconds
        self.max_sessions = max_sessions
        self._lock = Lock()

    def _evict_if_needed(self, now: float) -> None:
        """在锁内调用：清理过期会话 + 超容量时淘汰最久未活动的。"""
        if self.ttl_seconds and self.ttl_seconds > 0:
            expired = [k for k, t in self._last_access.items()
                       if now - t > self.ttl_seconds]
            for k in expired:
                self._data.pop(k, None)
                self._last_access.pop(k, None)
        if self.max_sessions and len(self._data) > self.max_sessions:
            # 按最后访问时间升序，淘汰最旧的直到回到上限
            oldest = sorted(self._last_access, key=self._last_access.get)[:-self.max_sessions]
            for k in oldest:
                self._data.pop(k, None)
                self._last_access.pop(k, None)

    def get(self, tenant_id: str, session_id: str) -> list[dict]:
        with self._lock:
            key = (tenant_id, session_id)
            if key in self._last_access and self.ttl_seconds and self.ttl_seconds > 0:
                if time.monotonic() - self._last_access[key] > self.ttl_seconds:
                    self._data.pop(key, None)
                    self._last_access.pop(key, None)
                    return []
            if key not in self._data:
                return []
            self._last_access[key] = time.monotonic()
            return list(self._data[key])

    def append(self, tenant_id: str, session_id: str, role: str, content: str) -> None:
        with self._lock:
            now = time.monotonic()
            key = (tenant_id, session_id)
            # 先淘汰过期的（避免复活已过期会话），再加入新内容，最后按容量淘汰。
            # 容量检查必须在 append 之后——否则新会话进来那一刻永远不超限。
            if self.ttl_seconds and self.ttl_seconds > 0:
                expired = [k for k, t in self._last_access.items()
                           if now - t > self.ttl_seconds]
                for k in expired:
                    self._data.pop(k, None)
                    self._last_access.pop(k, None)
            self._data[key].append({"role": role, "content": content})
            self._last_access[key] = now
            # 截断：user+assistant 算一轮，保留最近 max_turns 轮 = 2*max_turns 条
            limit = self.max_turns * 2
            if len(self._data[key]) > limit:
                self._data[key] = self._data[key][-limit:]
            self._evict_if_needed(now)

    def clear(self, tenant_id: str, session_id: str) -> None:
        with self._lock:
            key = (tenant_id, session_id)
            self._data.pop(key, None)
            self._last_access.pop(key, None)

    def count(self) -> int:
        """仅用于测试可观测。"""
        with self._lock:
            self._evict_if_needed(time.monotonic())
            return len(self._data)


class RedisSessionStore(SessionStore):
    """Redis 版会话存储：多副本共享 + 原生 TTL 自动过期。

    redis 包延迟导入——只有选了这个后端才需要装，prototype/CI 档零依赖。
    key 用复合字符串 `tenant_id:session_id`，值存 JSON 数组，SET 带 EX 过期。
    """

    def __init__(self, redis_url: str | None = None, *, max_turns: int = 6,
                 ttl_seconds: int | None = None):
        try:
            import redis  # 延迟导入：只选 redis 后端时才需要
        except ImportError as exc:
            raise RuntimeError(
                "SESSION_STORE_BACKEND=redis 需要安装 redis 包：pip install redis"
            ) from exc
        self._client = redis.Redis.from_url(redis_url or settings.REDIS_URL)
        self.max_turns = max_turns
        self.ttl_seconds = ttl_seconds or settings.SESSION_TTL_SECONDS

    def _key(self, tenant_id: str, session_id: str) -> str:
        return f"kb:sess:{tenant_id}:{session_id}"

    def get(self, tenant_id: str, session_id: str) -> list[dict]:
        import json
        raw = self._client.get(self._key(tenant_id, session_id))
        return json.loads(raw) if raw else []

    def append(self, tenant_id: str, session_id: str, role: str, content: str) -> None:
        import json
        key = self._key(tenant_id, session_id)
        # 注意：读-改-写非原子，高并发同一会话可能有竞态；生产应改 Redis 事务
        # (WATCH/MULTI) 或 Lua 脚本。作为可替换档位先提供基础能力，边界在此说明。
        history = self.get(tenant_id, session_id)
        history.append({"role": role, "content": content})
        history = history[-(self.max_turns * 2):]
        self._client.set(key, json.dumps(history, ensure_ascii=False),
                         ex=self.ttl_seconds)

    def clear(self, tenant_id: str, session_id: str) -> None:
        self._client.delete(self._key(tenant_id, session_id))


def build_session_store() -> SessionStore:
    """按配置构造会话存储：memory（默认，零依赖）/ redis（多副本共享）。"""
    if settings.SESSION_STORE_BACKEND == "redis":
        return RedisSessionStore()
    if settings.SESSION_STORE_BACKEND != "memory":
        raise ValueError(f"未知 SESSION_STORE_BACKEND: {settings.SESSION_STORE_BACKEND}")
    return InMemorySessionStore(ttl_seconds=settings.SESSION_TTL_SECONDS,
                                max_sessions=1000)
