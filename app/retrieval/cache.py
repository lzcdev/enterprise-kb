"""检索结果缓存（W2）：命中过的 query 直接复用召回结果，省掉 embedding + 向量检索。

为什么缓存"召回结果"而非"最终答案"？
    答案缓存会让同一个问题永远返回旧文本，知识库更新后无法感知；
    召回结果缓存只省掉前段计算，精排/生成仍每次执行，更新新鲜度可控。

为什么 key 含 tenant_id + namespace？
    - tenant_id：跨租户复用召回结果 = 越权泄漏（A 租户命中 B 租户的片段）。
    - namespace：蓝绿切流后 namespace 变化，key 自然不同 → 自动失效，
      不需要显式删缓存。这是 namespace 版本化设计的又一处红利。

序列化：ScoredChunk 是 dataclass，转 dict 存 JSON；Redis 档延迟导入，
未装包 / Redis 故障时静默降级到"不缓存"（可用性优先，不影响问答）。
"""
import hashlib
import json
import time
from threading import Lock
from typing import Protocol, runtime_checkable

from app.config import settings
from app.interfaces import ScoredChunk


@runtime_checkable
class RetrievalCache(Protocol):
    """召回结果缓存契约。get 返回 None 表示未命中/已失效。"""
    def get(self, key: str) -> list[ScoredChunk] | None: ...
    def set(self, key: str, chunks: list[ScoredChunk]) -> None: ...


def _to_dicts(chunks: list[ScoredChunk]) -> list[dict]:
    return [{"id": c.id, "text": c.text, "score": c.score, "metadata": c.metadata}
            for c in chunks]


def _from_dicts(items: list[dict]) -> list[ScoredChunk]:
    return [ScoredChunk(id=d["id"], text=d["text"], score=d["score"],
                        metadata=d.get("metadata") or {}) for d in items]


def cache_key(tenant_id: str, namespace: str, question: str,
              *, top_k: int, threshold: float, generation: str = "0") -> str:
    """构造缓存 key：租户 + namespace + 知识代次 + 查询参数（query 哈希）。"""
    payload = json.dumps({"q": question, "k": top_k, "t": threshold,
                          "g": generation},
                         sort_keys=True, ensure_ascii=False)
    qhash = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
    return f"kb:cache:{tenant_id}:{namespace or '-'}:{qhash}"


# 知识代次：文档增删后自增，缓存 key 带代次，旧召回结果自然不再命中。
# 不扫描删除缓存键（多副本下也删不到别的进程/机器），靠 key 失效 + TTL 过期。
_generation_lock = Lock()
_generations: dict[str, int] = {}
_gen_redis_client = None


def _gen_redis():
    global _gen_redis_client
    if _gen_redis_client is None:
        import redis
        _gen_redis_client = redis.Redis.from_url(settings.REDIS_URL)
    return _gen_redis_client


def _gen_key(tenant_id: str) -> str:
    return f"kb:cachegen:{tenant_id}"


def retrieval_cache_generation(tenant_id: str) -> str:
    """当前知识代次。memory 后端用进程内计数；redis 后端多副本共享 INCR 计数。"""
    if getattr(settings, "RETRIEVAL_CACHE_BACKEND", "memory") == "redis":
        raw = _gen_redis().get(_gen_key(tenant_id))
        return raw.decode() if isinstance(raw, bytes) else (raw or "0")
    with _generation_lock:
        return str(_generations.get(tenant_id, 0))


def invalidate_retrieval_cache(tenant_id: str) -> None:
    """文档增删后调用：推进该租户的知识代次。故障不阻断文档写入（最坏 TTL 内旧缓存）。"""
    try:
        if getattr(settings, "RETRIEVAL_CACHE_BACKEND", "memory") == "redis":
            _gen_redis().incr(_gen_key(tenant_id))
        else:
            with _generation_lock:
                _generations[tenant_id] = _generations.get(tenant_id, 0) + 1
    except Exception:  # noqa: BLE001 - 缓存代次失效不能阻断文档写入
        pass


class InMemoryRetrievalCache:
    """进程内 TTL 缓存。key 带 TTL 与容量上限，防无限增长。"""

    def __init__(self, ttl_seconds: int | None = None, max_entries: int = 512):
        self.ttl = ttl_seconds if ttl_seconds is not None else settings.RETRIEVAL_CACHE_TTL_SECONDS
        self.max_entries = max_entries
        self._data: dict[str, tuple[float, list[dict]]] = {}
        self._lock = Lock()

    def get(self, key: str) -> list[ScoredChunk] | None:
        with self._lock:
            hit = self._data.get(key)
            if hit is None:
                return None
            ts, items = hit
            if time.monotonic() - ts > self.ttl:
                self._data.pop(key, None)
                return None
            return _from_dicts(items)

    def set(self, key: str, chunks: list[ScoredChunk]) -> None:
        with self._lock:
            if len(self._data) >= self.max_entries:
                # 淘汰最旧的一条（按写入时间）
                oldest = min(self._data, key=lambda k: self._data[k][0])
                self._data.pop(oldest, None)
            self._data[key] = (time.monotonic(), _to_dicts(chunks))

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


class RedisRetrievalCache:
    """Redis 档：多副本共享缓存。延迟导入 + 故障静默降级。"""

    def __init__(self, redis_url: str | None = None, ttl_seconds: int | None = None):
        try:
            import redis  # 延迟导入：只在选 redis 后端才需要
        except ImportError as exc:
            raise RuntimeError(
                "RETRIEVAL_CACHE_BACKEND=redis 需要安装 redis 包：pip install redis"
            ) from exc
        self._client = redis.Redis.from_url(redis_url or settings.REDIS_URL)
        self.ttl = ttl_seconds or settings.RETRIEVAL_CACHE_TTL_SECONDS

    def get(self, key: str) -> list[ScoredChunk] | None:
        try:
            raw = self._client.get(key)
            return _from_dicts(json.loads(raw)) if raw else None
        except Exception:  # noqa: BLE001 - 缓存故障不能阻断问答
            return None

    def set(self, key: str, chunks: list[ScoredChunk]) -> None:
        try:
            self._client.set(key, json.dumps(_to_dicts(chunks), ensure_ascii=False),
                             ex=self.ttl)
        except Exception:  # noqa: BLE001
            pass


def build_retrieval_cache() -> RetrievalCache:
    """按配置构造缓存后端：memory（默认）/ redis。"""
    backend = getattr(settings, "RETRIEVAL_CACHE_BACKEND", "memory")
    if backend == "redis":
        return RedisRetrievalCache()
    if backend == "memory":
        return InMemoryRetrievalCache()
    raise ValueError(f"未知的 RETRIEVAL_CACHE_BACKEND: {backend}")
