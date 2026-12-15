"""Milvus 企业档存储测试：不装 pymilvus、不起真库，用注入的 FakeClient 验证。

覆盖真实接入最容易出错的四类问题：
1. 表达式注入（tenant_id/doc_id 来自用户输入，必须转义 + 字段名白名单）；
2. metadata 展平存入、读取时收拢回来（与内存/Chroma 档语义一致）；
3. partition_key 与 COSINE 索引参数（租户物理分区的正确性根基）；
4. 分批 query / 空 filters 拒绝（防漏删、防误清空）。
"""
import sys
import types
from dataclasses import dataclass, field

import pytest

from app.interfaces import ScoredChunk, VectorRecord, VectorStore
from app.retrieval.vectorstore_milvus import (
    MilvusStore, _build_filter, _escape_expr_value,
)


# ---------- Fake pymilvus：让 from pymilvus import DataType 可用 ----------

@dataclass
class FakeSchema:
    fields: list = field(default_factory=list)

    def add_field(self, **kwargs):
        self.fields.append(kwargs)


@dataclass
class FakeIndex:
    indexes: list = field(default_factory=list)

    def add_index(self, **kwargs):
        self.indexes.append(kwargs)


class FakeClient:
    """内存版 MilvusClient：记录调用参数，模拟 query/search 返回结构。"""

    def __init__(self):
        self.collections: dict[str, list[dict]] = {}
        self.create_calls: list[dict] = []
        self.upsert_calls: list[dict] = []
        self.search_calls: list[dict] = []
        self.delete_calls: list[dict] = []
        self._schema = None
        self._index = None

    def create_schema(self, **kwargs):
        self._schema = FakeSchema()
        return self._schema

    def prepare_index_params(self):
        self._index = FakeIndex()
        return self._index

    def create_collection(self, **kwargs):
        self.create_calls.append(kwargs)
        self.collections.setdefault(kwargs["collection_name"], [])

    def list_collections(self):
        return list(self.collections)

    def upsert(self, **kwargs):
        self.upsert_calls.append(kwargs)
        ns = kwargs["collection_name"]
        bucket = self.collections.setdefault(ns, [])
        for row in kwargs["data"]:
            existing = next((r for r in bucket if r["id"] == row["id"]), None)
            if existing:
                existing.update(row)
            else:
                bucket.append(dict(row))

    def search(self, **kwargs):
        self.search_calls.append(kwargs)
        ns = kwargs["collection_name"]
        # 按 filter 里的 tenant_id 做最简匹配，验证过滤表达式确实被传下来了
        rows = self.collections.get(ns, [])
        hits = []
        for r in rows[:kwargs["limit"]]:
            entity = {k: v for k, v in r.items() if k not in {"id", "vector"}}
            hits.append({"id": r["id"], "distance": 0.9, "entity": entity})
        return [hits]

    def get_collection_stats(self, **kwargs):
        return {"row_count": len(self.collections.get(kwargs["collection_name"], []))}

    def query(self, **kwargs):
        rows = self.collections.get(kwargs["collection_name"], [])
        offset = kwargs.get("offset", 0)
        limit = kwargs.get("limit", 1000)
        # 有 filter 时按 tenant_id 简单过滤（验证 delete 场景传了表达式）
        expr = kwargs.get("filter", "")
        if "tenant_id == '" in expr:
            tid = expr.split("tenant_id == '", 1)[1].split("'", 1)[0]
            rows = [r for r in rows if r.get("tenant_id") == tid]
        return [dict(r) for r in rows[offset:offset + limit]]

    def delete(self, **kwargs):
        self.delete_calls.append(kwargs)
        ids = set(kwargs.get("ids", []))
        for bucket in self.collections.values():
            bucket[:] = [r for r in bucket if r["id"] not in ids]

    def drop_collection(self, **kwargs):
        self.collections.pop(kwargs["collection_name"], None)


@pytest.fixture
def milvus(monkeypatch):
    """注入 FakeClient + 假 pymilvus 模块，全程不装真依赖。"""
    fake_client = FakeClient()
    fake_module = types.ModuleType("pymilvus")
    fake_module.DataType = types.SimpleNamespace(VARCHAR="VARCHAR", FLOAT_VECTOR="FLOAT_VECTOR")
    fake_module.MilvusClient = lambda **kwargs: fake_client
    monkeypatch.setitem(sys.modules, "pymilvus", fake_module)
    return MilvusStore(client=fake_client), fake_client


def _records(n=3, tenant="t1"):
    return [
        VectorRecord(id=f"{tenant}_c{i}", vector=[0.1] * 8, text=f"文本{i}",
                     metadata={"tenant_id": tenant, "embedding_model": "m1",
                               "doc_id": f"d{i}", "page": i})
        for i in range(n)
    ]


# ---------- 表达式注入防护 ----------

def test_escape_expr_value():
    assert _escape_expr_value("x'y") == "x\\'y"
    assert _escape_expr_value("a\\b") == "a\\\\b"


def test_build_filter_escapes_injection():
    expr = _build_filter({"tenant_id": "t' or 1==1 --"})
    assert "t\\' or 1==1 --" in expr
    assert expr.startswith("tenant_id == '")


def test_build_filter_rejects_illegal_field_name():
    with pytest.raises(ValueError, match="非法过滤字段名"):
        _build_filter({"tenant_id; drop": "x"})


def test_build_filter_empty():
    assert _build_filter(None) == ""
    assert _build_filter({}) == ""


# ---------- 协议与 CRUD ----------

def test_milvus_satisfies_vectorstore_protocol(milvus):
    store, _ = milvus
    assert isinstance(store, VectorStore)


def test_create_namespace_sets_partition_key_and_cosine(milvus):
    store, fake = milvus
    store.create_namespace("kb__m1__v1", 8)
    assert fake.create_calls[0]["collection_name"] == "kb__m1__v1"
    tenant_fields = [f for f in fake._schema.fields if f["field_name"] == "tenant_id"]
    assert tenant_fields and tenant_fields[0]["is_partition_key"] is True
    vector_fields = [f for f in fake._schema.fields if f["field_name"] == "vector"]
    assert vector_fields[0]["dim"] == 8
    assert fake._index.indexes[0]["metric_type"] == "COSINE"


def test_create_namespace_is_idempotent(milvus):
    store, fake = milvus
    store.create_namespace("kb", 8)
    store.create_namespace("kb", 8)
    assert len(fake.create_calls) == 1


def test_upsert_flattens_metadata_and_requires_tenant(milvus):
    store, fake = milvus
    store.create_namespace("kb", 8)
    store.upsert("kb", _records(2))
    row = fake.upsert_calls[0]["data"][0]
    assert row["id"] == "t1_c0" and row["vector"] == [0.1] * 8
    assert row["tenant_id"] == "t1" and row["doc_id"] == "d0" and row["page"] == 0
    with pytest.raises(ValueError, match="tenant_id"):
        store.upsert("kb", [VectorRecord(id="x", vector=[0.1] * 8,
                                         text="x", metadata={})])


def test_search_restores_metadata_and_score(milvus):
    store, fake = milvus
    store.create_namespace("kb", 8)
    store.upsert("kb", _records(2))
    results = store.search("kb", [0.1] * 8, top_k=2, filters={"tenant_id": "t1"})
    assert len(results) == 2
    assert all(isinstance(c, ScoredChunk) for c in results)
    assert results[0].score == 0.9
    assert results[0].metadata["tenant_id"] == "t1"
    assert "vector" not in results[0].metadata  # 系统列不混进 metadata
    assert fake.search_calls[0]["filter"] == "tenant_id == 't1'"


def test_count_all_and_delete(milvus):
    store, fake = milvus
    store.create_namespace("kb", 8)
    store.upsert("kb", _records(3))
    assert store.count("kb") == 3
    assert len(store.all("kb")) == 3
    removed = store.delete_by_metadata("kb", {"tenant_id": "t1"})
    assert removed == 3
    assert store.count("kb") == 0


def test_delete_rejects_empty_filters(milvus):
    store, _ = milvus
    with pytest.raises(ValueError, match="空 filters"):
        store.delete_by_metadata("kb", {})


def test_delete_namespace_and_list(milvus):
    store, _ = milvus
    store.create_namespace("kb1", 8)
    store.create_namespace("kb2", 8)
    assert set(store.list_namespaces()) == {"kb1", "kb2"}
    store.delete_namespace("kb1")
    assert store.list_namespaces() == ["kb2"]


def test_missing_pymilvus_raises_actionable_error(monkeypatch):
    """未装 pymilvus 且未注入 client 时，给出可操作的提示而不是裸 ImportError。"""
    monkeypatch.delitem(sys.modules, "pymilvus", raising=False)
    store = MilvusStore()
    with pytest.raises(RuntimeError, match="pymilvus"):
        store.list_namespaces()
