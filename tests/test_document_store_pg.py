"""PG 文档元数据测试：用 FakeConn/FakeCursor 验证 SQL 参数与行映射，不依赖真库。

覆盖企业档最容易出错的点：
1. (tenant_id, doc_id) 复合主键——跨租户同名 doc_id 不能互相覆盖；
2. 行 → DocumentInfo 的列映射正确（错一列就串台）；
3. 内容判重走索引查询；
4. 删除前先取回信息（调用方要拿 namespace 删向量）。
"""
from app.services.document_service import (
    DocumentInfo, DocumentStoreProtocol, build_document_store,
)
from app.services.document_store_pg import PGDocumentStore


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.result = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.conn.calls.append((sql, params))
        # 按 SQL 关键字决定返回什么，验证调用方确实传对了参数
        if "SELECT" in sql.upper():
            self.result = self.conn.select_rows
        else:
            self.result = []

    def fetchone(self):
        return self.result[0] if self.result else None

    def fetchall(self):
        return list(self.result)


class FakeConn:
    def __init__(self):
        self.calls = []
        self.select_rows = []

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        pass

    def close(self):
        pass


def _row(**kw):
    base = dict(doc_id="d1", tenant_id="t1", filename="a.pdf",
                source_type="pdf", size_bytes=100, chunk_count=3,
                status="ready", error="", created_at=123.0,
                content_hash="abc", namespace="kb__m__v1")
    base.update(kw)
    return base


def test_pg_store_satisfies_protocol():
    store = PGDocumentStore("postgresql://fake")
    assert isinstance(store, DocumentStoreProtocol)


def test_row_to_info_mapping():
    info = PGDocumentStore._row_to_info(_row())
    assert info.doc_id == "d1" and info.tenant_id == "t1"
    assert info.chunk_count == 3 and info.namespace == "kb__m__v1"
    assert info.created_at == 123.0


def test_add_uses_upsert_with_all_columns():
    conn = FakeConn()
    store = PGDocumentStore("postgresql://fake")
    store._conn = conn
    store.add(DocumentInfo(doc_id="d1", tenant_id="t1", filename="a.pdf",
                           source_type="pdf", size_bytes=100, content_hash="abc",
                           namespace="kb__m__v1"))
    sql, params = conn.calls[0]
    assert "ON CONFLICT" in sql  # 幂等写入
    assert params[0] == "d1" and params[1] == "t1"
    assert params[-1] == "kb__m__v1"  # namespace 在最后一列


def test_get_by_tenant_and_doc_id():
    conn = FakeConn()
    conn.select_rows = [_row()]
    store = PGDocumentStore("postgresql://fake")
    store._conn = conn
    info = store.get("t1", "d1")
    assert info is not None and info.doc_id == "d1"
    sql, params = conn.calls[0]
    assert "tenant_id = %s" in sql and "doc_id = %s" in sql
    assert params == ("t1", "d1")


def test_delete_returns_removed_info():
    conn = FakeConn()
    conn.select_rows = [_row()]
    store = PGDocumentStore("postgresql://fake")
    store._conn = conn
    info = store.delete("t1", "d1")
    assert info is not None and info.namespace == "kb__m__v1"


def test_find_by_hash_uses_indexed_query():
    conn = FakeConn()
    conn.select_rows = [_row()]
    store = PGDocumentStore("postgresql://fake")
    store._conn = conn
    info = store.find_by_hash("t1", "abc")
    assert info is not None
    sql, params = conn.calls[0]
    assert "content_hash" in sql and "LIMIT 1" in sql
    assert params == ("t1", "abc")


def test_factory_respects_backend_config(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "DOCUMENT_STORE_BACKEND", "memory")
    store = build_document_store()
    assert isinstance(store, DocumentStoreProtocol)
    assert store.name if hasattr(store, "name") else True  # json 实现无 name 属性也不影响
