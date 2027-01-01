"""刷新令牌测试：轮换、重放检测、吊销、账号状态联动与接口链路。

策略：
- 单元测试直接用 InMemoryRefreshTokenStore + RefreshTokenService，不经过 HTTP；
- 接口测试走登录 → refresh 轮换 → 旧 token 重放 → 家族吊销的完整链路；
- 每个用例重置账号服务 / 刷新令牌单例 / 限流器，降低 PBKDF2 迭代次数加速。
"""
import pytest
from fastapi.testclient import TestClient

from app.api.main import app
from app.config import settings
from app.security.ratelimit import _reset_login_limiter
from app.security.refresh_tokens import (
    InMemoryRefreshTokenStore,
    InvalidRefreshTokenError,
    RefreshTokenService,
    _reset_refresh_tokens,
    get_refresh_service,
)
from app.security.users import _reset_user_service, get_user_service

client = TestClient(app)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(settings, "PASSWORD_HASH_ITERATIONS", 1000)
    _reset_user_service()
    _reset_login_limiter()
    _reset_refresh_tokens()
    yield
    _reset_user_service()
    _reset_login_limiter()
    _reset_refresh_tokens()


def _login(username: str = "admin", password: str = "admin123") -> dict:
    resp = client.post("/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _unit_service(ttl: int = 3600) -> RefreshTokenService:
    return RefreshTokenService(InMemoryRefreshTokenStore(family_ttl_seconds=ttl),
                               ttl_seconds=ttl)


# ===== 单元：服务层 =====
def test_issue_and_rotate_returns_new_token():
    svc = get_user_service()
    user = svc.get("admin")
    rt = _unit_service()
    token, ttl = rt.issue(user)
    assert token and ttl == 3600

    rotated_user, new_token, new_ttl = rt.rotate(token, svc)
    assert rotated_user.username == "admin"
    assert new_token != token
    assert new_ttl == 3600

    # 新 token 可继续轮换
    _, third_token, _ = rt.rotate(new_token, svc)
    assert third_token not in (token, new_token)


def test_reuse_of_rotated_token_revokes_family():
    svc = get_user_service()
    user = svc.get("admin")
    rt = _unit_service()
    token, _ = rt.issue(user)
    _, new_token, _ = rt.rotate(token, svc)

    with pytest.raises(InvalidRefreshTokenError) as excinfo:
        rt.rotate(token, svc)
    assert excinfo.value.reused is True
    assert excinfo.value.username == "admin"

    # 整条家族被吊销：合法的新 token 也失效，必须重新登录
    with pytest.raises(InvalidRefreshTokenError):
        rt.rotate(new_token, svc)


def test_logout_revoke_family_and_returns_username():
    svc = get_user_service()
    user = svc.get("admin")
    rt = _unit_service()
    token, _ = rt.issue(user)

    assert rt.revoke(token) == "admin"
    assert rt.revoke("") is None
    assert rt.revoke("not-a-real-token") is None
    with pytest.raises(InvalidRefreshTokenError):
        rt.rotate(token, svc)
    # 同一家族里另一条 token 也失效
    token2, _ = rt.issue(user, family_id="family-x")
    token3, _ = rt.issue(user, family_id="family-x")
    rt.revoke(token2)
    with pytest.raises(InvalidRefreshTokenError):
        rt.rotate(token3, svc)


def test_expired_refresh_token_rejected():
    svc = get_user_service()
    user = svc.get("admin")
    rt = _unit_service()
    token, ttl = rt.issue(user, ttl_seconds=-1)
    assert ttl == -1
    with pytest.raises(InvalidRefreshTokenError) as excinfo:
        rt.rotate(token, svc)
    assert excinfo.value.reused is False


def test_token_version_change_invalidates_refresh_token():
    """改密 / 停用 / 重置 MFA 都会让 token_version+1，旧 refresh token 随即失效。"""
    svc = get_user_service()
    user = svc.get("admin")
    rt = _unit_service()
    token, _ = rt.issue(user)

    svc.change_password("admin", "admin123", "BrandNewPass123")
    with pytest.raises(InvalidRefreshTokenError):
        rt.rotate(token, svc)


def test_unknown_refresh_token_rejected():
    svc = get_user_service()
    rt = _unit_service()
    with pytest.raises(InvalidRefreshTokenError):
        rt.rotate("totally-invalid", svc)
    with pytest.raises(InvalidRefreshTokenError):
        rt.rotate("", svc)


# ===== 接口：登录 / 刷新 / 重放 / 退出 =====
def test_login_issues_refresh_and_refresh_rotates():
    body = _login()
    assert body["refresh_token"]
    assert body["refresh_expires_in"] == settings.REFRESH_TOKEN_TTL_SECONDS

    r1 = client.post("/auth/refresh", json={"refresh_token": body["refresh_token"]})
    assert r1.status_code == 200, r1.text
    b1 = r1.json()
    assert b1["access_token"] and b1["refresh_token"] != body["refresh_token"]
    assert b1["username"] == "admin" and b1["tenant_id"] == "default"
    assert b1["role"] == "admin"
    assert b1["refresh_expires_in"] == settings.REFRESH_TOKEN_TTL_SECONDS

    # 新 access token 可用
    me = client.get("/auth/me", headers=_auth(b1["access_token"]))
    assert me.status_code == 200 and me.json()["username"] == "admin"

    # 旧 refresh token 再次使用：401 重放，且整个家族被吊销
    replay = client.post("/auth/refresh", json={"refresh_token": body["refresh_token"]})
    assert replay.status_code == 401
    family_dead = client.post("/auth/refresh", json={"refresh_token": b1["refresh_token"]})
    assert family_dead.status_code == 401


def test_refresh_rejects_invalid_token_payload():
    assert client.post("/auth/refresh", json={"refresh_token": "nope"}).status_code == 401
    assert client.post("/auth/refresh", json={}).status_code == 401


def test_logout_revokes_refresh_token():
    body = _login()
    out = client.post("/auth/logout", json={"refresh_token": body["refresh_token"]})
    assert out.status_code == 200 and out.json()["ok"] is True
    assert client.post("/auth/refresh", json={"refresh_token": body["refresh_token"]}).status_code == 401
    # 幂等：重复退出 / 传无效 token 也返回 ok
    assert client.post("/auth/logout", json={"refresh_token": body["refresh_token"]}).status_code == 200
    assert client.post("/auth/logout", json={}).status_code == 200


def test_refresh_rejected_when_user_disabled():
    body = _login("startup_user", "admin123")
    get_user_service().update_user("startup_user", status="disabled")
    resp = client.post("/auth/refresh", json={"refresh_token": body["refresh_token"]})
    assert resp.status_code == 401


def test_change_password_returns_new_refresh_and_invalidates_old():
    body = _login()
    old_refresh = body["refresh_token"]
    changed = client.post(
        "/auth/change-password",
        json={"old_password": "admin123", "new_password": "BrandNewPass123"},
        headers=_auth(body["access_token"]),
    )
    assert changed.status_code == 200, changed.text
    new_body = changed.json()
    assert new_body["refresh_token"] and new_body["refresh_token"] != old_refresh

    # 旧 refresh 因 token_version 变化失效；新 refresh 可用
    assert client.post("/auth/refresh", json={"refresh_token": old_refresh}).status_code == 401
    assert client.post("/auth/refresh", json={"refresh_token": new_body["refresh_token"]}).status_code == 200


def test_refresh_response_uses_current_account_role_and_tenant():
    """refresh 时以数据库账号为准：角色变更后换出的 token 带新角色。"""
    body = _login("law_admin", "admin123")
    # 把 law_admin 降为普通用户（需要另一个管理员操作；这里直接改服务）
    get_user_service().update_user("law_admin", role="user")
    resp = client.post("/auth/refresh", json={"refresh_token": body["refresh_token"]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["role"] == "user"
    me = client.get("/auth/me", headers=_auth(resp.json()["access_token"]))
    assert me.status_code == 200 and me.json()["role"] == "user"
