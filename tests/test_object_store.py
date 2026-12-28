"""原文对象存储测试：协议一致性 + key 安全 + DocumentService 集成。

不装 minio 也能测：MinIO 实现延迟导入，这里验证 local 档与 key 规范；
minio 档的构造报错用 monkeypatch 模拟"未安装包"场景验证。

注：不用 pytest 的 tmp_path fixture——沙箱 shim 会拦截 mkdir 导致 EEXIST，
改用标准库 tempfile.TemporaryDirectory 自建临时目录。
"""
import builtins
import sys
import tempfile
import types
from pathlib import Path

import pytest

from app.services.object_store import (
    ObjectStore, LocalObjectStore, MinIOObjectStore, safe_object_key,
)


@pytest.fixture
def tmpdir_path():
    with tempfile.TemporaryDirectory() as d:
        yield Path(d)


def test_local_object_store_satisfies_protocol(tmpdir_path):
    store = LocalObjectStore(tmpdir_path)
    assert isinstance(store, ObjectStore)
    key = "t1/doc-1/manual.pdf"
    store.put(key, b"hello")
    assert store.exists(key)
    assert store.get(key) == b"hello"
    store.delete(key)
    assert not store.exists(key)


def test_safe_object_key_sanitizes_filename():
    key = safe_object_key("t1", "doc-1", "../evil/name.pdf")
    # 路径分隔符与控制字符被替换，只剩安全字符
    assert key.startswith("t1/doc-1/")
    assert ".." not in key.split("/")[-1]
    assert "/" not in key.split("/")[-1]


def test_local_store_rejects_path_traversal(tmpdir_path):
    store = LocalObjectStore(tmpdir_path)
    with pytest.raises(ValueError, match="非法对象 key"):
        store.put("../escape.txt", b"bad")


def test_minio_requires_package(monkeypatch):
    """未装 minio 时构造给出可操作提示，而不是裸 ImportError。"""
    monkeypatch.delitem(sys.modules, "minio", raising=False)
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "minio":
            raise ImportError("no minio")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(RuntimeError, match="minio"):
        MinIOObjectStore("localhost:9000", "a", "b", "bucket")


def test_document_service_uses_object_store(tmpdir_path):
    """DocumentService 注入对象存储后，上传的原文进入 object store。"""
    from app.services.document_service import DocumentService, DocumentStore
    from app.retrieval.vectorstore_memory import InMemoryStore
    from app.retrieval.embedding_local import DeterministicEmbedder
    from app.tenancy.registry import default_registry

    obj = LocalObjectStore(tmpdir_path / "objects")
    store = InMemoryStore()
    store.create_namespace("kb__test__v1", 8)
    emb = DeterministicEmbedder(dimension=8)
    retriever = types.SimpleNamespace(
        embedder=emb, store=store, retrieve=lambda *a, **k: [])
    doc_store = DocumentStore()
    svc = DocumentService(retriever, default_registry(), doc_store,
                          upload_dir=tmpdir_path / "uploads", object_store=obj)

    # monkeypatch active_namespace 让上传落到测试的 namespace
    import app.services.document_service as ds
    original = ds.active_namespace
    ds.active_namespace = lambda: "kb__test__v1"
    try:
        info = svc.upload("default", "manual.md", b"# title\n\nbody text")
    finally:
        ds.active_namespace = original

    assert info.status == "ready", info.error
    expected_key = safe_object_key("default", info.doc_id, "manual.md")
    assert obj.exists(expected_key)
    assert obj.get(expected_key) == b"# title\n\nbody text"
    # 原文字节不在老 upload_dir 根目录（说明确实走了对象存储抽象）
    assert not (tmpdir_path / "uploads" / "default" / f"{info.doc_id}.md").exists()

    assert svc.delete("default", info.doc_id)
    assert not obj.exists(expected_key)


def test_async_ingest_failure_cleans_up_uploaded_object(tmpdir_path, monkeypatch):
    """回归：建库失败时任务只落 failed，不能把原文留在对象库成孤儿对象。

    真实联调中 embedding 阶段失败后，MinIO 里多出一份无元数据引用的原文；
    失败重试一次就多一份。失败路径必须清理刚上传的对象。
    """
    from app.services.document_service import DocumentService, DocumentStore
    from app.retrieval.vectorstore_memory import InMemoryStore
    from app.retrieval.embedding_local import DeterministicEmbedder
    from app.tenancy.registry import default_registry

    obj = LocalObjectStore(tmpdir_path / "objects")
    store = InMemoryStore()
    store.create_namespace("kb__test__v1", 8)
    emb = DeterministicEmbedder(dimension=8)
    retriever = types.SimpleNamespace(
        embedder=emb, store=store, retrieve=lambda *a, **k: [])
    doc_store = DocumentStore()
    svc = DocumentService(retriever, default_registry(), doc_store,
                          upload_dir=tmpdir_path / "uploads", object_store=obj)

    import app.services.document_service as ds
    monkeypatch.setattr(ds, "active_namespace", lambda: "kb__test__v1")
    seen = {}

    def boom(self, info, object_key, content_hash, *, on_stage=None):
        seen["key"] = object_key
        raise RuntimeError("embedding backend down")

    monkeypatch.setattr(DocumentService, "_build_index", boom)
    with pytest.raises(RuntimeError, match="embedding backend down"):
        svc.ingest_async_build("default", "manual.md", b"# title\n\nbody text")
    assert seen["key"].startswith("default/")
    assert not obj.exists(seen["key"])
    assert doc_store.list("default") == []
