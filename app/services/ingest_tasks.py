"""异步建库任务：状态机 + 任务存储 + 线程池执行器。

为什么必须异步？
- 上传是同步 def，FastAPI 丢线程池执行。一份 20MB PDF 解析+切分+embed+入库
  可能几十秒，占住一个 worker；并发上传几个就把线程池打满，/ask 问答也被拖慢。
- 生产里上传返回 task_id 立即可用，后台 worker 慢慢建库，前端轮询进度。

状态机（单向，失败是终态）：
    pending → parsing → chunking → embedding → done
                              ↘ failed（任一步异常）

设计要点：
1. TaskStore 用 Protocol：内存实现（单机默认）+ Redis 实现（多副本共享，
   `INGEST_TASK_STORE_BACKEND=redis`）；与 SessionStore/RateLimiter 同款模式，
   换后端不改调用方。
2. 复合键 (tenant_id, task_id)：A 租户猜到 B 的 task_id 也查不到，防越权。
3. threading.Lock：API 同步路由跑线程池，多线程读写必须加锁（真实的并发坑）。
4. TTL 清理：已完成任务保留一段时间后淘汰，防止任务表无限增长泄漏内存；
   Redis 档终态 key 另带原生 EX 自动过期，prune 仍保留作协议兜底。
5. 线程池上限可配：限制并发建库数，避免一次性把 CPU/显存打满。
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from typing import Callable, Optional, Protocol, runtime_checkable

from app.config import settings
from app.observability.tracing import log_event

# 合法状态与迁移表：越级迁移直接拒绝，避免前端看到 "parsing → done" 这种跳步。
ALLOWED_TRANSITIONS = {
    "pending": {"parsing", "failed"},
    "parsing": {"chunking", "failed"},
    "chunking": {"embedding", "failed"},
    "embedding": {"done", "failed"},
    "done": set(),
    "failed": set(),
}
TERMINAL_STATES = {"done", "failed"}


@dataclass
class IngestTask:
    task_id: str
    tenant_id: str
    filename: str
    status: str = "pending"
    progress: int = 0              # 0~100，前端进度条
    doc_id: str = ""               # 建库成功后关联的文档 id
    chunk_count: int = 0
    error: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return asdict(self)


@runtime_checkable
class TaskStore(Protocol):
    """任务存取契约。key 是 (tenant_id, task_id) 复合键，防跨租户越权。"""
    def create(self, task: IngestTask) -> None: ...
    def get(self, tenant_id: str, task_id: str) -> Optional[IngestTask]: ...
    def update(self, tenant_id: str, task_id: str, **fields) -> Optional[IngestTask]: ...
    def list_by_tenant(self, tenant_id: str) -> list[IngestTask]: ...
    def prune(self, max_age_seconds: float) -> int: ...


class InMemoryTaskStore:
    """进程内任务存储。多副本部署切 Redis（见 RedisTaskStore）。"""

    def __init__(self):
        self._tasks: dict[str, dict[str, IngestTask]] = {}
        self._lock = threading.RLock()

    def create(self, task: IngestTask) -> None:
        with self._lock:
            self._tasks.setdefault(task.tenant_id, {})[task.task_id] = task

    def get(self, tenant_id: str, task_id: str) -> Optional[IngestTask]:
        with self._lock:
            return self._tasks.get(tenant_id, {}).get(task_id)

    def update(self, tenant_id: str, task_id: str, **fields) -> Optional[IngestTask]:
        with self._lock:
            task = self._tasks.get(tenant_id, {}).get(task_id)
            if task is None:
                return None
            for key, value in fields.items():
                setattr(task, key, value)
            task.updated_at = time.time()
            return task

    def list_by_tenant(self, tenant_id: str) -> list[IngestTask]:
        with self._lock:
            return sorted(self._tasks.get(tenant_id, {}).values(),
                          key=lambda t: t.created_at, reverse=True)

    def prune(self, max_age_seconds: float) -> int:
        """清理过期终态任务。非终态任务即使超时也不删——可能还在后台跑。"""
        cutoff = time.time() - max_age_seconds
        removed = 0
        with self._lock:
            for tenant, tasks in self._tasks.items():
                expired = [tid for tid, t in tasks.items()
                           if t.status in TERMINAL_STATES and t.updated_at < cutoff]
                for tid in expired:
                    del tasks[tid]
                    removed += 1
        return removed


class RedisTaskStore:
    """Redis 版任务存储：多副本共享任务状态，上传落 A、轮询落 B 也能查到。

    Key 设计：
      kb:ingest:task:{tenant_id}:{task_id} → JSON 任务快照
      kb:ingest:idx:{tenant_id}            → Set(task_id)，供按租户列表查询
    复合键带 tenant_id，与内存档一样隔离跨租户查询。

    TTL：终态任务写入时带 EX（INGEST_TASK_TTL_SECONDS），Redis 自动淘汰；
    prune() 仍实现 TaskStore 协议（SCAN 清理超龄终态任务并返回数量），
    供定时任务或显式清理使用。非终态任务不设过期——worker 可能还在跑。

    redis 包延迟导入：仅选 redis 后端才需要，prototype/CI 零依赖。
    写路径与 RedisSessionStore 一样是读-改-写非原子；单个任务通常只有一个
    worker 推进状态，冲突面小，多写场景可换 WATCH/MULTI 或 Lua 脚本。
    """

    _TASK_PREFIX = "kb:ingest:task:"
    _INDEX_PREFIX = "kb:ingest:idx:"

    def __init__(self, redis_url: str | None = None, *,
                 ttl_seconds: int | None = None, client=None):
        if client is None:
            try:
                import redis  # 延迟导入：只选 redis 后端时才需要
            except ImportError as exc:
                raise RuntimeError(
                    "INGEST_TASK_STORE_BACKEND=redis 需要安装 redis 包：pip install redis"
                ) from exc
            client = redis.Redis.from_url(redis_url or settings.REDIS_URL)
        self._client = client
        self.ttl_seconds = ttl_seconds or settings.INGEST_TASK_TTL_SECONDS

    @staticmethod
    def _decode(value) -> str:
        return value.decode() if isinstance(value, bytes) else str(value)

    def _key(self, tenant_id: str, task_id: str) -> str:
        return f"{self._TASK_PREFIX}{tenant_id}:{task_id}"

    def _index_key(self, tenant_id: str) -> str:
        return f"{self._INDEX_PREFIX}{tenant_id}"

    @staticmethod
    def _dump(task: IngestTask) -> str:
        return json.dumps(task.to_dict(), ensure_ascii=False)

    def _write(self, task: IngestTask) -> None:
        key = self._key(task.tenant_id, task.task_id)
        if task.status in TERMINAL_STATES:
            self._client.set(key, self._dump(task), ex=self.ttl_seconds)
        else:
            self._client.set(key, self._dump(task))

    def create(self, task: IngestTask) -> None:
        self._write(task)
        self._client.sadd(self._index_key(task.tenant_id), task.task_id)

    def get(self, tenant_id: str, task_id: str) -> Optional[IngestTask]:
        raw = self._client.get(self._key(tenant_id, task_id))
        if raw is None:
            return None
        return IngestTask(**json.loads(raw))

    def update(self, tenant_id: str, task_id: str, **fields) -> Optional[IngestTask]:
        task = self.get(tenant_id, task_id)
        if task is None:
            return None
        for key, value in fields.items():
            setattr(task, key, value)
        task.updated_at = time.time()
        self._write(task)
        return task

    def list_by_tenant(self, tenant_id: str) -> list[IngestTask]:
        index_key = self._index_key(tenant_id)
        tasks: list[IngestTask] = []
        for raw_id in self._client.smembers(index_key) or ():
            task_id = self._decode(raw_id)
            raw = self._client.get(self._key(tenant_id, task_id))
            if raw is None:
                # key 已被 TTL 自动淘汰：顺手清掉索引里的悬空成员
                self._client.srem(index_key, task_id)
                continue
            tasks.append(IngestTask(**json.loads(raw)))
        return sorted(tasks, key=lambda t: t.created_at, reverse=True)

    def prune(self, max_age_seconds: float) -> int:
        """清理过期终态任务。非终态任务即使超时也不删——可能还在后台跑。"""
        cutoff = time.time() - max_age_seconds
        removed = 0
        for raw_key in self._client.scan_iter(match=f"{self._TASK_PREFIX}*"):
            key = self._decode(raw_key)
            raw = self._client.get(key)
            if raw is None:
                continue
            try:
                task = IngestTask(**json.loads(raw))
            except (TypeError, ValueError):
                continue  # 损坏快照不阻塞上传链路的 prune
            if task.status in TERMINAL_STATES and task.updated_at < cutoff:
                self._client.delete(key)
                self._client.srem(self._index_key(task.tenant_id), task.task_id)
                removed += 1
        return removed


def build_task_store() -> TaskStore:
    """按配置构造任务存储：memory（默认单机）/ redis（多副本共享）。"""
    backend = getattr(settings, "INGEST_TASK_STORE_BACKEND", "memory")
    if backend == "redis":
        return RedisTaskStore()
    if backend == "memory":
        return InMemoryTaskStore()
    raise ValueError(f"未知 INGEST_TASK_STORE_BACKEND: {backend}")


class IngestPipeline:
    """异步建库编排：提交任务 → 线程池执行 → 状态机推进。

    依赖注入 build_fn：实际建库逻辑由 DocumentService 提供，这里只管调度与状态，
    职责清晰且可独立测试（传假 build_fn 即可验证状态迁移，不需要真解析模型）。
    """

    def __init__(self, build_fn: Callable[..., dict], *,
                 store: Optional[TaskStore] = None,
                 max_workers: Optional[int] = None,
                 task_ttl_seconds: Optional[int] = None):
        self.build_fn = build_fn
        self.store = store if store is not None else build_task_store()
        self.max_workers = max_workers or settings.INGEST_MAX_WORKERS
        self.task_ttl_seconds = task_ttl_seconds or settings.INGEST_TASK_TTL_SECONDS
        self._executor = ThreadPoolExecutor(max_workers=self.max_workers,
                                            thread_name_prefix="kb-ingest")

    def _transition(self, tenant_id: str, task_id: str, status: str,
                    *, progress: Optional[int] = None, **fields) -> None:
        task = self.store.get(tenant_id, task_id)
        if task is None:
            return
        if status not in ALLOWED_TRANSITIONS.get(task.status, set()):
            log_event("ingest_bad_transition", tenant_id=tenant_id, task_id=task_id,
                      from_status=task.status, to_status=status)
            return
        updates = dict(status=status, **fields)
        if progress is not None:
            updates["progress"] = progress
        self.store.update(tenant_id, task_id, **updates)

    def submit(self, tenant_id: str, filename: str,
               content: bytes) -> IngestTask:
        """提交建库任务：立即返回 pending 状态，实际工作在线程池异步跑。"""
        task = IngestTask(task_id=str(uuid.uuid4()), tenant_id=tenant_id,
                          filename=filename)
        self.store.create(task)
        # 顺手清理过期任务（O(n) 但任务量小；大规模交给定时任务/Redis TTL）
        self.store.prune(self.task_ttl_seconds)
        self._executor.submit(self._run, task.task_id, tenant_id, filename, content)
        return task

    def _run(self, task_id: str, tenant_id: str, filename: str, content: bytes) -> None:
        """后台执行：按状态机推进，任一步异常落 failed 并记录原因。"""
        try:
            self._transition(tenant_id, task_id, "parsing", progress=10)
            # build_fn 内部会经过 parsing/chunking/embedding 三段，这里按阶段推进。
            # 用 progress 回调让前端看到细分进度（build_fn 每个阶段调一次）。
            def stage(name: str, pct: int) -> None:
                target = {"chunking": "chunking", "embedding": "embedding"}.get(name)
                if target:
                    self._transition(tenant_id, task_id, target, progress=pct)

            result = self.build_fn(tenant_id, filename, content, on_stage=stage)
            self._transition(tenant_id, task_id, "done", progress=100,
                             doc_id=result.get("doc_id", ""),
                             chunk_count=result.get("chunk_count", 0))
            log_event("ingest_done", tenant_id=tenant_id, task_id=task_id,
                      doc_id=result.get("doc_id", ""),
                      chunks=result.get("chunk_count", 0))
        except Exception as exc:  # noqa: BLE001 - 后台线程必须吞异常，否则任务永久卡在中间态
            self._transition(tenant_id, task_id, "failed", error=str(exc)[:300])
            log_event("ingest_failed", tenant_id=tenant_id, task_id=task_id,
                      error=str(exc)[:300])

    def get(self, tenant_id: str, task_id: str) -> Optional[IngestTask]:
        return self.store.get(tenant_id, task_id)

    def list_by_tenant(self, tenant_id: str) -> list[IngestTask]:
        return self.store.list_by_tenant(tenant_id)
