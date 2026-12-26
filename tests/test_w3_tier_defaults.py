"""W3 配置层测试：状态外置档位期望 + embedding 地址解耦。

不依赖 redis/chromadb 真包：只验证配置期望表与工厂的地址选择逻辑。
"""
import pytest


def test_prod_tiers_expect_redis_state_backends():
    """生产档启动自检要求会话/限流/建库任务状态走 redis（多副本共享）。"""
    from app.config import TIER_BACKEND_EXPECTATIONS

    for tier in ("local-prod", "enterprise"):
        exp = TIER_BACKEND_EXPECTATIONS[tier]
        assert exp["SESSION_STORE_BACKEND"] == "redis", tier
        assert exp["RATE_LIMIT_BACKEND"] == "redis", tier
        assert exp["INGEST_TASK_STORE_BACKEND"] == "redis", tier
    # prototype 档零依赖：不应强制 redis
    assert "SESSION_STORE_BACKEND" not in TIER_BACKEND_EXPECTATIONS["prototype"]


def test_validate_runtime_flags_wrong_state_backend():
    """生产档若把会话后端配成 memory，自检必须报档位不一致。"""
    from app.config import Settings, validate_runtime

    base = dict(
        TIER="local-prod", PARSER_BACKEND="docling", EMBEDDING_BACKEND="local",
        VECTORSTORE_BACKEND="chroma", RERANK_BACKEND="local", LLM_BACKEND="api",
        LLM_API_KEY="sk-test", JWT_SECRET="a-real-secret",
        SESSION_STORE_BACKEND="redis", RATE_LIMIT_BACKEND="redis",
        INGEST_TASK_STORE_BACKEND="redis",
    )
    problems = validate_runtime(Settings(**base))
    # 本机/CI 未装 redis 包会有"缺少依赖"提示，但不该有"档位不一致"
    assert not any("档位不一致: TIER=local-prod 期望 SESSION_STORE_BACKEND" in p
                   for p in problems)

    wrong = validate_runtime(Settings(**{**base, "SESSION_STORE_BACKEND": "memory"}))
    assert any("档位不一致: TIER=local-prod 期望 SESSION_STORE_BACKEND" in p
               for p in wrong)


def test_embedding_base_url_independent_from_llm(monkeypatch):
    """配置独立 embedding 端点时，工厂透传它；留空回退 LLM_BASE_URL。"""
    from app import factory
    from app.config import settings

    captured = {}

    class FakeEmbedder:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    import sys
    import types
    fake = types.ModuleType("app.retrieval.embedding_api")
    fake.ApiEmbedder = FakeEmbedder
    monkeypatch.setitem(sys.modules, "app.retrieval.embedding_api", fake)

    monkeypatch.setattr(settings, "EMBEDDING_BACKEND", "api")
    monkeypatch.setattr(settings, "EMBEDDING_BASE_URL", "http://embed-svc:8080/v1")
    monkeypatch.setattr(settings, "LLM_BASE_URL", "http://llm-svc:8080/v1")
    factory.get_embedder()
    assert captured["base_url"] == "http://embed-svc:8080/v1"

    monkeypatch.setattr(settings, "EMBEDDING_BASE_URL", "")
    factory.get_embedder()
    assert captured["base_url"] == "http://llm-svc:8080/v1"  # 回退兼容


def test_circuit_disabled_by_default():
    """熔断默认关闭——prototype 档与历史行为一致。"""
    from app.config import Settings
    assert Settings().LLM_CIRCUIT_ENABLED is False
