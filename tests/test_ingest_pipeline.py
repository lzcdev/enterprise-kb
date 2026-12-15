"""W1 异步建库流水线测试：状态机、幂等 chunk_id、批量 embed、任务隔离。

不依赖真模型/真库：用假 build_fn 验证状态迁移，用 FakeEmbedder 验证分批调用，
用 TestClient 验证异步接口端到端（线程池在测试里同步等待完成）。
"""
import time

import pytest

from app.config import settings
from app.services.document_service import DocumentService
from app.services.ingest_tasks import (
    IngestPipeline, InMemoryTaskStore, IngestTask, ALLOWED_TRANSITIONS,
)


# ---------- 任务存储与状态机 ----------

def test_task_store_tenant_isolation():
    store = InMemoryTaskStore()
    store.create(IngestTask(task_id="t-1", tenant_id="A", filename="a.md"))
    store.create(IngestTask(task_id="t-1", tenant_id="B", filename="b.md"))
    assert store.get("A", "t-1").filename == "a.md"
    assert store.get("B", "t-1").filename == "b.md"
    assert store.get("C", "t-1") is None  # 未授权租户查不到


def test_task_state_transitions_and_bad_transition_ignored():
    store = InMemoryTaskStore()
    store.create(IngestTask(task_id="x", tenant_id="t", filename="f"))
    pipeline = IngestPipeline(build_fn=lambda *a, **k: {}, store=store)

    pipeline._transition("t", "x", "parsing", progress=10)
    assert store.get("t", "x").status == "parsing"
    # 跳级 parsing → done 应被拒绝（只能到 chunking/failed）
    pipeline._transition("t", "x", "done")
    assert store.get("t", "x").status == "parsing"
    pipeline._transition("t", "x", "chunking", progress=40)
    pipeline._transition("t", "x", "embedding", progress=70)
    pipeline._transition("t", "x", "done", progress=100, doc_id="d1", chunk_count=5)
    done = store.get("t", "x")
    assert done.status == "done" and done.doc_id == "d1" and done.progress == 100


def test_pipeline_marks_failed_on_build_error():
    store = InMemoryTaskStore()

    def bad_build(*args, **kwargs):
        raise RuntimeError("模型加载失败")

    pipeline = IngestPipeline(build_fn=bad_build, store=store)
    task = pipeline.submit("t", "bad.md", b"content")
    _wait_done(store, "t", task.task_id)
    assert store.get("t", task.task_id).status == "failed"
    assert "模型加载失败" in store.get("t", task.task_id).error


def test_prune_removes_only_terminal_tasks():
    store = InMemoryTaskStore()
    old = time.time() - 7200
    done = IngestTask(task_id="done", tenant_id="t", filename="f", status="done")
    done.updated_at = old
    running = IngestTask(task_id="run", tenant_id="t", filename="f", status="embedding")
    running.updated_at = old
    store.create(done)
    store.create(running)
    removed = store.prune(max_age_seconds=3600)
    assert removed == 1
    assert store.get("t", "done") is None
    assert store.get("t", "run") is not None  # 非终态即使超时也不删


# ---------- 幂等 chunk_id 与批量 embed ----------

def test_chunk_id_is_deterministic_and_distinct():
    svc = DocumentService.__new__(DocumentService)  # 不跑 __init__，只测静态方法
    a = svc._chunk_id("doc1", 0, "hash")
    b = svc._chunk_id("doc1", 0, "hash")
    c = svc._chunk_id("doc1", 1, "hash")
    d = svc._chunk_id("doc1", 0, "other")
    assert a == b  # 同输入必同 id（重试不产生重复向量）
    assert a != c  # 不同 chunk 序号不同 id
    assert a != d  # 内容变了 id 也变（增量更新能覆盖旧的）


def test_embed_batched_respects_batch_size(monkeypatch):
    monkeypatch.setattr(settings, "EMBED_BATCH_SIZE", 2)
    calls = []

    class FakeEmbedder:
        def embed(self, texts, *, is_query=False):
            calls.append(len(texts))
            return [[0.1] * 8 for _ in texts]

    svc = DocumentService.__new__(DocumentService)
    vectors = svc._embed_batched(FakeEmbedder(), ["a", "b", "c", "d", "e"])
    assert calls == [2, 2, 1]  # 5 条按 batch=2 分 3 批
    assert len(vectors) == 5


# ---------- 异步接口端到端 ----------

def _wait_done(store, tenant, task_id, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        task = store.get(tenant, task_id)
        if task and task.status in {"done", "failed"}:
            return task
        time.sleep(0.02)
    raise TimeoutError(f"task {task_id} 未在 {timeout}s 内完成")


def test_async_upload_api_end_to_end():
    from fastapi.testclient import TestClient
    from app.api.main import app, _ingest_pipeline

    client = TestClient(app)
    token = client.post("/auth/token", json={"tenant_id": "default", "role": "admin"}).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    content = b"# \xe5\xbc\x82\xe6\xad\xa5\xe4\xb8\x8a\xe4\xbc\xa0\n\n\xe6\xb5\x8b\xe8\xaf\x95\xe5\x86\x85\xe5\xae\xb9\xef\xbc\x8c\xe9\xaa\x8c\xe8\xaf\x81\xe5\xbc\x82\xe6\xad\xa5\xe5\xbb\xba\xe5\xba\x93\xe3\x80\x82\n"
    resp = client.post("/documents/upload/async", headers=headers,
                       files={"file": ("async_test.md", content, "text/markdown")})
    assert resp.status_code == 202, resp.text
    task_id = resp.json()["task_id"]
    assert resp.json()["status"] in {"pending", "parsing"}

    task = _wait_done(_ingest_pipeline.store, "default", task_id)
    assert task.status == "done", task.error
    assert task.chunk_count >= 1

    # 轮询接口拿到同样状态，且字段完整
    polled = client.get(f"/documents/tasks/{task_id}", headers=headers).json()
    assert polled["status"] == "done" and polled["doc_id"] == task.doc_id


def test_async_task_cross_tenant_returns_404():
    from fastapi.testclient import TestClient
    from app.api.main import app, _ingest_pipeline
    from app.services.ingest_tasks import IngestTask

    client = TestClient(app)
    token_a = client.post("/auth/token", json={"tenant_id": "default", "role": "admin"}).json()["access_token"]
    token_b = client.post("/auth/token", json={"tenant_id": "law_firm", "role": "admin"}).json()["access_token"]
    task = IngestTask(task_id="secret-task", tenant_id="law_firm", filename="s.md", status="done")
    _ingest_pipeline.store.create(task)

    # A 租户拿自己的 token 查 B 的任务 → 404
    resp = client.get("/documents/tasks/secret-task",
                      headers={"Authorization": f"Bearer {token_a}"})
    assert resp.status_code == 404
    # B 租户查自己的 → 200
    resp_ok = client.get("/documents/tasks/secret-task",
                         headers={"Authorization": f"Bearer {token_b}"})
    assert resp_ok.status_code == 200
