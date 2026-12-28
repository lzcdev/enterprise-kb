"""真实后端接线回归：Chroma 服务端模式、MinIO 对象存储生效、对象存储探针。

这些路径此前只有单机内存/本地实现被默认走通：
- ChromaStore 只认 PersistentClient，compose 起的 Chroma 服务端连不上 → 多副本各写各的；
- DocumentService 默认 LocalObjectStore，OBJECT_STORE_BACKEND=minio 配了也不生效；
- readiness 不探 MinIO，原文档服务挂了仍报 ready。
用假模块固定构造与分支选择，不依赖真实服务。
"""
import sys
import types
from pathlib import Path

import pytest


def _fake_chromadb(http_list_collections=None, persistent_list_collections=None):
    fake = types.ModuleType("chromadb")

    class _Http:
        def list_collections(self):
            return http_list_collections() if http_list_collections else []

    class _Persistent:
        def list_collections(self):
            return persistent_list_collections() if persistent_list_collections else []

    fake.HttpClient = _Http
    fake.PersistentClient = lambda path: _Persistent()
    return fake


def test_chroma_store_uses_http_client_when_url_set(monkeypatch):
    from app.retrieval.vectorstore_chroma import ChromaStore

    seen = {}
    fake = types.ModuleType("chromadb")

    class _Http:
        def list_collections(self):
            seen["listed"] = True
            return []

    def http_client(host, port, ssl):
        seen.update(host=host, port=port, ssl=ssl)
        return _Http()

    fake.HttpClient = http_client
    fake.PersistentClient = lambda path: (_ for _ in ()).throw(
        AssertionError("配置 CHROMA_URL 时不应回退本地 PersistentClient"))
    monkeypatch.setitem(sys.modules, "chromadb", fake)

    ChromaStore(url="http://127.0.0.1:18000").ping()
    assert seen == {"host": "127.0.0.1", "port": 18000, "ssl": False, "listed": True}


def test_chroma_store_persistent_by_default(monkeypatch):
    """未配 CHROMA_URL 时保持历史行为：PersistentClient 读本地目录。"""
    from app.retrieval.vectorstore_chroma import ChromaStore

    seen = []
    fake = types.ModuleType("chromadb")

    class _Persistent:
        def list_collections(self):
            seen.append("listed")
            return []

    fake.HttpClient = lambda **kw: (_ for _ in ()).throw(
        AssertionError("未配置 CHROMA_URL 时不应连服务端"))
    fake.PersistentClient = lambda path: (seen.append(path), _Persistent())[1]
    monkeypatch.setitem(sys.modules, "chromadb", fake)

    ChromaStore(persist_dir="/tmp/kb-chroma-test").ping()
    assert seen == ["/tmp/kb-chroma-test", "listed"]


def test_check_object_store_skips_local_and_probes_minio(monkeypatch):
    from app.config import settings
    from app.observability import healthcheck

    monkeypatch.setattr(settings, "OBJECT_STORE_BACKEND", "local")
    assert healthcheck.check_object_store() == (True, "")

    monkeypatch.setattr(settings, "OBJECT_STORE_BACKEND", "minio")
    monkeypatch.setattr(settings, "MINIO_BUCKET", "kb-documents")
    fake = types.ModuleType("minio")

    class _Minio:
        def __init__(self, *args, **kwargs):
            pass

        def bucket_exists(self, bucket):
            return bucket == "kb-documents"

    fake.Minio = _Minio
    monkeypatch.setitem(sys.modules, "minio", fake)
    assert healthcheck.check_object_store() == (True, "")

    monkeypatch.setattr(settings, "MINIO_BUCKET", "missing-bucket")
    ok, err = healthcheck.check_object_store()
    assert ok is False
    assert "missing-bucket" in err


def test_hybrid_retriever_exposes_retriever_attributes():
    """RETRIEVAL_MODE=hybrid 时 DocumentService 仍能按 Retriever 契约取 embedder/store。"""
    from app.retrieval.hybrid import HybridRetriever

    base = types.SimpleNamespace(
        embedder="emb", store="store", namespace="kb__qwen__v1")
    hybrid = HybridRetriever(base)
    assert hybrid.embedder == "emb"
    assert hybrid.store == "store"
    assert hybrid.namespace == "kb__qwen__v1"


def test_build_agent_api_backend_uses_factory_get_llm(monkeypatch):
    """LLM_BACKEND=api 时 main.py 导入期装配 Agent 不能崩。

    回归：agent/factory.py 曾把 app.factory.get_llm()（无参）当生成层的
    get_llm("api", api_key=...) 调用，prototype/mock 分支不触发，
    一上真实 api 档启动即 TypeError。
    """
    from app.agent import factory as agent_factory
    from app.config import settings

    called = []
    sentinel = object()

    def fake_get_llm():
        called.append(True)
        return sentinel

    monkeypatch.setattr(agent_factory, "get_llm", fake_get_llm)
    monkeypatch.setattr(settings, "LLM_BACKEND", "api")
    monkeypatch.setattr(settings, "LLM_API_KEY", "sk-test")

    agent = agent_factory.build_agent(rag_service=object(), session_store=object())
    assert called == [True]
    assert agent.llm is sentinel


def test_document_service_selects_object_store_by_config(monkeypatch):
    """OBJECT_STORE_BACKEND=minio 时走工厂，而不是静默落本地盘。"""
    from app.config import settings
    from app.services import document_service as ds

    sentinel = types.SimpleNamespace(name="minio-sentinel")
    monkeypatch.setattr(ds, "build_object_store", lambda base_dir=None: sentinel)
    monkeypatch.setattr(settings, "OBJECT_STORE_BACKEND", "minio")

    svc = ds.DocumentService(retriever=object(), registry=object(), store=object())
    assert svc.objects is sentinel

    monkeypatch.setattr(settings, "OBJECT_STORE_BACKEND", "local")
    local = ds.DocumentService(
        retriever=object(), registry=object(), store=object(),
        upload_dir=Path("/tmp/kb-local-objects-test"))
    assert local.objects.name == "local"


def _fake_doc_row():
    return {
        "doc_id": "d1", "tenant_id": "t1", "filename": "a.pdf",
        "source_type": "pdf", "size_bytes": 100, "chunk_count": 3,
        "status": "ready", "error": "", "created_at": 1.0,
        "content_hash": "abc", "namespace": "kb__m__v1",
    }


def test_pg_document_store_reconnects_after_server_restart(monkeypatch):
    """回归：PG 容器重启后长连接变死连接，/documents 全 500 但 readiness 仍绿。

    模拟服务端断电：旧连接 cursor 直接抛 OperationalError，store 应丢弃旧连接、
    重连并重试一次，返回正常查询结果。
    """
    pytest.importorskip("psycopg2")
    import psycopg2
    from app.services.document_store_pg import PGDocumentStore

    class DeadConn:
        closed = False

        def cursor(self):
            raise psycopg2.OperationalError(
                "server closed the connection unexpectedly")

        def close(self):
            self.closed = True

    class GoodCursor:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=None):
            pass

        def fetchall(self):
            return [_fake_doc_row()]

        def fetchone(self):
            return _fake_doc_row()

    class GoodConn:
        def __init__(self):
            self.rollbacks = 0

        def cursor(self):
            return GoodCursor()

        def commit(self):
            pass

        def rollback(self):
            self.rollbacks += 1

        def close(self):
            pass

    store = PGDocumentStore("postgresql://fake")
    dead, good = DeadConn(), GoodConn()
    store._conn = dead
    monkeypatch.setattr(store, "_connect", lambda: good)

    docs = store.list("t1")
    assert [d.doc_id for d in docs] == ["d1"]
    assert dead.closed is True
    assert store._conn is good


def test_pg_tenant_store_reconnects_after_server_restart(monkeypatch):
    """租户存储同样不能因 PG 重启后沿用坏连接而不可用（/tenants、身份校验都依赖它）。"""
    pytest.importorskip("psycopg2")
    import psycopg2
    from app.tenancy.store_pg import PGTenantStore

    class DeadConn:
        closed = False

        def cursor(self):
            raise psycopg2.InterfaceError("connection already closed")

        def close(self):
            self.closed = True

    class GoodCursor:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=None):
            pass

        def fetchone(self):
            return ("acme", "ACME", "active", None, None, {}, {}, {})

    class GoodConn:
        def cursor(self):
            return GoodCursor()

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    store = PGTenantStore("postgresql://fake")
    dead, good = DeadConn(), GoodConn()
    store._conn = dead
    monkeypatch.setattr(store, "_connect", lambda: good)

    cfg = store.get("acme")
    assert cfg is not None and cfg.tenant_id == "acme"
    assert dead.closed is True
    assert store._conn is good


def test_docling_page_of_handles_provenance_list_and_single_object():
    """回归：docling-core 新版本 provenance 是 list，旧实现按单对象取导致页码全丢。"""
    from app.ingestion.loader_docling import DoclingParser

    # docling 2.37 的实际字段名是 prov（列表）
    item = types.SimpleNamespace(
        prov=[types.SimpleNamespace(page_no=3),
              types.SimpleNamespace(page_no=4)])
    assert DoclingParser._page_of(item) == 3
    # 兼容别名与单对象形态
    assert DoclingParser._page_of(
        types.SimpleNamespace(provenance=types.SimpleNamespace(page_no=2))) == 2
    assert DoclingParser._page_of(types.SimpleNamespace(prov=[])) is None


def test_docling_pdf_pipeline_respects_ocr_configuration(monkeypatch):
    """PDF 管线必须按 DOCLING_OCR_ENABLED 传 do_ocr，避免默认触发 EasyOCR 联网下载。"""
    pytest.importorskip("docling")
    from app.config import settings
    from app.ingestion.loader_docling import DoclingParser
    from docling.datamodel.base_models import InputFormat

    captured = {}

    class _FakeConverter:
        def __init__(self, format_options=None):
            captured["format_options"] = format_options

    monkeypatch.setattr("docling.document_converter.DocumentConverter", _FakeConverter)
    monkeypatch.setattr(settings, "DOCLING_OCR_ENABLED", False)

    conv = DoclingParser()._build_converter()
    assert isinstance(conv, _FakeConverter)
    pdf_option = captured["format_options"][InputFormat.PDF]
    assert pdf_option.pipeline_options.do_ocr is False


def test_chroma_multi_key_filters_use_and_operator():
    """回归：Chroma where 多 key 必须包 $and，否则删文档/多条件检索 500。"""
    from app.retrieval.vectorstore_chroma import ChromaStore

    class FakeCollection:
        def __init__(self):
            self.seen = {}

        def get(self, where=None, include=None):
            self.seen["get_where"] = where
            return {"ids": ["id1"]}

        def delete(self, ids=None):
            self.seen["deleted"] = ids

        def query(self, **kwargs):
            self.seen["query_where"] = kwargs.get("where")
            return {"ids": [[]], "documents": [[]],
                    "distances": [[]], "metadatas": [[]]}

    class FakeClient:
        def __init__(self, col):
            self.col = col

        def get_collection(self, name):
            return self.col

    col = FakeCollection()
    store = ChromaStore()
    store._client = FakeClient(col)
    filters = {"tenant_id": "t1", "doc_id": "d1"}

    assert store.delete_by_metadata("ns", filters) == 1
    assert col.seen["deleted"] == ["id1"]
    expected = {"$and": [{"tenant_id": "t1"}, {"doc_id": "d1"}]}
    assert col.seen["get_where"] == expected

    store.search("ns", [0.1], 3, filters=filters)
    assert col.seen["query_where"] == expected

    # 单 key 保持原样，不多包一层 $and
    col.seen.clear()
    store.search("ns", [0.1], 3, filters={"tenant_id": "t1"})
    assert col.seen["query_where"] == {"tenant_id": "t1"}
