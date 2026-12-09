"""文档管理 API 测试：上传 -> 列表 -> 溯源 -> 删除，以及跨租户隔离。

用 FastAPI TestClient 直接打接口，不起真实服务器。
注意 mem store 是进程内单例，测试间要自己清理，避免互相污染。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient

from app.api.main import app, _doc_service, _doc_store

client = TestClient(app)


def _token(tenant: str = "default", role: str = "admin") -> str:
    r = client.post("/auth/token", json={"tenant_id": tenant, "role": role})
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


def _cleanup(tenant: str = "default"):
    for doc in list(_doc_service.list_documents(tenant)):
        _doc_service.delete(tenant, doc.doc_id)


def test_upload_list_stats_and_delete():
    """完整生命周期：上传 -> 元数据正确 -> 列表可见 -> 统计 -> 删除后消失。"""
    _cleanup()
    token = _token()
    headers = {"Authorization": f"Bearer {token}"}
    content = b"# \xe6\xb5\x8b\xe8\xaf\x95\xe6\x96\x87\xe6\xa1\xa3\n\n\xe4\xb8\x83\xe5\x88\xa0\xe6\x9d\xa1\xe4\xbb\xb6\xe5\x85\x8b\xe5\xae\xb9\xef\xbc\x9a\xe4\xb8\x83\xe5\x94\xae\xe5\x90\x8e\xe4\xb8\x83\xe6\x97\xa5\xe5\x86\x85\xe5\x8f\xaf\xe4\xbb\xa5\xe9\x80\x80\xe6\xac\xbe\xe3\x80\x82\n"

    resp = client.post("/documents/upload", headers=headers,
                       files={"file": ("test.md", content, "text/markdown")})
    assert resp.status_code == 201, resp.text
    info = resp.json()
    assert info["filename"] == "test.md"
    assert info["status"] == "ready", info.get("error")
    assert info["chunk_count"] >= 1
    doc_id = info["doc_id"]

    listed = client.get("/documents", headers=headers).json()["documents"]
    assert any(d["doc_id"] == doc_id for d in listed)

    stats = client.get("/documents/stats", headers=headers).json()
    assert stats["document_count"] >= 1
    assert stats["chunk_count"] >= 1

    # 幂等：同样内容重传不产生新文档
    again = client.post("/documents/upload", headers=headers,
                        files={"file": ("test.md", content, "text/markdown")})
    assert again.status_code == 201
    assert again.json()["doc_id"] == doc_id, "内容相同应命中去重"

    deleted = client.delete(f"/documents/{doc_id}", headers=headers)
    assert deleted.status_code == 200
    assert not any(d["doc_id"] == doc_id
                   for d in client.get("/documents", headers=headers).json()["documents"])


def test_tenant_isolation_on_documents():
    """A 租户看不到也删不掉 B 租户的文档。"""
    _cleanup("default")
    _cleanup("law_firm")
    a_token = _token("default")
    b_token = _token("law_firm")
    content = b"# B tenant private doc\n\nsecret content for law firm only.\n"

    up = client.post("/documents/upload",
                     headers={"Authorization": f"Bearer {b_token}"},
                     files={"file": ("private.md", content, "text/markdown")})
    assert up.status_code == 201, up.text
    doc_id = up.json()["doc_id"]

    a_docs = client.get("/documents",
                        headers={"Authorization": f"Bearer {a_token}"}).json()["documents"]
    assert all(d["doc_id"] != doc_id for d in a_docs), "A 租户不该看到 B 的文档"

    # 用 A 的 token 删 B 的文档 -> 404
    resp = client.delete(f"/documents/{doc_id}",
                         headers={"Authorization": f"Bearer {a_token}"})
    assert resp.status_code == 404
    _cleanup("law_firm")


def test_upload_rejects_bad_file_type():
    """白名单外的后缀必须被拒，不能靠前端限制。"""
    _cleanup()
    token = _token()
    resp = client.post("/documents/upload",
                       headers={"Authorization": f"Bearer {token}"},
                       files={"file": ("evil.exe", b"MZ\x00\x01", "application/octet-stream")})
    assert resp.status_code == 400
    assert "不支持" in resp.json()["detail"]
