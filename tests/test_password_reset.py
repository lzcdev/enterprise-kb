"""找回密码与邮箱验证测试：一次性 token、邮件 outbox、限流、防枚举与配置自检。

用 RecordingMailer 替换真实发信，从 outbox 里取出邮件链接解析 token；
每个用例重置账号服务、邮件令牌存储、限流器、审计存储与刷新令牌单例。
"""
import re

import pytest
from fastapi.testclient import TestClient

from app.api.main import app
from app.config import Settings, settings, validate_runtime
from app.security.audit import _reset_audit_store
from app.security.auth import issue_token
from app.security.email_tokens import (
    PURPOSE_EMAIL_VERIFY,
    _reset_email_token_store,
    issue_email_token,
)
from app.security.mailer import RecordingMailer, _reset_mailer, set_mailer
from app.security.ratelimit import (
    _reset_email_limiter,
    _reset_login_limiter,
    _reset_mfa_limiter,
)
from app.security.refresh_tokens import _reset_refresh_tokens
from app.security.users import _reset_user_service, get_user_service

client = TestClient(app)


class BrokenMailer:
    def send(self, to: str, subject: str, text: str) -> None:
        raise RuntimeError("smtp down")


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(settings, "PASSWORD_HASH_ITERATIONS", 1000)
    monkeypatch.setattr(settings, "PASSWORD_RESET_ENABLED", True)
    monkeypatch.setattr(settings, "EMAIL_MAX_ATTEMPTS", 50)
    _reset_user_service()
    _reset_login_limiter()
    _reset_mfa_limiter()
    _reset_email_limiter()
    _reset_email_token_store()
    _reset_refresh_tokens()
    _reset_audit_store()
    mailer = RecordingMailer()
    set_mailer(mailer)
    yield mailer
    _reset_user_service()
    _reset_login_limiter()
    _reset_mfa_limiter()
    _reset_email_limiter()
    _reset_email_token_store()
    _reset_refresh_tokens()
    _reset_audit_store()
    _reset_mailer()


def _login(username: str, password: str):
    return client.post("/auth/login", json={"username": username, "password": password})


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _create_alice(email: str = "alice@example.com", password: str = "StrongPass123"):
    return get_user_service().create_user(
        "alice", password, tenant_id="default", email=email)


def _token_from_mail(mail: dict, path: str) -> str:
    match = re.search(rf"{re.escape(path)}\?token=([A-Za-z0-9_\-]+)", mail["text"])
    assert match, mail["text"]
    return match.group(1)


# ===== 找回密码 =====
def test_forgot_password_sends_link_and_reset_works(_isolated):
    mailer = _isolated
    _create_alice()
    session = _login("alice", "StrongPass123").json()

    resp = client.post("/auth/forgot-password", json={"identifier": "alice"})
    assert resp.status_code == 200
    assert "重置邮件已发送" in resp.json()["message"]

    mail = mailer.last_to("alice@example.com")
    assert mail is not None and "重置密码" in mail["subject"]
    token = _token_from_mail(mail, "/reset-password")

    done = client.post("/auth/reset-password",
                       json={"token": token, "new_password": "FreshPass12345"})
    assert done.status_code == 200, done.text

    # 旧密码失效、新密码可登录
    assert _login("alice", "StrongPass123").status_code == 401
    assert _login("alice", "FreshPass12345").status_code == 200

    # 旧 access token 与旧 refresh token 都因 token_version+1 失效
    assert client.get("/auth/me", headers=_auth(session["access_token"])).status_code == 401
    assert client.post("/auth/refresh", json={
        "refresh_token": session["refresh_token"]}).status_code == 401

    # 重置 token 一次性
    again = client.post("/auth/reset-password",
                        json={"token": token, "new_password": "AnotherPass1234"})
    assert again.status_code == 400


def test_forgot_password_accepts_email_and_hides_account_existence(_isolated):
    mailer = _isolated
    _create_alice("alice@example.com")

    by_email = client.post("/auth/forgot-password",
                           json={"identifier": "ALICE@example.com"})
    assert by_email.status_code == 200
    assert mailer.last_to("alice@example.com") is not None

    count_after_known = len(mailer.outbox)
    unknown = client.post("/auth/forgot-password", json={"identifier": "nobody"})
    no_email = client.post("/auth/forgot-password", json={"identifier": "admin"})
    assert unknown.status_code == 200 and no_email.status_code == 200
    assert unknown.json() == no_email.json() == by_email.json()
    assert len(mailer.outbox) == count_after_known   # 未发送任何邮件


def test_reset_token_weak_password_does_not_burn_token(_isolated):
    mailer = _isolated
    _create_alice()
    client.post("/auth/forgot-password", json={"identifier": "alice"})
    token = _token_from_mail(mailer.last_to("alice@example.com"), "/reset-password")

    weak = client.post("/auth/reset-password",
                       json={"token": token, "new_password": "alice1234"})
    assert weak.status_code == 400                     # 口令包含用户名，被策略拦下

    ok = client.post("/auth/reset-password",
                     json={"token": token, "new_password": "FreshPass12345"})
    assert ok.status_code == 200                       # 链接未被烧掉，可用合法口令完成


def test_reset_token_expired_and_purpose_mismatch(_isolated, monkeypatch):
    mailer = _isolated
    _create_alice()
    monkeypatch.setattr(settings, "EMAIL_TOKEN_TTL_SECONDS", -1)
    client.post("/auth/forgot-password", json={"identifier": "alice"})
    token = _token_from_mail(mailer.last_to("alice@example.com"), "/reset-password")
    assert client.post("/auth/reset-password", json={
        "token": token, "new_password": "FreshPass12345"}).status_code == 400

    # 用途不匹配：邮箱验证 token 拿来重置密码必须失败
    wrong_purpose = issue_email_token(PURPOSE_EMAIL_VERIFY, "alice",
                                      "alice@example.com", 0)
    assert client.post("/auth/reset-password", json={
        "token": wrong_purpose, "new_password": "FreshPass12345"}).status_code == 400


def test_reset_token_stale_after_password_change(_isolated):
    mailer = _isolated
    _create_alice()
    client.post("/auth/forgot-password", json={"identifier": "alice"})
    stale = _token_from_mail(mailer.last_to("alice@example.com"), "/reset-password")

    # 期间用户自己登录改密：token_version 变化，旧重置链接应作废
    token = _login("alice", "StrongPass123").json()["access_token"]
    changed = client.post("/auth/change-password",
                          json={"old_password": "StrongPass123",
                                "new_password": "ChangedPass1234"},
                          headers=_auth(token))
    assert changed.status_code == 200
    resp = client.post("/auth/reset-password",
                       json={"token": stale, "new_password": "FreshPass12345"})
    assert resp.status_code == 400
    assert _login("alice", "ChangedPass1234").status_code == 200


def test_forgot_password_disabled_returns_404(monkeypatch):
    monkeypatch.setattr(settings, "PASSWORD_RESET_ENABLED", False)
    assert client.post("/auth/forgot-password",
                       json={"identifier": "admin"}).status_code == 404
    assert client.post("/auth/reset-password",
                       json={"token": "x", "new_password": "FreshPass12345"}).status_code == 404


def test_forgot_password_rate_limited_but_response_generic(_isolated, monkeypatch):
    mailer = _isolated
    monkeypatch.setattr(settings, "EMAIL_MAX_ATTEMPTS", 2)
    _reset_email_limiter()
    _create_alice()

    responses = [client.post("/auth/forgot-password", json={"identifier": "alice"})
                 for _ in range(3)]
    assert all(r.status_code == 200 for r in responses)
    assert len(responses[0].json()) == 2 and "message" in responses[0].json()
    assert len(mailer.outbox) == 2   # 第 3 次被限流，不再发信


def test_mailer_failure_does_not_break_forgot_password(_isolated):
    set_mailer(BrokenMailer())
    _create_alice()
    resp = client.post("/auth/forgot-password", json={"identifier": "alice"})
    assert resp.status_code == 200
    assert "message" in resp.json()


# ===== 邮箱绑定与验证 =====
def test_update_email_requires_password_and_is_unique(_isolated):
    mailer = _isolated
    _create_alice("alice@example.com")
    get_user_service().create_user("bob", "StrongPass456", tenant_id="default",
                                   email="bob@example.com")
    token = _login("alice", "StrongPass123").json()["access_token"]
    headers = _auth(token)

    assert client.post("/auth/email", json={
        "email": "new@example.com", "password": "WrongPass123"}, headers=headers).status_code == 400
    assert client.post("/auth/email", json={
        "email": "bob@example.com", "password": "StrongPass123"},
        headers=headers).status_code == 400
    assert client.post("/auth/email", json={
        "email": "not-an-email", "password": "StrongPass123"},
        headers=headers).status_code == 400

    ok = client.post("/auth/email", json={
        "email": "Alice.New@Example.com", "password": "StrongPass123"}, headers=headers)
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["email"] == "alice.new@example.com"
    assert body["email_verified"] is False
    assert body["verification_sent"] is True
    assert mailer.last_to("alice.new@example.com") is not None

    me = client.get("/auth/me", headers=headers).json()
    assert me["email"] == "alice.new@example.com" and me["email_verified"] is False


def test_email_verification_flow_one_time_and_stale(_isolated):
    mailer = _isolated
    _create_alice("alice@example.com")
    token = _login("alice", "StrongPass123").json()["access_token"]
    headers = _auth(token)

    req = client.post("/auth/email/verify-request", headers=headers)
    assert req.status_code == 200 and req.json()["verification_sent"] is True
    mail = mailer.last_to("alice@example.com")
    assert mail is not None and "验证邮箱" in mail["subject"]
    verify_token = _token_from_mail(mail, "/verify-email")

    ok = client.post("/auth/email/verify", json={"token": verify_token})
    assert ok.status_code == 200 and ok.json()["email_verified"] is True
    assert client.get("/auth/me", headers=headers).json()["email_verified"] is True

    # 一次性
    assert client.post("/auth/email/verify", json={"token": verify_token}).status_code == 400
    # 已验证后不再重复发信
    again = client.post("/auth/email/verify-request", headers=headers)
    assert again.status_code == 200 and again.json()["verification_sent"] is False

    # 改邮箱后旧验证链接作废（签发后邮箱变更）
    get_user_service().set_email("alice", "second@example.com", "StrongPass123")
    client.post("/auth/email/verify-request", headers=headers)
    stale_token = _token_from_mail(mailer.last_to("second@example.com"), "/verify-email")
    get_user_service().set_email("alice", "third@example.com", "StrongPass123")
    stale = client.post("/auth/email/verify", json={"token": stale_token})
    assert stale.status_code == 400
    assert client.get("/auth/me", headers=headers).json()["email_verified"] is False


def test_external_sso_account_cannot_set_email(monkeypatch):
    monkeypatch.setattr(settings, "PASSWORD_HASH_ITERATIONS", 1000)
    user = get_user_service().get_or_create_sso_user(
        auth_source="oidc", subject="sub-1", username="sso_user",
        email="sso@example.com")
    token = issue_token(user.tenant_id, role=user.role, username=user.username,
                        token_version=user.token_version)
    resp = client.post("/auth/email", json={"email": "x@example.com", "password": "x"},
                       headers=_auth(token))
    assert resp.status_code == 400
    assert "IdP" in resp.json()["detail"]


def test_auth_options_exposes_login_capabilities(monkeypatch):
    monkeypatch.setattr(settings, "OIDC_ENABLED", False)
    monkeypatch.setattr(settings, "PASSWORD_RESET_ENABLED", True)
    data = client.get("/auth/options").json()
    assert data == {"sso_enabled": False,
                    "sso_provider": settings.OIDC_PROVIDER_NAME,
                    "password_reset_enabled": True}


# ===== 配置自检 =====
def test_validate_runtime_blocks_console_mailer_in_prod():
    base = dict(TIER="local-prod", PARSER_BACKEND="docling", EMBEDDING_BACKEND="local",
                VECTORSTORE_BACKEND="chroma", RERANK_BACKEND="local", LLM_BACKEND="api",
                LLM_API_KEY="sk-test", JWT_SECRET="a-real-secret",
                PASSWORD_RESET_ENABLED=True, EMAIL_BACKEND="console")
    problems = validate_runtime(Settings(**base))
    assert any("EMAIL_BACKEND=console" in p for p in problems)

    disabled = validate_runtime(Settings(**{**base, "PASSWORD_RESET_ENABLED": False}))
    assert not any("EMAIL_BACKEND=console" in p for p in disabled)

    no_host = validate_runtime(Settings(**{**base, "EMAIL_BACKEND": "smtp"}))
    assert any("SMTP_HOST" in p for p in no_host)

    smtp_ok = validate_runtime(Settings(**{**base, "EMAIL_BACKEND": "smtp",
                                           "SMTP_HOST": "smtp.example.com"}))
    assert not any("EMAIL_BACKEND" in p or "SMTP_HOST" in p for p in smtp_ok)
