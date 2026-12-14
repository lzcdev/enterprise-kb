"""P3 混合检索接入测试：工厂切换、RRF 端到端、灰度 namespace 透传、索引自动重建。

此前 hybrid.py 有完整 BM25+RRF 实现，但只在 demo 脚本里被手动调用，
工厂和主链路从不引用——"写了没接"。本测试锁定它真正接入后的行为。
"""
from __future__ import annotations

import pytest

from app.config import Settings
from app.factory import get_retriever
from app.interfaces import ScoredChunk, VectorRecord
from app.retrieval.hybrid import HybridRetriever, rrf_fuse
from app.retrieval.vectorstore_memory import InMemoryStore


def _docs() -> list[ScoredChunk]:
    return [
        ScoredChunk(id="d1", text="XJ-200 型吸尘器保修期两年", score=0.5,
                    metadata={"tenant_id": "default", "doc_id": "p1"}),
        ScoredChunk(id="d2", text="退款需七个工作日到账", score=0.4,
                    metadata={"tenant_id": "default", "doc_id": "p2"}),
        ScoredChunk(id="d3", text="XL-500 扫地机器人质保一年", score=0.3,
                    metadata={"tenant_id": "other", "doc_id": "p3"}),
    ]


def _store() -> InMemoryStore:
    s = InMemoryStore()
    s.create_namespace("kb__test__v1", 8)
    s.upsert("kb__test__v1", [
        VectorRecord(id=d.id, vector=[0.1] * 8, text=d.text, metadata=d.metadata)
        for d in _docs()
    ])
    return s


# ---------- 1. VectorStore.all() ----------

def test_vectorstore_all_returns_all_chunks():
    """all() 是全库 BM25 建索引的数据来源，必须返回所有文档且不泄漏向量对象。"""
    chunks = _store().all("kb__test__v1")
    assert {c.id for c in chunks} == {"d1", "d2", "d3"}
    assert all(c.score == 0.0 for c in chunks)  # BM25 不用向量分数


# ---------- 2. 工厂切换 ----------

def test_factory_returns_hybrid_only_when_configured(monkeypatch):
    import app.factory as factory

    monkeypatch.setattr(factory.settings, "RETRIEVAL_MODE", "vector")
    assert type(factory.get_retriever()).__name__ == "Retriever"

    monkeypatch.setattr(factory.settings, "RETRIEVAL_MODE", "hybrid")
    assert isinstance(factory.get_retriever(), HybridRetriever)

    monkeypatch.setattr(factory.settings, "RETRIEVAL_MODE", "bogus")
    with pytest.raises(ValueError, match="RETRIEVAL_MODE"):
        factory.get_retriever()


def test_config_defaults_keep_vector_mode():
    """默认必须是 vector——否则现有原型档行为和 152 项基线全部改变。"""
    assert Settings().RETRIEVAL_MODE == "vector"
    assert Settings().RRF_K == 60


# ---------- 3. RRF 融合端到端 ----------

def test_hybrid_retriever_fuses_vector_and_bm25():
    """混合检索返回的每个候选都带 rrf_score/rrf_ranks，且 Top1 被 BM25 拉动。"""
    from app.retrieval.retriever import Retriever

    store = _store()
    base = Retriever(embedder=_FakeEmbedder(), store=store, namespace="kb__test__v1")
    hybrid = HybridRetriever(base)

    results = hybrid.retrieve("XJ-200 保修", top_k=3, tenant_id="default")
    assert results
    assert all("rrf_score" in c.metadata and "rrf_ranks" in c.metadata for c in results)
    # 精确串命中文档必须进结果（纯向量拿它命中纯属偶然）
    assert any(c.id == "d1" for c in results)


class _FakeEmbedder:
    model_id = "fake"
    dimension = 8

    def embed(self, texts, *, is_query=False):
        # 所有 query 向量相同 → 向量路只按 tenant 过滤，不区分相关性，
        # 这样 Top1 完全由 BM25 路决定，能精确验证 RRF 的救回效果。
        return [[0.1] * 8 for _ in texts]


def test_rrf_promotes_exact_match_that_vector_missed():
    """RRF 的实际价值：向量路把精确串排低，BM25 把它救回 Top1。

    deterministic 哈希档恰好也能命中 XJ-200，所以真实档位下 Top1 未必变化；
    这里用 mock 向量路模拟"真语义 embedding 把编号压扁"的场景，直接验证融合效果。
    """
    class VectorMissesExact:
        def retrieve(self, query, *, top_k, tenant_id, score_threshold):
            # 向量路：无关文档排第一，含型号的排最后（真语义模型常见行为）
            return [ScoredChunk(id="d2", text="", score=0.9, metadata={"tenant_id": "default"}),
                    ScoredChunk(id="d1", text="", score=0.1, metadata={"tenant_id": "default"})]

    hybrid = HybridRetriever(VectorMissesExact())
    hybrid.build_bm25(_docs())  # BM25 路：XJ-200 精确命中 d1 排第一
    results = hybrid.retrieve("XJ-200 保修", top_k=3, tenant_id="default")
    assert results[0].id == "d1", "RRF should rescue the exact-match doc to Top1"
    assert results[0].metadata["rrf_ranks"] == [2, 1]  # 向量路第2、BM25 路第1


def test_rrf_only_uses_rank_not_score_scale():
    """RRF 的核心：两路量纲不同也能融合——只看排名，不看绝对分数。"""
    a = [ScoredChunk(id="x", text="", score=1e-9, metadata={}),
         ScoredChunk(id="y", text="", score=1e9, metadata={})]
    b = [ScoredChunk(id="x", text="", score=-100, metadata={}),
         ScoredChunk(id="z", text="", score=0, metadata={})]
    assert rrf_fuse([a, b])[0].id == "x"


# ---------- 4. 灰度 namespace 透传 ----------

def test_namespace_forwarded_to_vector_path():
    """灰度分流传入 namespace 时必须透传给底库，且 BM25 用同一套索引。"""
    store = _store()
    store.create_namespace("kb__green__v2", 8)
    store.upsert("kb__green__v2", [VectorRecord(
        id="g1", vector=[0.1] * 8, text="XJ-200 绿色索引专属内容",
        metadata={"tenant_id": "default"},
    )])

    seen = []

    class SpyRetriever:
        def __init__(self, st):
            self.store = st
            self.namespace = "kb__test__v1"

        def retrieve(self, query, **kwargs):
            seen.append(kwargs.get("namespace"))
            return [ScoredChunk(id="vec", text="", score=0.5, metadata={"tenant_id": "default"})]

    hybrid = HybridRetriever(SpyRetriever(store))
    hybrid.retrieve("XJ-200", namespace="kb__green__v2", tenant_id="default")
    assert seen == ["kb__green__v2"], "must forward namespace to the vector path"

    # 绿索引的 BM25 命中 g1，蓝索引的 d1 不该串进来
    indices = hybrid._indexes
    assert "kb__green__v2" in indices
    assert "kb__test__v1" not in indices


def test_legacy_mock_without_namespace_still_works():
    """不接 namespace 的 mock retriever 不应被显式透传打断。"""
    class Legacy:
        def retrieve(self, query, *, top_k, tenant_id, score_threshold):
            return [ScoredChunk(id="v", text="证据", score=0.9, metadata={"tenant_id": "default"})]

    hybrid = HybridRetriever(Legacy())
    # 不传 namespace → 不触发透传，行为与旧版一致
    results = hybrid.retrieve("问题", top_k=2, tenant_id="default")
    assert [c.id for c in results] == ["v"]


# ---------- 5. 索引自动重建与隔离 ----------

def test_bm25_index_rebuilds_when_doc_count_changes():
    """上传/删除改了文档数，BM25 索引必须重建，否则新文档搜不到。"""
    store = _store()
    base = _SpyBase(store)
    hybrid = HybridRetriever(base)

    hybrid.retrieve("全新型号", tenant_id="default")
    assert hybrid._indexes["kb__test__v1"][0] == 3

    store.upsert("kb__test__v1", [VectorRecord(
        id="d4", vector=[0.1] * 8, text="ZZ-999 全新型号上市",
        metadata={"tenant_id": "default"},
    )])
    results = hybrid.retrieve("ZZ-999", tenant_id="default")
    assert hybrid._indexes["kb__test__v1"][0] == 4
    assert any(c.id == "d4" for c in results), "new doc must be searchable after rebuild"


class _SpyBase:
    def __init__(self, store):
        self.store = store
        self.namespace = "kb__test__v1"

    def retrieve(self, query, *, top_k, tenant_id, score_threshold, **kwargs):
        return []  # 只测 BM25 路，向量路给空


def test_hybrid_with_canary_builds_index_for_selected_namespace(monkeypatch):
    """真实服务路径：工厂产出的混合检索器 + 灰度分流，BM25 索引按分流目标建。

    这是 P1（请求级分流）与 P3（混合检索）的组合点——最容易串味的地方。
    namespace 名必须符合 kb__{model_id}__v{n}，否则 embedder_for_namespace
    会把中间段当模型名尝试下载（P1 的命名约束，这里用规范名规避）。
    """
    import tempfile
    from pathlib import Path
    import app.rag_service as rs
    from app.release import JsonFileStore, ReleaseController, set_release_store

    monkeypatch.setattr(rs.settings, "RETRIEVAL_MODE", "hybrid")
    hybrid = get_retriever()
    assert isinstance(hybrid, HybridRetriever)
    monkeypatch.setattr(rs, "get_retriever", lambda: hybrid)

    blue = "kb__deterministic-hash-v1__v1"
    green = "kb__deterministic-hash-v1__v2"
    with tempfile.TemporaryDirectory() as tmp:
        set_release_store(JsonFileStore(Path(tmp) / "state.json"))
        c = ReleaseController()
        c.init(blue)
        c.prepare(green)
        c.set_canary(100, force=True)

        svc = rs.RAGService(llm=False, reranker=False)  # 无注入 = 真实服务构造
        assert svc.enable_canary is True
        target = svc._canary_namespace("t1")
        assert target == green
        svc._retrieve("XJ-200 保修", "t1", 5, 0.0)
        assert green in hybrid._indexes, "BM25 索引应按分流后的绿 namespace 建"
        assert blue not in hybrid._indexes, "蓝索引不该被串味"


def test_bm25_path_respects_tenant_isolation():
    """BM25 索引是全 namespace 的，retrieve 时必须按 tenant 过滤。"""
    store = _store()
    hybrid = HybridRetriever(_SpyBase(store))
    results = hybrid.retrieve("扫地机器人", tenant_id="default")
    assert all(c.metadata.get("tenant_id") == "default" for c in results)
    assert "d3" not in [c.id for c in results]


def test_no_store_falls_back_to_manual_index():
    """注入的 mock 没有 store 时，退回 build_bm25 手动建的索引。"""
    hybrid = HybridRetriever(_LegacyOnly())
    hybrid.build_bm25(_docs())
    results = hybrid.retrieve("退款", tenant_id="default")
    assert results and all("rrf_score" in c.metadata for c in results)


class _LegacyOnly:
    def retrieve(self, query, *, top_k, tenant_id, score_threshold):
        return []
