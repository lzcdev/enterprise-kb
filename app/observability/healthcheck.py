"""健康检查：readiness 探针用的下游依赖连通性探测。

为什么把 liveness 和 readiness 分开？
    - liveness（/health/live）：进程还活着吗？挂了就重启容器。
    - readiness（/health/ready）：依赖就绪、能接流量吗？没就绪就从负载均衡摘掉，
      但不要重启（重启解决不了下游 PG/Redis 暂时不可用的问题）。
    混成一个接口会导致两种误操作：下游抖动时要么把健康实例全重启（雪崩），
    要么把接不了请求的实例继续留着（错误率飙升）。这是 K8s 探针的标准分工。

设计要点：
    - 只探测【当前配置实际选中】的后端：prototype 全内存档不需要任何外部服务，
      readiness 直接 ok；否则本地零依赖档会被"连不上 PG/Redis"误判为不就绪。
    - 重依赖（psycopg2/redis/chromadb/pymilvus）延迟导入 + 全 try/except：
      探针本身绝不能因为缺包或下游抖动而抛异常（那会让探针自己变成故障源）。
    - 结构化返回 {component, ok, error}，前端/运维能一眼看到是哪个依赖挂了。
"""
from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from app.config import settings


def _probe(timeout: float, fn) -> tuple[bool, str]:
    """统一探针包装：成功返回 (True, '')，任何异常返回 (False, 错误摘要)。"""
    try:
        fn()
        return True, ""
    except Exception as exc:  # noqa: BLE001 - 探针必须吞掉一切异常，不能自己崩
        return False, f"{type(exc).__name__}: {str(exc)[:200]}"


def _dsn_summary(dsn: str) -> str:
    """脱敏后的 DSN 摘要（host[:port][/db]），错误信息里绝不出现用户名/密码。"""
    try:
        parsed = urlsplit(dsn)
        if not parsed.hostname:
            return "dsn"
        port = f":{parsed.port}" if parsed.port else ""
        db = (parsed.path or "").lstrip("/")
        return f"{parsed.hostname}{port}/{db}" if db else f"{parsed.hostname}{port}"
    except ValueError:
        return "dsn"


def _ping_postgres(dsn: str) -> None:
    import psycopg2
    conn = psycopg2.connect(dsn, connect_timeout=2)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
    finally:
        conn.close()


def _postgres_targets() -> list[tuple[str, str]]:
    """按启用的后端列出待探测 PG 目标：租户库与文档库可以是不同 DSN。"""
    targets: list[tuple[str, str]] = []
    if settings.TENANT_STORE_BACKEND == "pg":
        targets.append(("postgres.tenants", settings.PG_DSN))
    if settings.DOCUMENT_STORE_BACKEND == "pg":
        targets.append(("postgres.documents", settings.DOCUMENTS_PG_DSN))
    return targets


def _postgres_checks() -> list[tuple[str, bool, str]]:
    checks: list[tuple[str, bool, str]] = []
    for component, dsn in _postgres_targets():
        ok, err = _probe(2, lambda _dsn=dsn: _ping_postgres(_dsn))
        if not ok:
            err = f"{_dsn_summary(dsn)}: {err}"
        checks.append((component, ok, err))
    return checks


def check_postgres() -> tuple[bool, str]:
    """PG 连通性：按启用后端分别探测租户库/文档库对应的 DSN，任一失败即不就绪。"""
    results = _postgres_checks()
    if not results:
        return True, ""  # 未启用，不算失败
    errors = [f"{component}: {err}" for component, ok, err in results if not ok]
    return (not errors), "; ".join(errors)


def check_redis() -> tuple[bool, str]:
    """Redis 连通性：会话/限流/建库任务状态/检索缓存任一实际启用 redis 才探。"""
    uses_redis = (
        settings.SESSION_STORE_BACKEND == "redis"
        or settings.RATE_LIMIT_BACKEND == "redis"
        or settings.INGEST_TASK_STORE_BACKEND == "redis"
        or (getattr(settings, "RETRIEVAL_CACHE_ENABLED", False)
            and getattr(settings, "RETRIEVAL_CACHE_BACKEND", "memory") == "redis")
    )
    if not uses_redis:
        return True, ""  # 未启用

    def _ping():
        import redis
        client = redis.Redis.from_url(settings.REDIS_URL, socket_connect_timeout=2,
                                      socket_timeout=2)
        try:
            if not client.ping():
                raise RuntimeError("redis PING 返回False")
        finally:
            client.close()
    return _probe(2, _ping)


def check_vectorstore() -> tuple[bool, str]:
    """向量库连通性：内存档跳过；chroma/milvus 用一次轻量请求验证可达。"""
    backend = settings.VECTORSTORE_BACKEND
    if backend == "memory":
        return True, ""

    def _ping():
        if backend == "chroma":
            # 与业务侧同一构造路径：配置了 CHROMA_URL 走服务端 HttpClient，
            # 未配置回退本地 PersistentClient。
            from app.retrieval.vectorstore_chroma import ChromaStore
            ChromaStore(persist_dir=str(settings.CHROMA_PERSIST_DIR),
                        url=settings.CHROMA_URL).ping()
        elif backend == "milvus":
            from pymilvus import connections, utility
            connections.connect(alias="__health__", uri=settings.MILVUS_URI, timeout=2)
            try:
                utility.list_collections(using="__health__")
            finally:
                connections.disconnect(alias="__health__")
        else:
            raise RuntimeError(f"未知 VECTORSTORE_BACKEND: {backend}")
    return _probe(2, _ping)


def check_object_store() -> tuple[bool, str]:
    """原文对象存储连通性：local 档跳过；minio 档验证服务与桶可达。"""
    backend = settings.OBJECT_STORE_BACKEND
    if backend == "local":
        return True, ""

    def _ping():
        if backend != "minio":
            raise RuntimeError(f"未知 OBJECT_STORE_BACKEND: {backend}")
        from minio import Minio
        client = Minio(
            settings.MINIO_ENDPOINT,
            access_key=settings.MINIO_ACCESS_KEY,
            secret_key=settings.MINIO_SECRET_KEY,
            secure=settings.MINIO_SECURE,
        )
        if not client.bucket_exists(settings.MINIO_BUCKET):
            raise RuntimeError(f"bucket {settings.MINIO_BUCKET!r} 不存在")
    return _probe(2, _ping)


def check_readiness() -> tuple[bool, list[dict[str, Any]]]:
    """汇总所有已启用依赖的探测结果。全部 ok 才返回 (True, ...)。

    PG 按启用后端拆成 postgres.tenants / postgres.documents 两项，运维能直接
    看出是租户库还是文档库的 DSN 连不上（两者可以是不同实例）。
    """
    checks: list[dict[str, Any]] = []
    for component, ok, err in _postgres_checks():
        checks.append({"component": component, "ok": ok, "error": err})
    for component, probe in (
        ("redis", check_redis),
        ("vectorstore", check_vectorstore),
        ("object_store", check_object_store),
    ):
        ok, err = probe()
        checks.append({"component": component, "ok": ok, "error": err})
    return all(c["ok"] for c in checks), checks
