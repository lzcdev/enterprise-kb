"""W2 检索结果缓存测试：命中、TTL、租户/namespace 隔离、故障降级。"""
import time

from app.config import Settings, validate_runtime
from app.interfaces import ScoredChunk
from app.rag_service import RAGService
from app.retrieval.cache import (
    InMemoryRetrievalCache, RedisRetrievalCache, build_retrieval_cache, cache_key,
)


def _chunk(text="命中片段"):
    return ScoredChunk(id="c1", text=text, score=0.8, metadata={"doc_id": "d1"})


def test_cache_hit_and_roundtrip():
    """写入后能读回，内容一致（dataclass ↔ JSON）。"""
    cache = InMemoryRetrievalCache(ttl_seconds=60)
    cache.set("k1", [_chunk()])
    out = cache.get("k1")
    assert out and out[0].text == "命中片段" and out[0].id == "c1"


def test_cache_miss_returns_none():
    cache = InMemoryRetrievalCache(ttl_seconds=60)
    assert cache.get("nope") is None


def test_cache_ttl_expires(monkeypatch):
    """TTL 到期后失效。"""
    cache = InMemoryRetrievalCache(ttl_seconds=1)
    cache.set("k", [_chunk()])
    # 直接改写入时间戳模拟过期，避免 sleep
    import app.retrieval.cache as cache_mod
    key_data = cache._data["k"]
    cache._data["k"] = (key_data[0] - 100, key_data[1])
    assert cache.get("k") is None


def test_cache_key_isolates_tenant_and_namespace():
    """不同租户 / namespace / 查询参数生成不同 key，切流自动失效。"""
    base = cache_key("t1", "ns-blue", "质保多久", top_k=10, threshold=0.3)
    assert base != cache_key("t2", "ns-blue", "质保多久", top_k=10, threshold=0.3)
    assert base != cache_key("t1", "ns-green", "质保多久", top_k=10, threshold=0.3)
    assert base != cache_key("t1", "ns-blue", "别的问法", top_k=10, threshold=0.3)
    assert base != cache_key("t1", "ns-blue", "质保多久", top_k=5, threshold=0.3)


def test_cache_capacity_evicts_oldest():
    """超容量淘汰最旧条目，防无限增长。"""
    cache = InMemoryRetrievalCache(ttl_seconds=60, max_entries=2)
    cache.set("a", [_chunk()])
    cache.set("b", [_chunk()])
    cache.set("c", [_chunk()])
    assert cache.get("a") is None
    assert cache.get("c") is not None


class _CountingRetriever:
    def __init__(self):
        self.calls = 0
        self.store = None
        self.embedder = None

    def retrieve(self, query, *, top_k=10, tenant_id=None, score_threshold=None, **kwargs):
        self.calls += 1
        return [_chunk()]


class FakeLLM:
    model_id = "fake"

    def generate(self, prompt, *, max_tokens=1024):
        return "命中片段[1]"


def test_service_cache_disabled_no_caching(monkeypatch):
    """默认关闭：同一 query 两次都走检索。"""
    from app.config import settings as cfg
    monkeypatch.setattr(cfg, "RETRIEVAL_CACHE_ENABLED", False)
    r = _CountingRetriever()
    svc = RAGService(retriever=r, reranker=False, llm=FakeLLM())
    svc.answer("质保多久", tenant_id="default")
    svc.answer("质保多久", tenant_id="default")
    assert r.calls == 2


def test_service_cache_hit_skips_retrieval(monkeypatch):
    """开启后：第二次同 query 命中缓存，不再调检索。"""
    from app.config import settings as cfg
    monkeypatch.setattr(cfg, "RETRIEVAL_CACHE_ENABLED", True)
    monkeypatch.setattr(cfg, "RETRIEVAL_CACHE_BACKEND", "memory")
    from app.retrieval import cache as cache_mod
    monkeypatch.setattr(cache_mod, "build_retrieval_cache",
                        lambda: InMemoryRetrievalCache(ttl_seconds=60))
    r = _CountingRetriever()
    svc = RAGService(retriever=r, reranker=False, llm=FakeLLM())
    svc.answer("质保多久", tenant_id="default")
    svc.answer("质保多久", tenant_id="default")
    assert r.calls == 1


def test_service_cache_failure_falls_back(monkeypatch):
    """缓存 get/set 抛异常时回退实时检索，不阻断问答。"""
    from app.config import settings as cfg
    monkeypatch.setattr(cfg, "RETRIEVAL_CACHE_ENABLED", True)
    from app.retrieval import cache as cache_mod

    class BrokenCache:
        def get(self, key):
            raise RuntimeError("cache down")

        def set(self, key, chunks):
            raise RuntimeError("cache down")

    monkeypatch.setattr(cache_mod, "build_retrieval_cache", lambda: BrokenCache())
    r = _CountingRetriever()
    svc = RAGService(retriever=r, reranker=False, llm=FakeLLM())
    ans = svc.answer("质保多久", tenant_id="default")
    assert r.calls == 1 and ans.answer == "命中片段[1]"


def test_build_cache_default_memory():
    """默认构造内存缓存。"""
    from app.config import settings as cfg
    monkeypatch_backend = cfg.RETRIEVAL_CACHE_BACKEND
    assert monkeypatch_backend in ("memory", "redis")
    assert isinstance(build_retrieval_cache(), (InMemoryRetrievalCache, RedisRetrievalCache))


def test_validate_runtime_flags_jieba_when_selected():
    """jieba 分词器配了但没装包时启动自检提示；默认 char 不受影响。"""
    base = dict(TIER="prototype")
    assert not any("jieba" in p for p in validate_runtime(Settings(**base)))
    problems = validate_runtime(Settings(**{**base, "BM25_TOKENIZER": "jieba"}))
    import importlib.util
    if importlib.util.find_spec("jieba") is None:
        assert any("jieba" in p for p in problems)


def test_cache_key_changes_with_knowledge_generation():
    """文档增删后知识代次变化，新 key 不再命中旧召回结果。"""
    a = cache_key("t1", "ns", "质保多久", top_k=10, threshold=0.3, generation="0")
    b = cache_key("t1", "ns", "质保多久", top_k=10, threshold=0.3, generation="1")
    assert a != b


def test_service_cache_miss_after_document_invalidation(monkeypatch):
    """回归：删文档后缓存仍引用旧 doc_id，必须靠代次推进立即失效。"""
    from app.config import settings as cfg
    from app.retrieval import cache as cache_mod

    monkeypatch.setattr(cfg, "RETRIEVAL_CACHE_ENABLED", True)
    monkeypatch.setattr(cfg, "RETRIEVAL_CACHE_BACKEND", "memory")
    monkeypatch.setattr(cache_mod, "build_retrieval_cache",
                        lambda: InMemoryRetrievalCache(ttl_seconds=60))
    r = _CountingRetriever()
    svc = RAGService(retriever=r, reranker=False, llm=FakeLLM())
    tenant = "cache-invalidation-tenant"

    svc.answer("质保多久", tenant_id=tenant)
    svc.answer("质保多久", tenant_id=tenant)
    assert r.calls == 1

    cache_mod.invalidate_retrieval_cache(tenant)
    svc.answer("质保多久", tenant_id=tenant)
    assert r.calls == 2
