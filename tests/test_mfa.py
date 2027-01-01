"""MFA（TOTP + 恢复码）测试：纯函数、UserService 与 FastAPI 登录接口。

策略：
- 降低 PBKDF2 迭代次数加速；每个用例重置账号服务、登录/验证限流器；
- 用可变时钟 monkeypatch time.time，让 TOTP 时间步可推进（避免用例之间睡眠 30s）；
- 接口测试覆盖：登录第一步只发 mfa_token（不能当 access token）、
  动态码验证、同码重放拒绝、恢复码一次性、关闭 MFA 的密码+验证双重确认、管理员重置。
"""
import base64
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from app.api.main import app
from app.config import settings
from app.security.mfa import (
    generate_recovery_codes,
    generate_totp_secret,
    hash_recovery_code,
    normalize_recovery_code,
    provisioning_uri,
    totp,
    verify_recovery_code,
    verify_totp,
)
from app.security.ratelimit import _reset_login_limiter, _reset_mfa_limiter
from app.security.users import (
    ExternalAccountError,
    InvalidCredentialsError,
    InvalidMfaCodeError,
    InMemoryUserStore,
    MfaError,
    User,
    UserService,
    _reset_user_service,
    get_user_service,
)

client = TestClient(app)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(settings, "PASSWORD_HASH_ITERATIONS", 1000)
    monkeypatch.setattr(settings, "MFA_MAX_ATTEMPTS", 5)
    _reset_user_service()
    _reset_login_limiter()
    _reset_mfa_limiter()
    yield
    _reset_user_service()
    _reset_login_limiter()
    _reset_mfa_limiter()


def _login(username: str, password: str):
    return client.post("/auth/login", json={"username": username, "password": password})


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _fixed_clock(monkeypatch, start: float):
    clock = {"now": start}
    monkeypatch.setattr("time.time", lambda: clock["now"])
    return clock


# ===== 纯函数：TOTP =====
def test_totp_rfc6238_test_vector():
    """RFC 6238 Appendix B 的 SHA1 测试向量：T=59 时 8 位 94287082（6 位为 287082）。"""
    secret = base64.b32encode(b"12345678901234567890").decode("ascii")
    assert totp(secret, at=59) == "287082"


def test_totp_window_and_step_returned():
    secret = generate_totp_secret()
    base = 1_000_020  # 30 的倍数
    code = totp(secret, at=base)
    ok, step = verify_totp(secret, code, at=base)
    assert ok and step == base // 30

    # 相邻时间步在窗口内（±1）仍然通过，返回的是签发时刻的步长
    ok_prev, step_prev = verify_totp(secret, code, at=base + 30)
    assert ok_prev and step_prev == base // 30
    ok_next, step_next = verify_totp(secret, code, at=base - 30)
    assert ok_next and step_next == base // 30

    # 超出 ±1 个时间步拒绝
    ok_far, _ = verify_totp(secret, code, at=base + 60)
    assert ok_far is False
    # 非 6 位数字 / 错误码直接拒绝
    assert verify_totp(secret, "abcdef", at=base)[0] is False
    assert verify_totp(secret, "000000", at=base)[0] is False


def test_provisioning_uri_and_secret_shape():
    secret = generate_totp_secret()
    assert len(secret) >= 32 and "=" not in secret
    uri = provisioning_uri(secret, "alice", issuer="企业 KB")
    assert uri.startswith("otpauth://totp/")
    assert f"secret={secret}" in uri
    assert "digits=6" in uri and "period=30" in uri
    assert "algorithm=SHA1" in uri
    assert "%E4%BC%81%E4%B8%9A" in uri or "issuer=" in uri


# ===== 纯函数：恢复码 =====
def test_recovery_codes_are_hashed_and_one_way():
    codes = generate_recovery_codes()
    assert len(codes) == 8
    assert all(len(c) == 11 and c[5] == "-" for c in codes)
    assert len(set(codes)) == 8
    stored = hash_recovery_code(codes[0])
    assert codes[0] not in stored
    assert stored.startswith("sha256$")
    # 用户输入大小写/不带横线也能验证
    loose = codes[0].replace("-", "").lower()
    assert normalize_recovery_code(loose) == normalize_recovery_code(codes[0])
    assert verify_recovery_code(loose, stored) is True
    assert verify_recovery_code(codes[1], stored) is False
    assert verify_recovery_code(codes[0], "not-a-hash") is False
    assert verify_recovery_code(codes[0], "md5$aa$bb") is False


# ===== UserService：绑定、启用、校验、关闭 =====
def _service_with_user():
    svc = UserService(InMemoryUserStore())
    svc.create_user("alice", "StrongPass123", tenant_id="default")
    return svc


def test_service_enable_verify_disable_flow(monkeypatch):
    clock = _fixed_clock(monkeypatch, 1_700_000_000)
    svc = _service_with_user()

    with pytest.raises(MfaError):
        svc.enable_mfa("alice", "123456")  # 还没 setup

    _, secret = svc.begin_mfa_setup("alice")
    # 未启用前重复 setup 会覆盖 pending secret（重新生成密钥）
    _, secret2 = svc.begin_mfa_setup("alice")
    assert secret2 != secret
    secret = secret2

    with pytest.raises(InvalidMfaCodeError):
        svc.enable_mfa("alice", "000000")

    code = totp(secret, at=clock["now"])
    user, recovery_codes = svc.enable_mfa("alice", code)
    assert user.mfa_enabled is True
    assert len(recovery_codes) == 8
    # 启用后旧 token 失效（token_version+1）
    assert user.token_version == 1

    # 启用时用掉的动态码同时间步不能再次用于登录（防重放）
    with pytest.raises(InvalidMfaCodeError):
        svc.verify_mfa("alice", code)

    clock["now"] += 30
    next_code = totp(secret, at=clock["now"])
    assert svc.verify_mfa("alice", next_code).username == "alice"
    # 同码重放拒绝
    with pytest.raises(InvalidMfaCodeError):
        svc.verify_mfa("alice", next_code)

    # 恢复码：小写无横线也能用，用一次即失效
    rc = recovery_codes[0].replace("-", "").lower()
    assert svc.verify_mfa("alice", rc).username == "alice"
    with pytest.raises(InvalidMfaCodeError):
        svc.verify_mfa("alice", rc)
    assert len(svc.get("alice").mfa_recovery_codes) == 7

    # 关闭需要密码 + 当前动态码/恢复码
    clock["now"] += 30
    with pytest.raises(InvalidCredentialsError):
        svc.disable_mfa("alice", "WrongPass123", totp(secret, at=clock["now"]))
    with pytest.raises(InvalidMfaCodeError):
        svc.disable_mfa("alice", "StrongPass123", "000000")
    disabled = svc.disable_mfa("alice", "StrongPass123", totp(secret, at=clock["now"]))
    assert disabled.mfa_enabled is False and disabled.mfa_secret == ""
    assert disabled.mfa_recovery_codes == [] and disabled.token_version == 2
    with pytest.raises(MfaError):
        svc.verify_mfa("alice", "123456")


def test_service_mfa_guards_and_external_account(monkeypatch):
    monkeypatch.setattr("time.time", lambda: 1_700_000_000)
    svc = _service_with_user()
    _, secret = svc.begin_mfa_setup("alice")
    svc.enable_mfa("alice", totp(secret, at=1_700_000_000))
    with pytest.raises(MfaError):
        svc.begin_mfa_setup("alice")  # 已启用不能重复绑定
    with pytest.raises(InvalidMfaCodeError):
        svc.verify_mfa("nobody", "123456")  # 未知账号统一错误，不泄露

    # 管理员重置 MFA：清空绑定并让旧 token 失效
    before = svc.get("alice")
    after = svc.reset_mfa("alice")
    assert after.mfa_enabled is False and after.token_version == before.token_version + 1

    # SSO 账号不支持本地 MFA / 密码操作
    store = InMemoryUserStore([
        User(username="sso_guy", tenant_id="default", password_hash="!",
             auth_source="oidc", external_subject="sub-1", email="s@g.com"),
    ])
    sso_svc = UserService(store)
    with pytest.raises(ExternalAccountError):
        sso_svc.begin_mfa_setup("sso_guy")
    with pytest.raises(ExternalAccountError):
        sso_svc.change_password("sso_guy", "!", "NewStrongPass1")
    with pytest.raises(ExternalAccountError):
        sso_svc.reset_password("sso_guy", "NewStrongPass1")
    with pytest.raises(InvalidCredentialsError):
        sso_svc.authenticate("sso_guy", "anything")


# ===== API：完整登录流程 =====
def test_mfa_login_flow_api(monkeypatch):
    clock = _fixed_clock(monkeypatch, 1_700_100_000)
    svc = get_user_service()
    svc.create_user("mfa_user", "StrongPass123", tenant_id="default")

    # 1) 首次登录（未开启 MFA）→ 直接拿 access token
    first = _login("mfa_user", "StrongPass123")
    assert first.status_code == 200 and first.json()["access_token"]
    token = first.json()["access_token"]

    # 2) 开启 MFA：setup → enable（返回恢复码 + 新 token）
    setup = client.post("/auth/mfa/setup", headers=_auth(token))
    assert setup.status_code == 200, setup.text
    body = setup.json()
    assert body["digits"] == 6 and body["period"] == 30
    assert body["otpauth_uri"].startswith("otpauth://totp/")
    secret = body["secret"]

    wrong = client.post("/auth/mfa/enable", headers=_auth(token), json={"code": "000000"})
    assert wrong.status_code == 400
    enable = client.post("/auth/mfa/enable", headers=_auth(token),
                         json={"code": totp(secret, at=clock["now"])})
    assert enable.status_code == 200, enable.text
    enable_body = enable.json()
    assert len(enable_body["recovery_codes"]) == 8
    new_token = enable_body["access_token"]
    assert new_token != token
    assert client.get("/auth/me", headers=_auth(token)).status_code == 401  # 旧 token 失效
    me = client.get("/auth/me", headers=_auth(new_token))
    assert me.status_code == 200 and me.json()["mfa_enabled"] is True

    # 3) 开启后登录：第一步只有 mfa_required + mfa_token，没有 access_token
    clock["now"] += 30
    step1 = _login("mfa_user", "StrongPass123")
    assert step1.status_code == 200
    step1_json = step1.json()
    assert step1_json["mfa_required"] is True
    assert "access_token" not in step1_json
    mfa_token = step1_json["mfa_token"]
    # mfa_token 不能当 access token 用
    assert client.get("/auth/me", headers=_auth(mfa_token)).status_code == 401
    assert client.post("/ask", headers=_auth(mfa_token), json={"question": "hi"}).status_code == 401

    # 4) 错误验证码 → 401；正确动态码 → 200 access token
    assert client.post("/auth/mfa/verify", json={
        "mfa_token": mfa_token, "code": "000000"}).status_code == 401
    ok = client.post("/auth/mfa/verify", json={
        "mfa_token": mfa_token, "code": totp(secret, at=clock["now"])})
    assert ok.status_code == 200, ok.text
    access = ok.json()["access_token"]
    assert client.get("/auth/me", headers=_auth(access)).json()["username"] == "mfa_user"

    # 5) 同一个动态码重放：重新登录第一步再用同码 → 401
    replay_step = _login("mfa_user", "StrongPass123").json()
    replay = client.post("/auth/mfa/verify", json={
        "mfa_token": replay_step["mfa_token"], "code": totp(secret, at=clock["now"])})
    assert replay.status_code == 401

    # 6) 恢复码登录成功；同一恢复码再次使用失败
    recovery_code = enable_body["recovery_codes"][0].replace("-", "").lower()
    rc_step = _login("mfa_user", "StrongPass123").json()
    rc_ok = client.post("/auth/mfa/verify", json={
        "mfa_token": rc_step["mfa_token"], "code": recovery_code})
    assert rc_ok.status_code == 200, rc_ok.text
    rc_again = _login("mfa_user", "StrongPass123").json()
    assert client.post("/auth/mfa/verify", json={
        "mfa_token": rc_again["mfa_token"], "code": recovery_code}).status_code == 401

    # 7) 关闭 MFA：密码 + 动态码双重确认，关闭后登录直接拿 access token
    clock["now"] += 30
    bad_pw = client.post("/auth/mfa/disable", headers=_auth(rc_ok.json()["access_token"]),
                         json={"password": "WrongPass123",
                               "code": totp(secret, at=clock["now"])})
    assert bad_pw.status_code == 400
    disabled = client.post("/auth/mfa/disable", headers=_auth(rc_ok.json()["access_token"]),
                           json={"password": "StrongPass123",
                                 "code": totp(secret, at=clock["now"])})
    assert disabled.status_code == 200, disabled.text
    assert client.get("/auth/me", headers=_auth(rc_ok.json()["access_token"])).status_code == 401
    final = _login("mfa_user", "StrongPass123")
    assert final.status_code == 200 and final.json()["access_token"]


def test_mfa_verify_rate_limited(monkeypatch):
    clock = _fixed_clock(monkeypatch, 1_700_200_000)
    monkeypatch.setattr(settings, "MFA_MAX_ATTEMPTS", 2)
    _reset_mfa_limiter()
    svc = get_user_service()
    svc.create_user("mfa_user", "StrongPass123", tenant_id="default")
    token = _login("mfa_user", "StrongPass123").json()["access_token"]
    secret = client.post("/auth/mfa/setup", headers=_auth(token)).json()["secret"]
    client.post("/auth/mfa/enable", headers=_auth(token),
                json={"code": totp(secret, at=clock["now"])})

    step1 = _login("mfa_user", "StrongPass123").json()
    for _ in range(2):
        assert client.post("/auth/mfa/verify", json={
            "mfa_token": step1["mfa_token"], "code": "000000"}).status_code == 401
    blocked = client.post("/auth/mfa/verify", json={
        "mfa_token": step1["mfa_token"], "code": "000000"})
    assert blocked.status_code == 429


def test_admin_reset_mfa_and_permissions(monkeypatch):
    clock = _fixed_clock(monkeypatch, 1_700_300_000)
    admin_token = _login("admin", "admin123").json()["access_token"]
    client.post("/users", headers=_auth(admin_token), json={
        "username": "bob", "password": "StrongPass123", "tenant_id": "default"})
    bob_token = _login("bob", "StrongPass123").json()["access_token"]
    secret = client.post("/auth/mfa/setup", headers=_auth(bob_token)).json()["secret"]
    enabled = client.post("/auth/mfa/enable", headers=_auth(bob_token),
                          json={"code": totp(secret, at=clock["now"])})
    assert enabled.status_code == 200
    bob_live_token = enabled.json()["access_token"]

    # 普通用户（开启 MFA 的 bob）不能调用管理员重置接口
    assert client.post("/users/bob/reset-mfa",
                       headers=_auth(bob_live_token)).status_code == 403

    reset = client.post("/users/bob/reset-mfa", headers=_auth(admin_token))
    assert reset.status_code == 200
    assert reset.json() == {"ok": True, "username": "bob", "mfa_enabled": False}
    # 重置后旧 token 失效，且重新登录不再要求 MFA
    assert client.get("/auth/me", headers=_auth(bob_live_token)).status_code == 401
    assert _login("bob", "StrongPass123").json().get("access_token")
    assert client.post("/users/nobody/reset-mfa",
                       headers=_auth(admin_token)).status_code == 404


def test_mfa_endpoints_require_bound_account_and_feature(monkeypatch):
    # 演示签发 token 没有绑定账号 → 400
    demo = client.post("/auth/token", json={"tenant_id": "default", "role": "admin"}).json()
    resp = client.post("/auth/mfa/setup", headers=_auth(demo["access_token"]))
    assert resp.status_code == 400

    # MFA_ENABLED=false 时不开放绑定
    token = _login("admin", "admin123").json()["access_token"]
    monkeypatch.setattr(settings, "MFA_ENABLED", False)
    assert client.post("/auth/mfa/setup", headers=_auth(token)).status_code == 404
