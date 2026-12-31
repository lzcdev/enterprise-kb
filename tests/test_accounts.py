"""账号密码身份体系测试：密码哈希、账号服务、登录/改密/停用接口。

策略：
- 测试里把 PASSWORD_HASH_ITERATIONS 调到 1000（生产默认 600,000），避免每个用例
  都在 PBKDF2 上耗时间；哈希串自带迭代数，校验逻辑不受影响。
- 每个用例前重置账号服务与登录限流器单例，用例之间零串扰。
- 接口测试直接打 FastAPI TestClient，覆盖"真实登录 → 带 token 访问 → 停用/改密失效"
  完整链路，而不仅是单元函数。
"""
import base64
import json
import os
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from app.api.main import app
from app.config import settings
from app.security.auth import TokenError, issue_token, verify_token
from app.security.passwords import (
    PasswordPolicyError,
    hash_password,
    needs_rehash,
    validate_password_policy,
    verify_password,
)
from app.security.ratelimit import _reset_login_limiter
from app.security.users import (
    InvalidCredentialsError,
    InMemoryUserStore,
    LastAdminError,
    User,
    UserError,
    UserExistsError,
    UserService,
    _reset_user_service,
    build_user_service,
    get_user_service,
)

client = TestClient(app)


@pytest.fixture(autouse=True)
def _fast_and_isolated(monkeypatch):
    monkeypatch.setattr(settings, "PASSWORD_HASH_ITERATIONS", 1000)
    _reset_user_service()
    _reset_login_limiter()
    yield
    _reset_user_service()
    _reset_login_limiter()


def _login(username: str, password: str):
    return client.post("/auth/login", json={"username": username, "password": password})


def _auth_header(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


# ===== 密码哈希与策略 =====
def test_password_hash_roundtrip_and_unique_salt():
    h1 = hash_password("CorrectHorseBattery1")
    h2 = hash_password("CorrectHorseBattery1")
    assert h1 != h2                      # 随机盐：同密码两次哈希不同
    assert h1.startswith("pbkdf2_sha256$1000$")
    assert verify_password("CorrectHorseBattery1", h1)
    assert not verify_password("CorrectHorseBattery2", h1)
    assert "CorrectHorseBattery1" not in h1


def test_verify_rejects_malformed_or_foreign_hash():
    for bad in ["", "plaintext", "pbkdf2_sha256$abc$x$y", "md5$1$a$b",
                "pbkdf2_sha256$1000$!!!$!!!", None]:
        assert verify_password("whatever", bad) is False  # type: ignore[arg-type]


def test_password_policy():
    with pytest.raises(PasswordPolicyError, match="至少"):
        validate_password_policy("short1")
    with pytest.raises(PasswordPolicyError, match="最多"):
        validate_password_policy("a" * 129)
    with pytest.raises(PasswordPolicyError, match="常见"):
        validate_password_policy("admin123")
    with pytest.raises(PasswordPolicyError, match="用户名"):
        validate_password_policy("xx_alice_pw1", username="alice")
    with pytest.raises(PasswordPolicyError, match="空白"):
        validate_password_policy(" GoodPass123 ")
    # 允许长口令短语，不强制大小写+符号组合
    validate_password_policy("correct horse battery staple", username="alice")


def test_needs_rehash_when_iterations_below_current(monkeypatch):
    old = hash_password("GoodPass123!", iterations=1000)
    assert needs_rehash(old) is False
    monkeypatch.setattr(settings, "PASSWORD_HASH_ITERATIONS", 5000)
    assert needs_rehash(old) is True


# ===== 账号服务（内存存储）=====
def _fresh_service() -> UserService:
    return UserService(InMemoryUserStore())


def test_create_authenticate_and_case_insensitive_username():
    svc = _fresh_service()
    user = svc.create_user("Alice", "Str0ngPassphrase", tenant_id="default", role="user")
    assert user.username == "alice"
    assert svc.get("ALICE").username == "alice"
    assert svc.authenticate("alice", "Str0ngPassphrase").tenant_id == "default"
    with pytest.raises(InvalidCredentialsError):
        svc.authenticate("alice", "WrongPass123!")
    with pytest.raises(InvalidCredentialsError):
        svc.authenticate("nobody", "Whatever123!")
    assert "password_hash" not in user.public_dict()


def test_create_user_validation():
    svc = _fresh_service()
    with pytest.raises(ValueError, match="用户名"):
        svc.create_user("ab", "Str0ngPassphrase", tenant_id="default")
    with pytest.raises(ValueError, match="角色"):
        svc.create_user("bob", "Str0ngPassphrase", tenant_id="default", role="root")
    with pytest.raises(PasswordPolicyError):
        svc.create_user("bob", "admin123", tenant_id="default")
    from app.tenancy.registry import TenantNotFoundError
    with pytest.raises(TenantNotFoundError):
        svc.create_user("bob", "Str0ngPassphrase", tenant_id="ghost")
    svc.create_user("bob", "Str0ngPassphrase", tenant_id="default")
    with pytest.raises(UserExistsError):
        svc.create_user("BOB", "AnotherPass123", tenant_id="default")


def test_disabled_user_cannot_authenticate():
    svc = _fresh_service()
    svc.create_user("carol", "Str0ngPassphrase", tenant_id="default")
    svc.update_user("carol", status="disabled")
    with pytest.raises(InvalidCredentialsError):
        svc.authenticate("carol", "Str0ngPassphrase")


def test_change_and_reset_password_bump_token_version():
    svc = _fresh_service()
    u = svc.create_user("dave", "Str0ngPassphrase", tenant_id="default")
    with pytest.raises(InvalidCredentialsError, match="原密码"):
        svc.change_password("dave", "WrongOld123", "NewStrongPass1")
    with pytest.raises(PasswordPolicyError):
        svc.change_password("dave", "Str0ngPassphrase", "Str0ngPassphrase")
    changed = svc.change_password("dave", "Str0ngPassphrase", "NewStrongPass1")
    assert changed.token_version == u.token_version + 1
    assert svc.authenticate("dave", "NewStrongPass1")
    with pytest.raises(InvalidCredentialsError):
        svc.authenticate("dave", "Str0ngPassphrase")
    reset = svc.reset_password("dave", "ResetPass2026!")
    assert reset.token_version == changed.token_version + 1
    assert svc.authenticate("dave", "ResetPass2026!")


def test_update_user_guards_self_and_last_admin():
    svc = _fresh_service()
    svc.create_user("root", "Str0ngPassphrase", tenant_id="default", role="admin")
    svc.create_user("ops", "Str0ngPassphrase", tenant_id="default", role="admin")
    with pytest.raises(UserError, match="当前登录账号"):
        svc.update_user("root", status="disabled", actor_username="root")
    with pytest.raises(UserError, match="当前登录账号"):
        svc.update_user("root", role="user", actor_username="root")
    # 还有另一个管理员时，允许把 ops 降级
    svc.update_user("ops", role="user", actor_username="root")
    # 此时 root 是最后一个管理员，不能通过其他管理员路径把自己降级/停用
    with pytest.raises(LastAdminError):
        svc.update_user("root", role="user", actor_username="bootstrap")
    with pytest.raises(LastAdminError):
        svc.update_user("root", status="disabled")


def test_demo_accounts_seeded_only_in_prototype(monkeypatch):
    svc = get_user_service()
    assert svc.get("admin") is not None
    assert svc.get("law_admin").tenant_id == "law_firm"
    assert svc.authenticate("admin", "admin123").role == "admin"

    _reset_user_service()
    monkeypatch.setattr(settings, "TIER", "local-prod")
    monkeypatch.setattr(settings, "USER_STORE_BACKEND", "memory")
    prod_service = build_user_service()
    assert prod_service.list_users() == []   # 非 prototype 档绝不播种弱口令账号


# ===== JWT 账号声明 =====
def test_token_carries_account_claims_and_rejects_bad_alg():
    token = issue_token("law_firm", role="admin", username="alice", token_version=3)
    payload = verify_token(token)
    assert (payload.tenant_id, payload.role, payload.username, payload.token_version) == (
        "law_firm", "admin", "alice", 3)
    legacy = verify_token(issue_token("default", role="admin"))
    assert legacy.username == "" and legacy.token_version == 0

    h, p, s = token.split(".")
    bad_header = base64.urlsafe_b64encode(json.dumps({"alg": "none", "typ": "JWT"}).encode()).rstrip(b"=").decode()
    with pytest.raises(TokenError, match="算法"):
        verify_token(f"{bad_header}.{p}.{s}")


# ===== 接口：登录 / me / 改密 / 停用 =====
def test_login_and_me_roundtrip():
    resp = _login("admin", "admin123")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["username"] == "admin"
    assert body["tenant_id"] == "default"
    assert body["role"] == "admin"
    assert body["token_type"] == "bearer"
    assert body["expires_in"] == settings.ACCESS_TOKEN_TTL_SECONDS

    me = client.get("/auth/me", headers=_auth_header(body["access_token"]))
    assert me.status_code == 200
    assert me.json()["username"] == "admin"
    # /api 前缀同样可用
    me_api = client.get("/api/auth/me", headers=_auth_header(body["access_token"]))
    assert me_api.status_code == 200 and me_api.json()["username"] == "admin"


def test_login_failures_are_generic():
    bad_pw = _login("admin", "definitely-wrong")
    no_user = _login("ghost_user", "definitely-wrong")
    assert bad_pw.status_code == 401 and no_user.status_code == 401
    assert bad_pw.json()["detail"] == no_user.json()["detail"] == "用户名或密码错误"


def test_legacy_demo_token_still_works():
    """历史 /auth/token（prototype 演示签发）与无 sub 的旧 token 保持兼容。"""
    resp = client.post("/auth/token", json={"tenant_id": "default", "role": "admin"})
    assert resp.status_code == 200
    me = client.get("/auth/me", headers=_auth_header(resp.json()["access_token"]))
    assert me.status_code == 200
    assert me.json()["username"] == "" and me.json()["role"] == "admin"


def test_admin_creates_user_then_disable_and_reset_invalidate_tokens():
    admin_token = _login("admin", "admin123").json()["access_token"]
    created = client.post("/users", headers=_auth_header(admin_token), json={
        "username": "bob", "password": "StrongPass123", "tenant_id": "startup", "role": "user"})
    assert created.status_code == 201, created.text
    assert created.json()["username"] == "bob"
    assert "password_hash" not in created.json()

    bob_token = _login("bob", "StrongPass123").json()["access_token"]
    assert client.get("/auth/me", headers=_auth_header(bob_token)).json()["tenant_id"] == "startup"

    # 停用：已签发 token 下一次请求立即 401，登录也被拒
    patched = client.patch("/users/bob", headers=_auth_header(admin_token), json={"status": "disabled"})
    assert patched.status_code == 200 and patched.json()["status"] == "disabled"
    assert client.get("/auth/me", headers=_auth_header(bob_token)).status_code == 401
    assert _login("bob", "StrongPass123").status_code == 401

    # 重新启用 → 管理员重置密码 → 旧 token 仍失效（token_version 变了）
    client.patch("/users/bob", headers=_auth_header(admin_token), json={"status": "active"})
    reset = client.post("/users/bob/reset-password", headers=_auth_header(admin_token),
                        json={"new_password": "ResetPass2026!"})
    assert reset.status_code == 200
    assert client.get("/auth/me", headers=_auth_header(bob_token)).status_code == 401
    assert _login("bob", "StrongPass123").status_code == 401
    assert _login("bob", "ResetPass2026!").status_code == 200


def test_change_password_rotates_token():
    admin_token = _login("admin", "admin123").json()["access_token"]
    client.post("/users", headers=_auth_header(admin_token), json={
        "username": "erin", "password": "OldPass12345", "tenant_id": "default"})
    old_token = _login("erin", "OldPass12345").json()["access_token"]

    wrong = client.post("/auth/change-password", headers=_auth_header(old_token),
                        json={"old_password": "WrongPass12345", "new_password": "FreshPass12345"})
    assert wrong.status_code == 400
    ok = client.post("/auth/change-password", headers=_auth_header(old_token),
                     json={"old_password": "OldPass12345", "new_password": "FreshPass12345"})
    assert ok.status_code == 200, ok.text
    new_token = ok.json()["access_token"]
    assert new_token != old_token
    assert client.get("/auth/me", headers=_auth_header(old_token)).status_code == 401
    assert client.get("/auth/me", headers=_auth_header(new_token)).status_code == 200
    assert _login("erin", "OldPass12345").status_code == 401
    assert _login("erin", "FreshPass12345").status_code == 200


def test_users_api_permissions_and_conflicts():
    admin_token = _login("admin", "admin123").json()["access_token"]
    user_token = _login("startup_user", "admin123").json()["access_token"]

    # 普通用户访问管理接口 → 403
    assert client.get("/users", headers=_auth_header(user_token)).status_code == 403
    assert client.post("/users", headers=_auth_header(user_token), json={
        "username": "hacker", "password": "HackerPass123"}).status_code == 403

    # 重复用户名 → 409；弱密码 → 400；不存在租户 → 404
    assert client.post("/users", headers=_auth_header(admin_token), json={
        "username": "admin", "password": "AnotherPass123"}).status_code == 409
    assert client.post("/users", headers=_auth_header(admin_token), json={
        "username": "weakling", "password": "admin123"}).status_code == 400
    assert client.post("/users", headers=_auth_header(admin_token), json={
        "username": "nomad", "password": "NomadPass123", "tenant_id": "ghost"}).status_code == 404

    listed = client.get("/users?tenant_id=law_firm", headers=_auth_header(admin_token))
    assert listed.status_code == 200
    assert [u["username"] for u in listed.json()["users"]] == ["law_admin"]
    assert all("password_hash" not in u for u in listed.json()["users"])

    # 管理员不能停用/降级自己（防止把自己锁在门外）
    self_disable = client.patch("/users/admin", headers=_auth_header(admin_token),
                                json={"status": "disabled"})
    assert self_disable.status_code == 400


def test_login_rate_limited(monkeypatch):
    monkeypatch.setattr(settings, "LOGIN_MAX_ATTEMPTS", 2)
    _reset_login_limiter()
    assert _login("admin", "wrong-1").status_code == 401
    assert _login("admin", "wrong-2").status_code == 401
    blocked = _login("admin", "admin123")
    assert blocked.status_code == 429
