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
    monkeypatch.setattr(settings, "INGEST_TASK_STORE_BACKEND", "memory")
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


class _FakePGCursor:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql):
        assert "SELECT 1" in sql


class _FakePGConn:
    def cursor(self):
        return _FakePGCursor()

    def close(self):
        pass


def _install_fake_psycopg2(monkeypatch, connect_fn):
    import sys
    import types
    fake_mod = types.ModuleType("psycopg2")
    fake_mod.connect = connect_fn
    monkeypatch.setitem(sys.modules, "psycopg2", fake_mod)


def test_postgres_probe_uses_documents_dsn_for_document_store(monkeypatch):
    """只启用 DOCUMENT_STORE_BACKEND=pg 时必须探 DOCUMENTS_PG_DSN。

    修复前固定探 PG_DSN，compose 里只注入 DOCUMENTS_PG_DSN（指向 postgres 容器）
    时会连 127.0.0.1 失败，/health/ready 永久 503。
    """
    from app.config import settings
    monkeypatch.setattr(settings, "TENANT_STORE_BACKEND", "memory")
    monkeypatch.setattr(settings, "DOCUMENT_STORE_BACKEND", "pg")
    monkeypatch.setattr(settings, "PG_DSN", "postgresql://tenant:pw@127.0.0.1:5432/tenant_db")
    monkeypatch.setattr(
        settings, "DOCUMENTS_PG_DSN", "postgresql://doc:pw@postgres:5432/enterprise_kb")

    seen = []

    def connect(dsn, **kwargs):
        seen.append(dsn)
        if dsn != settings.DOCUMENTS_PG_DSN:
            raise RuntimeError("must not probe tenant DSN when only document store is pg")
        return _FakePGConn()

    _install_fake_psycopg2(monkeypatch, connect)
    assert healthcheck.check_postgres() == (True, "")
    assert seen == [settings.DOCUMENTS_PG_DSN]


def test_postgres_probe_checks_both_dsns_and_redacts_credentials(monkeypatch):
    """租户库与文档库同时启用时分别探测；失败项带目标名与脱敏主机信息。"""
    from app.config import settings
    monkeypatch.setattr(settings, "TENANT_STORE_BACKEND", "pg")
    monkeypatch.setattr(settings, "DOCUMENT_STORE_BACKEND", "pg")
    monkeypatch.setattr(settings, "PG_DSN", "postgresql://u:pw-tenant@tenant-db:5432/tenants")
    monkeypatch.setattr(
        settings, "DOCUMENTS_PG_DSN", "postgresql://u:secret-docs@docs-db:5433/docs")
    monkeypatch.setattr(settings, "SESSION_STORE_BACKEND", "memory")
    monkeypatch.setattr(settings, "RATE_LIMIT_BACKEND", "memory")
    monkeypatch.setattr(settings, "INGEST_TASK_STORE_BACKEND", "memory")
    monkeypatch.setattr(settings, "RETRIEVAL_CACHE_ENABLED", False)
    monkeypatch.setattr(settings, "VECTORSTORE_BACKEND", "memory")

    seen = []

    def connect(dsn, **kwargs):
        seen.append(dsn)
        if dsn == settings.DOCUMENTS_PG_DSN:
            raise RuntimeError("connection refused")
        return _FakePGConn()

    _install_fake_psycopg2(monkeypatch, connect)

    ok, err = healthcheck.check_postgres()
    assert ok is False
    assert seen == [settings.PG_DSN, settings.DOCUMENTS_PG_DSN]
    assert "postgres.documents" in err
    assert "docs-db:5433/docs" in err
    assert "secret-docs" not in err  # 错误摘要不泄露密码

    ready, checks = healthcheck.check_readiness()
    assert ready is False
    by_component = {c["component"]: c for c in checks}
    assert by_component["postgres.tenants"]["ok"] is True
    assert by_component["postgres.documents"]["ok"] is False
    assert by_component["postgres.documents"]["error"]


def test_ingest_task_store_redis_activates_redis_probe(monkeypatch):
    """启用 Redis TaskStore 时 readiness 必须探 Redis；其它后端仍为 memory。"""
    import sys
    import types
    from app.config import settings

    monkeypatch.setattr(settings, "SESSION_STORE_BACKEND", "memory")
    monkeypatch.setattr(settings, "RATE_LIMIT_BACKEND", "memory")
    monkeypatch.setattr(settings, "RETRIEVAL_CACHE_ENABLED", False)
    monkeypatch.setattr(settings, "INGEST_TASK_STORE_BACKEND", "redis")
    pings = []

    class _Client:
        def ping(self):
            pings.append(True)
            return True

        def close(self):
            pass

    fake_mod = types.ModuleType("redis")
    fake_mod.Redis = types.SimpleNamespace(from_url=lambda *a, **k: _Client())
    monkeypatch.setitem(sys.modules, "redis", fake_mod)

    assert healthcheck.check_redis() == (True, "")
    assert pings == [True]
