"""P0 异步任务状态外置测试：RedisTaskStore 多副本共享、TTL、租户隔离。

不依赖真 Redis：用 FakeRedis 最小替身（set/get/delete/sadd/srem/smembers/scan_iter）
验证读写语义；用假 redis 模块验证工厂选后端与缺包报错。
"""
import fnmatch
import sys
import threading
import time
import types

import pytest

from app.config import Settings, settings, validate_runtime
from app.services.ingest_tasks import (
    IngestPipeline,
    IngestTask,
    InMemoryTaskStore,
    RedisTaskStore,
    build_task_store,
)


class FakeRedis:
    """最小 Redis 替身，记录 key/value、set 和过期时间，供行为断言。"""

    def __init__(self):
        self.kv: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.sets: dict[str, set[str]] = {}
        self._lock = threading.RLock()

    def set(self, key, value, ex=None):
        with self._lock:
            self.kv[key] = value
            if ex is not None:
                self.ttls[key] = ex
            else:
                self.ttls.pop(key, None)

    def get(self, key):
        with self._lock:
            return self.kv.get(key)

    def delete(self, key):
        with self._lock:
            self.kv.pop(key, None)
            self.ttls.pop(key, None)

    def sadd(self, key, member):
        with self._lock:
            self.sets.setdefault(key, set()).add(member)

    def srem(self, key, member):
        with self._lock:
            self.sets.get(key, set()).discard(member)

    def smembers(self, key):
        with self._lock:
            return set(self.sets.get(key, set()))

    def scan_iter(self, match=None):
        with self._lock:
            keys = list(self.kv)
        for key in keys:
            if match is None or fnmatch.fnmatch(key, match):
                yield key


def test_redis_task_store_tenant_isolation_and_roundtrip():
    store = RedisTaskStore(client=FakeRedis(), ttl_seconds=60)
    store.create(IngestTask(task_id="t-1", tenant_id="A", filename="a.md"))
    store.create(IngestTask(task_id="t-1", tenant_id="B", filename="b.md"))

    assert store.get("A", "t-1").filename == "a.md"
    assert store.get("B", "t-1").filename == "b.md"
    assert store.get("C", "t-1") is None  # 复合键天然隔离，猜 task_id 也查不到


def test_redis_task_store_terminal_ttl_and_cross_replica_polling():
    """副本 A 写终态带 EX；副本 B 用同一 Redis 读到 done，模拟跨副本轮询。"""
    fake = FakeRedis()
    replica_a = RedisTaskStore(client=fake, ttl_seconds=900)
    task = IngestTask(task_id="job-1", tenant_id="t", filename="f.pdf")
    replica_a.create(task)

    key = "kb:ingest:task:t:job-1"
    assert key not in fake.ttls  # 非终态不设过期：worker 可能还在跑

    replica_a.update("t", "job-1", status="parsing", progress=10)
    assert key not in fake.ttls

    replica_a.update("t", "job-1", status="done", progress=100,
                     doc_id="d-1", chunk_count=7)
    assert fake.ttls[key] == 900  # 终态带原生 TTL，Redis 自动淘汰

    # 副本 B 是另一个 RedisTaskStore 实例，只共享 Redis 连接
    replica_b = RedisTaskStore(client=fake, ttl_seconds=900)
    polled = replica_b.get("t", "job-1")
    assert polled is not None
    assert polled.status == "done" and polled.doc_id == "d-1" and polled.chunk_count == 7
    assert [t.task_id for t in replica_b.list_by_tenant("t")] == ["job-1"]


def test_redis_task_store_prune_only_removes_old_terminal():
    fake = FakeRedis()
    store = RedisTaskStore(client=fake, ttl_seconds=60)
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
    assert fake.smembers("kb:ingest:idx:t") == {"run"}  # 索引同步清理


def test_redis_task_store_list_drops_stale_index_members():
    """终态 key 到期自动消失后，列表查询顺手清掉索引里的悬空成员。"""
    fake = FakeRedis()
    store = RedisTaskStore(client=fake, ttl_seconds=60)
    store.create(IngestTask(task_id="expired", tenant_id="t", filename="f", status="done"))
    fake.delete("kb:ingest:task:t:expired")  # 模拟 Redis EX 到期

    assert store.list_by_tenant("t") == []
    assert fake.smembers("kb:ingest:idx:t") == set()


def test_build_task_store_defaults_to_memory_and_rejects_unknown(monkeypatch):
    monkeypatch.setattr(settings, "INGEST_TASK_STORE_BACKEND", "memory")
    assert isinstance(build_task_store(), InMemoryTaskStore)

    monkeypatch.setattr(settings, "INGEST_TASK_STORE_BACKEND", "bogus")
    with pytest.raises(ValueError, match="INGEST_TASK_STORE_BACKEND"):
        build_task_store()


def test_build_task_store_selects_redis_backend(monkeypatch):
    fake = FakeRedis()
    fake_mod = types.ModuleType("redis")
    fake_mod.Redis = types.SimpleNamespace(from_url=lambda *a, **k: fake)
    monkeypatch.setitem(sys.modules, "redis", fake_mod)
    monkeypatch.setattr(settings, "INGEST_TASK_STORE_BACKEND", "redis")

    store = build_task_store()
    assert isinstance(store, RedisTaskStore)
    assert store.ttl_seconds == settings.INGEST_TASK_TTL_SECONDS
    store.create(IngestTask(task_id="x", tenant_id="t", filename="f"))
    assert fake.get("kb:ingest:task:t:x") is not None


def test_redis_task_store_missing_package_raises(monkeypatch):
    import builtins
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "redis":
            raise ImportError("No module named 'redis'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(RuntimeError, match="pip install redis"):
        RedisTaskStore()


def test_pipeline_with_redis_store_visible_across_replicas():
    """Pipeline 默认用注入的 Redis store；另一副本实例能轮询到最终状态。"""
    fake = FakeRedis()
    store = RedisTaskStore(client=fake, ttl_seconds=60)

    def build(tenant_id, filename, content, on_stage=None):
        if on_stage:
            on_stage("chunking", 40)
            on_stage("embedding", 70)
        return {"doc_id": "doc-9", "chunk_count": 3}

    pipeline = IngestPipeline(build_fn=build, store=store, max_workers=1)
    submitted = pipeline.submit("t", "a.md", b"hello")
    assert submitted.status == "pending"

    replica_b = RedisTaskStore(client=fake, ttl_seconds=60)
    deadline = time.time() + 5
    task = None
    while time.time() < deadline:
        task = replica_b.get("t", submitted.task_id)
        if task and task.status in {"done", "failed"}:
            break
        time.sleep(0.02)
    assert task is not None and task.status == "done", task
    assert task.doc_id == "doc-9" and task.chunk_count == 3
    assert task.progress == 100


def test_validate_runtime_flags_redis_task_store_dependency_and_tier():
    base = dict(TIER="prototype", INGEST_TASK_STORE_BACKEND="redis")
    problems = validate_runtime(Settings(**base))
    if __import__("importlib.util", fromlist=["find_spec"]).find_spec("redis") is None:
        assert any("INGEST_TASK_STORE_BACKEND" in p and "redis" in p for p in problems)

    prod = dict(
        TIER="local-prod", PARSER_BACKEND="docling", EMBEDDING_BACKEND="local",
        VECTORSTORE_BACKEND="chroma", RERANK_BACKEND="local", LLM_BACKEND="api",
        LLM_API_KEY="sk-test", JWT_SECRET="a-real-secret",
        SESSION_STORE_BACKEND="redis", RATE_LIMIT_BACKEND="redis",
        INGEST_TASK_STORE_BACKEND="memory",
    )
    wrong = validate_runtime(Settings(**prod))
    assert any("档位不一致: TIER=local-prod 期望 INGEST_TASK_STORE_BACKEND" in p
               for p in wrong)
