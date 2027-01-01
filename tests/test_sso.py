"""企业 SSO（OIDC）测试：签名 state / PKCE、RS256 验签、本地 Fake IdP 全流程。

Fake IdP 是起在 127.0.0.1 随机端口的 http.server：提供 discovery / jwks / token，
用测试内嵌的 RSA 私钥签发 id_token；token 端点会真实校验 PKCE code_verifier。
这样走的是与生产一致的网络交互，而不是 mock 掉 OIDC 客户端。
"""
import base64
import hashlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from app.api.main import app
from app.config import Settings, settings, validate_runtime
from app.security.oidc import (
    OIDCStateError,
    _reset_oidc_cache,
    _reset_sso_ticket_store,
    create_sso_state,
    pkce_challenge,
    rsa_verify_sha256,
    safe_next_path,
    username_from_claims,
    verify_sso_state,
)
from app.security.ratelimit import _reset_login_limiter
from app.security.users import _reset_user_service, get_user_service

client = TestClient(app)

# 仅用于测试的 2048 位 RSA 密钥（同一对密钥在测试内签发与验签，不可用于任何真实环境）
RSA_N = int(
    "baada006da3a06121db4cc745d311201792582bd5f09e138ebf216786d2aa147"
    "72191558eed64bc52309be01d5b0565b7d1b5a200fa0bc136cc03510de51904a"
    "247421bbffa64f677d80fa6d5a0b317d62f6d878ff66f5dce450d8a38b63858d"
    "0ace2b5352de70bcc165db9d930c245fcfeb9c7613e9e4026fbba3b546e3bca2"
    "dba6fb8ea91ad2562388dff0d279873f2a735734905b8ad75757f3c3524c2fd0"
    "a5660126599604211c77af5a9e7ea97c736c6e440243ff65326e9a91e6422bb0"
    "1c1591c9be6e1aefb42dd4e32f22aa0f34c5ffd6acaea580e018d7c6fd56823e"
    "3270508216712111a22226a8c153e7f9f5de9c1912880fce04d18f1815f0a617", 16)
RSA_E = 65537
RSA_D = int(
    "3de8cfee05d88163e7ab2ab51aa4e7f24a21990ac1a68ea56886785246ee00df"
    "a764cf3217bf4510a36e9b2f939530069666884ca2b22d3d89eef28a5e1891b0"
    "2d07c09a4f0df23e819e512f0bd2337f005f99ea02d5bc0b1e42fb9dbd5feb8e"
    "1b7bc55d945985eceb7ca2c94ed793869cf76803b6d5f612a2c88961d8993559"
    "023ac009038f00e2010b89d2eb1fb77655e6c0bd7e8416fadb6747548ec5eb3b"
    "4a6b2e9b74041b397ddc3e4c34008fc5ee641551e9664372c26680c6505b5f3f"
    "4937b214184674c8290b51406cec22b0a751c0472a194713734cb5c577a00360"
    "2f3a308842d07bf0923bad036af84b18ca3b02c345a781305b76aab124e3a845", 16)


def b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def rsa_sign(n: int, d: int, signing_input: bytes) -> bytes:
    k = (n.bit_length() + 7) // 8
    digest = hashlib.sha256(signing_input).digest()
    digest_info = bytes.fromhex("3031300d060960864801650304020105000420") + digest
    em = b"\x00\x01" + b"\xff" * (k - 3 - len(digest_info)) + b"\x00" + digest_info
    return pow(int.from_bytes(em, "big"), d, n).to_bytes(k, "big")


def make_id_token(claims: dict, *, n: int = RSA_N, d: int = RSA_D,
                  kid: str = "test-key", alg: str = "RS256") -> str:
    header = {"alg": alg, "typ": "JWT", "kid": kid}
    h = b64u(json.dumps(header, separators=(",", ":")).encode())
    p = b64u(json.dumps(claims, separators=(",", ":")).encode())
    sig = rsa_sign(n, d, f"{h}.{p}".encode("ascii"))
    return f"{h}.{p}.{b64u(sig)}"


class FakeOIDC:
    """最小可用 IdP：discovery + jwks + token（校验 PKCE），用 RSA 私钥签 id_token。"""

    def __init__(self):
        self.client_id = "kb-client"
        self.client_secret = "kb-secret"
        self.sub = "sub-alice"
        self.username = "alice"
        self.email = "alice@example.com"
        self.overrides: dict = {}
        self.signing_n = RSA_N
        self.signing_d = RSA_D
        self.kid = "test-key"
        self.authorize_query: dict = {}
        self.token_requests: list[dict] = []
        self.base_url = ""
        self._server = None
        self._thread = None

    def start(self) -> "FakeOIDC":
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # 测试输出保持安静
                pass

            def _send(self, code: int, payload: dict):
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                base = fake.base_url
                if self.path == "/.well-known/openid-configuration":
                    self._send(200, {
                        "issuer": base,
                        "authorization_endpoint": f"{base}/authorize",
                        "token_endpoint": f"{base}/token",
                        "jwks_uri": f"{base}/jwks",
                    })
                elif self.path == "/jwks":
                    n_bytes = fake.signing_n.to_bytes((fake.signing_n.bit_length() + 7) // 8, "big")
                    self._send(200, {"keys": [{
                        "kty": "RSA", "use": "sig", "kid": fake.kid, "alg": "RS256",
                        "n": b64u(n_bytes), "e": b64u(RSA_E.to_bytes(3, "big")),
                    }]})
                else:
                    self._send(404, {"error": "not_found"})

            def do_POST(self):
                if self.path != "/token":
                    self._send(404, {"error": "not_found"})
                    return
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8")
                form = {k: v[0] for k, v in parse_qs(raw).items()}
                fake.token_requests.append(form)
                # 真实校验 PKCE：code_verifier 的 S256 challenge 必须等于授权请求里的值
                challenge = fake.authorize_query.get("code_challenge", "")
                if form.get("code") != "good-code" or pkce_challenge(
                        form.get("code_verifier", "")) != challenge:
                    self._send(400, {"error": "invalid_grant"})
                    return
                now = int(time.time())
                claims = {
                    "iss": fake.base_url,
                    "aud": fake.client_id,
                    "sub": fake.sub,
                    "preferred_username": fake.username,
                    "email": fake.email,
                    "nonce": fake.authorize_query.get("nonce", ""),
                    "iat": now,
                    "exp": now + 300,
                }
                claims.update(fake.overrides)
                id_token = make_id_token(claims, n=fake.signing_n, d=fake.signing_d, kid=fake.kid)
                self._send(200, {
                    "access_token": "fake-access-token",
                    "token_type": "Bearer",
                    "id_token": id_token,
                })

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}"
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2)


@pytest.fixture
def fake_oidc(monkeypatch):
    _reset_oidc_cache()
    _reset_sso_ticket_store()
    _reset_user_service()
    _reset_login_limiter()
    fake = FakeOIDC().start()
    monkeypatch.setattr(settings, "PASSWORD_HASH_ITERATIONS", 1000)
    monkeypatch.setattr(settings, "OIDC_ENABLED", True)
    monkeypatch.setattr(settings, "OIDC_ISSUER", fake.base_url)
    monkeypatch.setattr(settings, "OIDC_CLIENT_ID", fake.client_id)
    monkeypatch.setattr(settings, "OIDC_CLIENT_SECRET", fake.client_secret)
    monkeypatch.setattr(settings, "OIDC_REDIRECT_URI", "http://testserver/auth/sso/callback")
    monkeypatch.setattr(settings, "OIDC_SCOPES", "openid profile email")
    monkeypatch.setattr(settings, "OIDC_AUTO_PROVISION", True)
    monkeypatch.setattr(settings, "OIDC_DEFAULT_TENANT", "default")
    monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "http://frontend.test")
    yield fake
    fake.stop()
    _reset_oidc_cache()
    _reset_sso_ticket_store()
    _reset_user_service()
    _reset_login_limiter()


def _begin_sso(fake: FakeOIDC, next_path: str = "/documents") -> dict:
    resp = client.get("/auth/sso/login", params={"next": next_path}, follow_redirects=False)
    assert resp.status_code == 302, resp.text
    location = resp.headers["location"]
    assert location.startswith(fake.base_url + "/authorize"), location
    query = {k: v[0] for k, v in parse_qs(urlparse(location).query).items()}
    fake.authorize_query = query
    return query


def _callback(fake: FakeOIDC, state: str, code: str = "good-code"):
    return client.get("/auth/sso/callback", params={"code": code, "state": state},
                      follow_redirects=False)


# ===== 纯函数单元测试 =====
def test_state_signature_expiry_and_safe_next():
    state, payload = create_sso_state("/docs?x=1")
    verified = verify_sso_state(state)
    assert verified["next"] == "/docs?x=1"
    assert verified["nonce"] == payload["nonce"]

    raw, sig = state.split(".")
    tampered = f"{raw}.{sig[1]}{sig[0]}{sig[2:]}"
    with pytest.raises(OIDCStateError, match="签名"):
        verify_sso_state(tampered)
    with pytest.raises(OIDCStateError):
        verify_sso_state("not-a-state")

    expired, _ = create_sso_state("/chat", ttl=-1)
    with pytest.raises(OIDCStateError, match="过期"):
        verify_sso_state(expired)

    assert safe_next_path("//evil.com") == "/chat"
    assert safe_next_path("https://evil.com") == "/chat"
    assert safe_next_path("/\\evil") == "/chat"
    assert safe_next_path("/documents?tab=1") == "/documents?tab=1"


def test_rsa_verify_direct():
    message = b"eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0"
    signature = rsa_sign(RSA_N, RSA_D, message)
    assert rsa_verify_sha256(RSA_N, RSA_E, message, signature) is True
    assert rsa_verify_sha256(RSA_N, RSA_E, message + b"x", signature) is False
    flipped = signature[:-1] + bytes([signature[-1] ^ 1])
    assert rsa_verify_sha256(RSA_N, RSA_E, message, flipped) is False
    assert rsa_verify_sha256(RSA_N, RSA_E, message, signature[:-1]) is False


def test_username_from_claims():
    assert username_from_claims({"sub": "s", "preferred_username": "John.Doe"}) == "john.doe"
    assert username_from_claims({"sub": "s", "email": "Alice@Example.com"}) == "alice"
    fallback = username_from_claims({"sub": "s", "preferred_username": "ab"})
    assert fallback.startswith("u-") and len(fallback) <= 32
    assert username_from_claims({"sub": "weird/sub id"}) == "weird-sub-id"
    fallback_sub = username_from_claims({"sub": "!!!"})
    assert fallback_sub.startswith("u-")


def test_sso_config_and_disabled_endpoints(monkeypatch):
    monkeypatch.setattr(settings, "OIDC_ENABLED", False)
    cfg = client.get("/auth/sso/config")
    assert cfg.status_code == 200
    assert cfg.json() == {"enabled": False, "provider": settings.OIDC_PROVIDER_NAME}
    assert client.get("/auth/sso/login", follow_redirects=False).status_code == 404
    assert client.get("/auth/sso/callback", params={"code": "x", "state": "y"}).status_code == 404
    assert client.post("/auth/sso/exchange", json={"ticket": "x"}).status_code == 400


def test_validate_runtime_flags_incomplete_oidc_config():
    problems = validate_runtime(Settings(OIDC_ENABLED=True))
    assert any("OIDC_ISSUER" in p for p in problems)
    assert any("OIDC_CLIENT_ID" in p for p in problems)


# ===== Fake IdP 全流程 =====
def test_sso_full_flow_and_one_time_ticket(fake_oidc):
    q = _begin_sso(fake_oidc)
    assert q["response_type"] == "code"
    assert q["client_id"] == fake_oidc.client_id
    assert q["redirect_uri"] == "http://testserver/auth/sso/callback"
    assert q["scope"] == "openid profile email"
    assert q["code_challenge_method"] == "S256" and q["code_challenge"]
    assert q["state"] and q["nonce"]

    cb = _callback(fake_oidc, q["state"])
    assert cb.status_code == 302, cb.text
    location = cb.headers["location"]
    assert location.startswith("http://frontend.test/sso/callback?ticket="), location
    ticket = parse_qs(urlparse(location).query)["ticket"][0]
    assert "access_token" not in location  # token 不出现在 URL，只给一次性 ticket

    # token 端点收到授权码 + PKCE verifier + 客户端凭证
    token_req = fake_oidc.token_requests[-1]
    assert token_req["grant_type"] == "authorization_code"
    assert token_req["client_id"] == fake_oidc.client_id
    assert token_req["client_secret"] == fake_oidc.client_secret
    assert token_req["code_verifier"]

    ex = client.post("/auth/sso/exchange", json={"ticket": ticket})
    assert ex.status_code == 200, ex.text
    body = ex.json()
    assert body["username"] == "alice"
    assert body["tenant_id"] == "default"
    assert body["role"] == "user"
    assert body["next"] == "/documents"
    me = client.get("/auth/me", headers={"Authorization": f"Bearer {body['access_token']}"})
    assert me.status_code == 200
    assert me.json()["username"] == "alice"
    assert me.json()["auth_source"] == "oidc"

    # ticket 只能用一次
    assert client.post("/auth/sso/exchange", json={"ticket": ticket}).status_code == 400

    # SSO 账号没有本地密码
    assert client.post("/auth/login", json={
        "username": "alice", "password": "anything123"}).status_code == 401

    # 同一 sub 再次登录、显示名改变 → 仍映射到同一账号，不重复建号，email 跟随 IdP 刷新
    fake_oidc.username = "alice-renamed"
    fake_oidc.email = "alice2@example.com"
    q2 = _begin_sso(fake_oidc)
    cb2 = _callback(fake_oidc, q2["state"])
    ticket2 = parse_qs(urlparse(cb2.headers["location"]).query)["ticket"][0]
    body2 = client.post("/auth/sso/exchange", json={"ticket": ticket2}).json()
    assert body2["username"] == "alice"
    oidc_users = [u for u in get_user_service().list_users() if u.auth_source == "oidc"]
    assert len(oidc_users) == 1
    assert oidc_users[0].email == "alice2@example.com"


def test_sso_callback_rejects_bad_state(fake_oidc):
    r = client.get("/auth/sso/callback", params={"code": "good-code", "state": "tampered.state"},
                   follow_redirects=False)
    assert r.status_code == 302 and "sso_error=invalid_state" in r.headers["location"]

    q = _begin_sso(fake_oidc)
    raw, sig = q["state"].split(".")
    bad_state = f"{raw}.{sig[::-1]}"
    r2 = _callback(fake_oidc, bad_state)
    assert "sso_error=invalid_state" in r2.headers["location"]


def test_sso_callback_provider_error_and_missing_code(fake_oidc):
    r = client.get("/auth/sso/callback", params={"error": "access_denied"},
                   follow_redirects=False)
    assert r.status_code == 302 and "sso_error=provider_denied" in r.headers["location"]

    q = _begin_sso(fake_oidc)
    r2 = client.get("/auth/sso/callback", params={"state": q["state"]}, follow_redirects=False)
    assert "sso_error=missing_code" in r2.headers["location"]


def test_sso_rejects_invalid_id_token(fake_oidc):
    # nonce 不匹配
    fake_oidc.overrides = {"nonce": "not-the-nonce"}
    q = _begin_sso(fake_oidc)
    assert "sso_error=token_failed" in _callback(fake_oidc, q["state"]).headers["location"]

    # aud 不匹配
    fake_oidc.overrides = {"aud": "another-client"}
    q = _begin_sso(fake_oidc)
    assert "sso_error=token_failed" in _callback(fake_oidc, q["state"]).headers["location"]

    # 签名用的是另一对密钥（JWKS 里的公钥验不过）
    fake_oidc.overrides = {}
    fake_oidc.signing_d = RSA_D ^ 0xFF
    q = _begin_sso(fake_oidc)
    assert "sso_error=token_failed" in _callback(fake_oidc, q["state"]).headers["location"]
    assert get_user_service().get("alice") is None


def test_sso_does_not_take_over_local_account(fake_oidc):
    get_user_service().create_user("alice", "StrongPass123", tenant_id="default")
    q = _begin_sso(fake_oidc)
    r = _callback(fake_oidc, q["state"])
    assert r.status_code == 302
    assert "sso_error=account_conflict" in r.headers["location"]
    user = get_user_service().get("alice")
    assert user.auth_source == "local"
    # 本地密码登录不受影响
    assert client.post("/auth/login", json={
        "username": "alice", "password": "StrongPass123"}).status_code == 200


def test_sso_auto_provision_disabled(fake_oidc, monkeypatch):
    monkeypatch.setattr(settings, "OIDC_AUTO_PROVISION", False)
    q = _begin_sso(fake_oidc)
    r = _callback(fake_oidc, q["state"])
    assert "sso_error=account_conflict" in r.headers["location"]
    assert get_user_service().get("alice") is None


def test_sso_disabled_account_rejected(fake_oidc):
    q = _begin_sso(fake_oidc)
    _callback(fake_oidc, q["state"])
    assert get_user_service().get("alice") is not None
    get_user_service().update_user("alice", status="disabled")

    q2 = _begin_sso(fake_oidc)
    r = _callback(fake_oidc, q2["state"])
    assert "sso_error=account_disabled" in r.headers["location"]
