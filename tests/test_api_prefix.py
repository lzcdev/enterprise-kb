"""验证 /api 前缀与裸路径双形态：开发态走 Vite proxy（裸路径），
生产态 FastAPI 同源托管（带 /api）。两种都必须命中同一套后端路由。

回归背景：曾出现"点击进入控制台报 Method not allowed"——
前端 baseURL=/api 打到只认裸路径的后端，被 SPA 的 GET 兜底返回 405。
"""
from fastapi.testclient import TestClient

from app.api.main import app

client = TestClient(app)


def test_api_prefixed_auth_token_works():
    """生产态路径：POST /api/auth/token 必须能签发 token，不能被 SPA 吞成 405。"""
    resp = client.post("/api/auth/token", json={"tenant_id": "default", "role": "admin"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["token_type"] == "bearer"
    assert body["tenant_id"] == "default"
    assert body["access_token"]


def test_api_prefixed_health_returns_json_not_html():
    """关键回归：/api/health 必须返回 JSON，不能是 SPA 的 index.html。"""
    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/json")
    assert resp.json() == {"status": "ok"}


def test_bare_auth_token_still_works():
    """开发态路径：Vite proxy rewrite 后的裸路径不能被破坏。"""
    resp = client.post("/auth/token", json={"tenant_id": "default", "role": "admin"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["access_token"]


def test_api_prefixed_ask_with_token():
    """带前缀的问答接口走同一套鉴权与业务逻辑。"""
    token = client.post(
        "/api/auth/token", json={"tenant_id": "default", "role": "admin"}
    ).json()["access_token"]
    resp = client.post(
        "/api/ask",
        json={"question": "忘记密码怎么办？"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    assert "answer" in resp.json()


def test_spa_fallback_still_serves_frontend():
    """归一化不能破坏 SPA 路由：/chat 仍应返回 index.html。"""
    resp = client.get("/chat")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
