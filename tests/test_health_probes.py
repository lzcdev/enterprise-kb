"""W3 双探针测试：liveness 恒 ok、readiness 按依赖状态 200/503。

不依赖真 PG/Redis：直接 monkeypatch healthcheck 模块的探测函数，
验证 API 层对探测结果的正确响应（含 503 时摘流量的语义）。
"""
import pytest
from fastapi.testclient import TestClient

from app.api.main import app
from app.observability import healthcheck

client = TestClient(app)


def test_health_backward_compatible():
    """/health 原接口保留，返回 status=ok（verify_local 依赖）。"""
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


def test_liveness_always_ok():
    """进程存活即 200，即使下游全挂也不影响 liveness。"""
    resp = client.get("/health/live")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


def test_readiness_all_ok(monkeypatch):
    """所有依赖 ok 时返回 200 + 各组件明细。"""
    monkeypatch.setattr(healthcheck, "check_readiness", lambda: (
        True, [{"component": "redis", "ok": True, "error": ""}]))
    resp = client.get("/health/ready")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ready"
    assert resp.json()["checks"][0]["component"] == "redis"


def test_readiness_dep_down_returns_503(monkeypatch):
    """任一依赖挂了返回 503，且响应体带失败组件（运维可定位）。"""
    monkeypatch.setattr(healthcheck, "check_readiness", lambda: (
        False, [{"component": "redis", "ok": False, "error": "ConnectionError: refused"}]))
    resp = client.get("/health/ready")
    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "not_ready"
    assert body["checks"][0]["ok"] is False


def test_probe_skips_disabled_backends(monkeypatch):
    """未启用的后端不算失败——prototype 全内存档 readiness 必须为 ok。"""
    from app.config import settings
    monkeypatch.setattr(settings, "TENANT_STORE_BACKEND", "memory")
    monkeypatch.setattr(settings, "DOCUMENT_STORE_BACKEND", "json")
    monkeypatch.setattr(settings, "SESSION_STORE_BACKEND", "memory")
    monkeypatch.setattr(settings, "RATE_LIMIT_BACKEND", "memory")
    assert healthcheck.check_postgres() == (True, "")
    assert healthcheck.check_redis() == (True, "")


def test_probe_catches_downstream_error(monkeypatch):
    """下游探测抛异常时返回 (False, 错误摘要)，绝不让探针自己崩。"""
    import sys
    import types
    from app.config import settings

    monkeypatch.setattr(settings, "SESSION_STORE_BACKEND", "redis")
    monkeypatch.setattr(settings, "RATE_LIMIT_BACKEND", "memory")
    monkeypatch.setattr(settings, "RETRIEVAL_CACHE_ENABLED", False)
    # 注入假 redis 模块：ping 直接抛错，验证 _probe 吞异常并摘要。
    fake_mod = types.ModuleType("redis")

    class _Client:
        def __init__(self, *a, **k):
            pass

        def ping(self):
            raise RuntimeError("simulated redis down")

        def close(self):
            pass

    fake_mod.Redis = types.SimpleNamespace(from_url=lambda *a, **k: _Client())
    monkeypatch.setitem(sys.modules, "redis", fake_mod)

    ok, err = healthcheck.check_redis()
    assert ok is False
    assert "simulated redis down" in err
