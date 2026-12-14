"""P1 修复回归测试：灰度分流落地、上传解析器工厂、向量删除一致性。

这三项都是"文档声称有、主链路没接"的落差错：
1. set_canary 之后必须真有租户命中绿索引（此前线上 0% 走绿）；
2. 上传必须遵守 PARSER_BACKEND（此前硬编码 PyMuPDF）；
3. 删文档必须连向量一起删，且能被检索验证（此前只删元数据）。
"""
from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from app.factory import get_embedder
from app.interfaces import ParsedSection, ScoredChunk, VectorRecord
from app.rag_service import RAGService
from app.release import JsonFileStore, ReleaseController, set_release_store
from app.retrieval.retriever import Retriever
from app.retrieval.vectorstore_memory import InMemoryStore
from app.services.document_service import DocumentService, DocumentStore
from app.tenancy.registry import get_registry


# ---------- 1. 灰度分流 ----------

class _NamespaceSpy:
    """记录每次检索实际查的 namespace，验证请求级分流是否生效。"""

    def __init__(self, namespace: str):
        self.namespace = namespace
        self.seen: list[str] = []

    def retrieve(self, query, *, top_k=5, tenant_id=None, score_threshold=None,
                 namespace=None):
        self.seen.append(namespace or self.namespace)
        return [ScoredChunk(id="c1", text="证据", score=0.9, metadata={})]


@pytest.fixture
def isolated_release():
    with tempfile.TemporaryDirectory() as tmp:
        store = JsonFileStore(Path(tmp) / "state.json")
        set_release_store(store)
        yield store
        set_release_store(None)


def _prepare_only(spy, tenant_id):
    """只跑前置检索链路，不触及 LLM——分流发生在这一段。

    注入的 spy 是私有 retriever，必须显式开 enable_canary 才会分流。
    """
    svc = RAGService(retriever=spy, llm=False, reranker=False, enable_canary=True)
    svc._prepare("问题", tenant_id, None, None, None)


def test_canary_routes_some_tenants_to_green(isolated_release):
    """set_canary(50) 后，40 个租户里应有一半左右命中绿索引。"""
    c = ReleaseController()
    c.init("kb__blue__v1")
    c.prepare("kb__green__v2")
    c.set_canary(50)

    spy = _NamespaceSpy(namespace="kb__blue__v1")
    for i in range(40):
        _prepare_only(spy, f"t{i}")

    green_hits = sum(ns == "kb__green__v2" for ns in spy.seen)
    assert 10 < green_hits < 30, f"灰度分流未生效或比例失真: {green_hits}/40"
    assert all(ns in ("kb__blue__v1", "kb__green__v2") for ns in spy.seen)


def test_same_tenant_stably_routes_to_one_index(isolated_release):
    """同一租户多次提问必须稳定命中同一索引，不能一次蓝一次绿。"""
    c = ReleaseController()
    c.init("kb__blue__v1")
    c.prepare("kb__green__v2")
    c.set_canary(50)

    spy = _NamespaceSpy(namespace="kb__blue__v1")
    for _ in range(6):
        _prepare_only(spy, "stable_tenant")
    assert len(set(spy.seen)) == 1, f"同一租户路由漂移: {spy.seen}"


def test_no_release_state_falls_back_to_default(monkeypatch):
    """发布状态未初始化时静默回退默认 namespace，问答不中断。"""
    monkeypatch.setattr(
        RAGService, "_canary_namespace", lambda self, tid: None)
    spy = _NamespaceSpy(namespace="kb__default__v1")
    _prepare_only(spy, "t1")
    assert spy.seen == ["kb__default__v1"]


def test_canary_auto_enabled_only_for_factory_retriever(isolated_release):
    """自动推断：工厂构造的线上服务开分流，注入私有 retriever 默认关。"""
    # 注入 → 默认关
    injected = RAGService(retriever=_NamespaceSpy("ns"), llm=False, reranker=False)
    assert injected.enable_canary is False
    # 工厂默认构造 → 默认开（不传 retriever）
    factory_svc = RAGService(llm=False, reranker=False)
    assert factory_svc.enable_canary is True


def test_injected_retriever_disables_canary_by_default(isolated_release):
    """注入私有 retriever 默认不分流——防止测试/脚本被全局状态带偏。"""
    c = ReleaseController()
    c.init("kb__blue__v1")
    c.prepare("kb__green__v2")
    c.set_canary(100, force=True)

    spy = _NamespaceSpy(namespace="kb__own__v1")
    svc = RAGService(retriever=spy, llm=False, reranker=False)  # 未显式开启
    svc._prepare("问题", "t1", None, None, None)
    assert spy.seen == ["kb__own__v1"], "注入 retriever 不应读全局灰度状态"


def test_legacy_mock_without_namespace_param_still_works(isolated_release):
    """不接受 namespace 参数的旧 mock 应走 TypeError 回退，不被误伤。"""
    class LegacySpy:
        def __init__(self):
            self.called = 0

        def retrieve(self, query, *, top_k=5, tenant_id=None, score_threshold=None):
            self.called += 1
            return [ScoredChunk(id="c1", text="证据", score=0.9, metadata={})]

    c = ReleaseController()
    c.init("kb__blue__v1")
    c.prepare("kb__green__v2")
    c.set_canary(100, force=True)  # 100% 走绿，确保 _retrieve 会尝试传 namespace

    spy = LegacySpy()
    svc = RAGService(retriever=spy, llm=False, reranker=False, enable_canary=True)
    svc._prepare("问题", "t1", None, None, None)  # 不应抛异常
    assert spy.called == 1


# ---------- 2. 上传解析器工厂 ----------

class _SpyParser:
    """替换 get_parser，记录是否被调用。"""

    def __init__(self):
        self.called = False

    def parse(self, path: str):
        self.called = True
        return [ParsedSection(text="工厂解析的内容 " * 20, source_type="md")]


def _make_doc_service(tmp_dir: str, store, monkeypatch=None):
    retriever = Retriever(embedder=get_embedder(), store=store, namespace="kb__test__v1")
    if monkeypatch:
        monkeypatch.setattr("app.services.document_service.active_namespace",
                            lambda: "kb__test__v1")
    registry = get_registry()  # 全局实例已注册 default 等租户，避免自建空库触发身份闸门
    doc_store = DocumentStore(persist_path=Path(tmp_dir) / "docs.json")
    return DocumentService(retriever, registry, doc_store,
                           upload_dir=Path(tmp_dir) / "up")


def test_upload_uses_parser_factory(monkeypatch):
    """上传路径必须走 get_parser()，PARSER_BACKEND 配置才能生效。"""
    import app.services.document_service as ds

    spy_parser = _SpyParser()
    monkeypatch.setattr(ds, "get_parser", lambda: spy_parser)

    with tempfile.TemporaryDirectory() as tmp:
        service = _make_doc_service(tmp, InMemoryStore())
        info = service.upload("default", "a.md", b"# x\ncontent")
    assert info.status == "ready", info.error
    assert spy_parser.called, "上传没有走 get_parser() 工厂"


# ---------- 3. 向量删除一致性 ----------

def test_delete_by_metadata_removes_only_matching():
    """delete_by_metadata 必须只删匹配记录，返回删除条数。"""
    store = InMemoryStore()
    store.create_namespace("ns", 4)
    store.upsert("ns", [
        VectorRecord(id="t1:d1:c0", vector=[1, 0, 0, 0], text="a",
                     metadata={"tenant_id": "t1", "doc_id": "d1"}),
        VectorRecord(id="t1:d2:c0", vector=[0, 1, 0, 0], text="b",
                     metadata={"tenant_id": "t1", "doc_id": "d2"}),
        VectorRecord(id="t2:d1:c0", vector=[0, 0, 1, 0], text="c",
                     metadata={"tenant_id": "t2", "doc_id": "d1"}),
    ])
    removed = store.delete_by_metadata("ns", {"tenant_id": "t1", "doc_id": "d1"})
    assert removed == 1
    assert store.count("ns") == 2
    # 被删的记录再也搜不到
    hits = store.search("ns", [1, 0, 0, 0], top_k=10)
    assert all(h.id != "t1:d1:c0" for h in hits)


def test_document_delete_removes_vectors_not_only_metadata(monkeypatch):
    """删文档后向量必须消失——用 store 检索验证，而非只看元数据。"""
    with tempfile.TemporaryDirectory() as tmp:
        store = InMemoryStore()
        service = _make_doc_service(tmp, store, monkeypatch)
        emb = get_embedder()

        info = service.upload("default", "a.md",
                              ("# 标题\n" + "退款政策内容 " * 30).encode())
        assert info.status == "ready", info.error
        assert info.chunk_count >= 1
        ns = info.namespace

        before = store.search(ns, [1] * emb.dimension, top_k=50,
                              filters={"tenant_id": "default", "doc_id": info.doc_id})
        assert before, "上传后应能检索到向量"

        assert service.delete("default", info.doc_id) is True
        assert service.store.get("default", info.doc_id) is None

        after = store.search(ns, [1] * emb.dimension, top_k=50,
                             filters={"tenant_id": "default", "doc_id": info.doc_id})
        assert after == [], f"删文档后仍有 {len(after)} 条孤儿向量"
