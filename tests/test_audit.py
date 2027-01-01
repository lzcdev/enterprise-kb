"""安全审计日志测试：存储（memory / jsonl）、接口过滤查询、失败隔离与配置自检。"""
import json
import shutil
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.main import app
from app.config import Settings, settings, validate_runtime
from app.security import audit as audit_mod
from app.security.audit import (
    AuditRecord,
    JsonlAuditStore,
    MemoryAuditStore,
    _reset_audit_store,
    get_audit_store,
    record_audit,
)
from app.security.ratelimit import _reset_login_limiter
from app.security.refresh_tokens import _reset_refresh_tokens
from app.security.users import _reset_user_service

client = TestClient(app)


@pytest.fixture
def audit_dir():
    """独立临时目录（不用 pytest tmp_path：当前沙箱里其建根目录会 EEXIST）。"""
    path = Path(tempfile.mkdtemp(prefix="kb-audit-test-"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(settings, "PASSWORD_HASH_ITERATIONS", 1000)
    monkeypatch.setattr(settings, "AUDIT_LOG_BACKEND", "memory")
    _reset_user_service()
    _reset_login_limiter()
    _reset_refresh_tokens()
    _reset_audit_store()
    yield
    _reset_user_service()
    _reset_login_limiter()
    _reset_refresh_tokens()
    _reset_audit_store()


def _make(action: str, **kwargs) -> AuditRecord:
    return AuditRecord(ts=kwargs.pop("ts", 1.0), action=action, **kwargs)


def _login(username: str = "admin", password: str = "admin123"):
    return client.post("/auth/login", json={"username": username, "password": password})


# ===== 存储层 =====
def test_memory_store_filters_and_caps_size():
    store = MemoryAuditStore(max_records=3)
    for i in range(5):
        store.append(_make("login_success", actor=f"u{i}", target=f"u{i}",
                           tenant_id="t1" if i % 2 else "t2", ts=float(i)))

    # 有界：只留最近 3 条（u2/u3/u4），最新在前
    latest = store.query()
    assert [r.actor for r in latest] == ["u4", "u3", "u2"]

    assert [r.actor for r in store.query(tenant_id="t2")] == ["u4", "u2"]
    assert [r.actor for r in store.query(action="login_success", actor="u3")] == ["u3"]
    assert store.query(action="nope") == []
    assert [r.actor for r in store.query(limit=1, offset=1)] == ["u3"]
    assert [r.actor for r in store.query(outcome="failure")] == []


def test_jsonl_store_roundtrip_and_skips_corrupt_lines(audit_dir):
    path = audit_dir / "nested" / "audit.jsonl"
    store = JsonlAuditStore(path)
    store.append(_make("login_success", actor="admin", target="admin",
                       tenant_id="default", ip="1.2.3.4", detail={"role": "admin"}))
    store.append(_make("login_failed", actor="bob", target="bob", outcome="failure"))
    assert path.exists()

    # 追加一行损坏数据：查询时跳过，不影响其它记录
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("{not-json\n")

    rows = store.query()
    assert [r.action for r in rows] == ["login_failed", "login_success"]
    assert rows[1].detail == {"role": "admin"}
    assert rows[0].outcome == "failure"
    assert store.query(action="login_failed")[0].actor == "bob"


# ===== 接口与事件 =====
def test_login_events_are_recorded_and_queryable():
    _login("admin", "admin123")
    _login("admin", "wrong-password")

    admin_token = _login().json()["access_token"]

    resp = client.get("/audit/logs", params={"action": "login_success"},
                      headers={"Authorization": f"Bearer {admin_token}"})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["count"] >= 1
    assert all(row["action"] == "login_success" for row in data["logs"])
    assert data["logs"][0]["actor"] == "admin"
    assert data["logs"][0]["tenant_id"] == "default"

    failed = client.get("/audit/logs", params={"action": "login_failed", "outcome": "failure"},
                        headers={"Authorization": f"Bearer {admin_token}"}).json()
    assert failed["count"] >= 1
    assert failed["logs"][0]["target"] == "admin"

    limited = client.get("/audit/logs", params={"limit": 1},
                         headers={"Authorization": f"Bearer {admin_token}"}).json()
    assert limited["count"] == 1


def test_audit_logs_require_admin():
    token = _login("startup_user", "admin123").json()["access_token"]
    resp = client.get("/audit/logs", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 403
    assert client.get("/audit/logs").status_code == 401


def test_sensitive_values_never_enter_audit_detail():
    token = _login().json()["access_token"]
    client.post("/auth/change-password",
                json={"old_password": "admin123", "new_password": "BrandNewPass123"},
                headers={"Authorization": f"Bearer {token}"})
    dump = json.dumps([r.to_dict() for r in get_audit_store().query(limit=200)],
                      ensure_ascii=False)
    assert "admin123" not in dump
    assert "BrandNewPass123" not in dump
    assert "password_hash" not in dump
    assert "password_changed" in dump


def test_audit_write_failure_does_not_break_login(monkeypatch):
    class BrokenStore:
        def append(self, record):
            raise RuntimeError("audit db down")

    monkeypatch.setattr(audit_mod, "get_audit_store", lambda: BrokenStore())
    resp = _login()
    assert resp.status_code == 200
    assert resp.json()["access_token"]


def test_jsonl_backend_writes_file_via_factory(monkeypatch, audit_dir):
    path = audit_dir / "auth_audit.jsonl"
    monkeypatch.setattr(settings, "AUDIT_LOG_BACKEND", "jsonl")
    monkeypatch.setattr(settings, "AUDIT_LOG_PATH", path)
    _reset_audit_store()

    assert _login().status_code == 200
    assert path.exists()
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert any(item["action"] == "login_success" and item["actor"] == "admin" for item in lines)


# ===== 配置自检 =====
def test_prod_tier_requires_pg_audit_backend():
    base = dict(TIER="local-prod", PARSER_BACKEND="docling", EMBEDDING_BACKEND="local",
                VECTORSTORE_BACKEND="chroma", RERANK_BACKEND="local", LLM_BACKEND="api",
                LLM_API_KEY="sk-test", JWT_SECRET="a-real-secret")
    wrong = validate_runtime(Settings(**{**base, "AUDIT_LOG_BACKEND": "memory"}))
    assert any("档位不一致: TIER=local-prod 期望 AUDIT_LOG_BACKEND" in p for p in wrong)

    right = validate_runtime(Settings(**{**base, "AUDIT_LOG_BACKEND": "pg"}))
    assert not any("期望 AUDIT_LOG_BACKEND" in p for p in right)


def test_unknown_audit_backend_rejected(monkeypatch):
    monkeypatch.setattr(settings, "AUDIT_LOG_BACKEND", "s3")
    _reset_audit_store()
    with pytest.raises(ValueError):
        get_audit_store()
