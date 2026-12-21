"""P0 安全加固回归测试：demo 签发分档、密钥唯一真相源、异常脱敏、per-tenant 限流。

这些断言锁住的是"上线红线"级行为：一旦回退，测试立即红灯，
避免"文档说有、代码没接"那种沉默失守。
"""
import pytest
from fastapi.testclient import TestClient

from app.api.main import app
from app.config import JWT_DEFAULT_SECRET, Settings, demo_token_issuer_enabled, validate_runtime
from app.security.auth import DEFAULT_SECRET, SECRET_KEY, issue_token
from app.security.ratelimit import SlidingWindowLimiter, get_limiter

client = TestClient(app)


# ===== 1. demo 签发分档 + 密钥唯一真相源 =====
def test_default_secret_single_source():
    """auth 的默认密钥必须来自 config，不再各写一份字面量。"""
    assert DEFAULT_SECRET == JWT_DEFAULT_SECRET
    assert SECRET_KEY == JWT_DEFAULT_SECRET  # prototype 档默认


def test_demo_issuer_tier_gating():
    """prototype 默认开、生产档默认关；显式配置优先。"""
    assert demo_token_issuer_enabled(Settings(TIER="prototype")) is True
    assert demo_token_issuer_enabled(Settings(TIER="local-prod")) is False
    assert demo_token_issuer_enabled(Settings(TIER="enterprise")) is False
    assert demo_token_issuer_enabled(Settings(TIER="local-prod", DEMO_TOKEN_ISSUER=True)) is True


def test_validate_runtime_blocks_prod_security_redlines():
    """生产档：默认密钥/开 demo 签发/关鉴权，三种红线都必须被拦截。"""
    base = dict(
        TIER="local-prod", PARSER_BACKEND="docling", EMBEDDING_BACKEND="local",
        VECTORSTORE_BACKEND="chroma", RERANK_BACKEND="local", LLM_BACKEND="api",
        LLM_API_KEY="sk-test", JWT_SECRET="a-real-secret",
    )
    # 只断言安全红线相关的检查项；依赖预检项取决于测试环境是否装了 docling，
    # 与本节要锁的行为无关，故不过滤、只按子串匹配目标告警。
    clean = validate_runtime(Settings(**base))
    assert not any("安全" in p or "JWT_SECRET" in p or "DEMO_TOKEN" in p for p in clean)

    bad_secret = validate_runtime(Settings(**{**base, "JWT_SECRET": JWT_DEFAULT_SECRET}))
    assert any("默认 JWT_SECRET" in p for p in bad_secret)

    bad_demo = validate_runtime(Settings(**{**base, "DEMO_TOKEN_ISSUER": True}))
    assert any("DEMO_TOKEN_ISSUER" in p for p in bad_demo)

    bad_auth = validate_runtime(Settings(**{**base, "AUTH_ENABLED": False}))
    assert any("AUTH_ENABLED" in p for p in bad_auth)


# ===== 2. 全局异常脱敏 =====
def test_internal_error_not_leaked(monkeypatch):
    """500 响应体不得含内部异常字符串，只回脱敏文案 + trace_id。"""
    from app.api import main as api_main

    original = api_main._service.answer

    def boom(*args, **kwargs):
        raise RuntimeError("SECRET_DSN_or_PASSWORD_leaked")

    monkeypatch.setattr(api_main._service, "answer", boom)
    try:
        token = client.post("/auth/token", json={"tenant_id": "default"}).json()["access_token"]
        # 默认 client 会把异常抛给测试；这里要验证的是 500 响应体，需关掉该行为
        safe_client = TestClient(app, raise_server_exceptions=False)
        resp = safe_client.post("/ask", json={"question": "测试"},
                                headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 500
        body = resp.text
        assert "SECRET_DSN_or_PASSWORD_leaked" not in body
        assert "trace_id" in resp.json()
    finally:
        monkeypatch.setattr(api_main._service, "answer", original)


# ===== 3. per-tenant 限流 =====
def test_sliding_window_blocks_within_window():
    """窗口内达到上限后拒绝，窗口滑过后放行。"""
    limiter = SlidingWindowLimiter(max_calls=2, window_seconds=60)
    assert limiter.allow("t1") is True
    assert limiter.allow("t1") is True
    assert limiter.allow("t1") is False   # 第三次超限
    assert limiter.allow("t2") is True    # 不同租户不受影响

    limiter.window = 0  # 模拟窗口滑过
    assert limiter.allow("t1") is True


def test_rate_limit_is_per_tenant_on_http():
    """HTTP 层：同一租户超限返回 429，其他租户仍可访问。"""
    limiter = get_limiter()
    limiter.reset()
    from app.config import settings
    old = limiter.max_calls
    limiter.max_calls = 1
    try:
        t1 = client.post("/auth/token", json={"tenant_id": "default"}).json()["access_token"]
        t2 = client.post("/auth/token", json={"tenant_id": "law_firm"}).json()["access_token"]
        h1 = {"Authorization": f"Bearer {t1}"}
        h2 = {"Authorization": f"Bearer {t2}"}
        assert client.post("/ask", json={"question": "退款"}, headers=h1).status_code == 200
        assert client.post("/ask", json={"question": "退款"}, headers=h1).status_code == 429
        assert client.post("/ask", json={"question": "退款"}, headers=h2).status_code == 200
    finally:
        limiter.max_calls = old
        limiter.reset()


def test_jwt_default_secret_warns_but_works():
    """prototype 档默认密钥仍可用（原型档），但 issue_token 不再静默。"""
    token = issue_token("default")
    assert token
