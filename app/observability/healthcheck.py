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

from app.config import settings


def _probe(timeout: float, fn) -> tuple[bool, str]:
    """统一探针包装：成功返回 (True, '')，任何异常返回 (False, 错误摘要)。"""
    try:
        fn()
        return True, ""
    except Exception as exc:  # noqa: BLE001 - 探针必须吞掉一切异常，不能自己崩
        return False, f"{type(exc).__name__}: {str(exc)[:200]}"


def check_postgres() -> tuple[bool, str]:
    """PG 连通性：仅当租户/文档元数据实际落 PG 时才探。"""
    if settings.TENANT_STORE_BACKEND != "pg" and settings.DOCUMENT_STORE_BACKEND != "pg":
        return True, ""  # 未启用，不算失败
    def _ping():
        import psycopg2
        dsn = settings.PG_DSN
        conn = psycopg2.connect(dsn, connect_timeout=2)
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
        finally:
            conn.close()
    return _probe(2, _ping)


def check_redis() -> tuple[bool, str]:
    """Redis 连通性：会话/限流/缓存任一选 redis 才探。"""
    backends = (
        settings.SESSION_STORE_BACKEND,
        settings.RATE_LIMIT_BACKEND,
        getattr(settings, "RETRIEVAL_CACHE_BACKEND", "memory"),
    )
    if "redis" not in backends:
        return True, ""  # 未启用
    if getattr(settings, "RETRIEVAL_CACHE_ENABLED", False) is False and \
            "redis" not in (settings.SESSION_STORE_BACKEND, settings.RATE_LIMIT_BACKEND):
        return True, ""  # 缓存虽配 redis 但未启用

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
            import chromadb
            client = chromadb.PersistentClient(path=str(settings.CHROMA_PERSIST_DIR))
            client.list_collections()  # 轻量本地调用，验证目录可读写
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


def check_readiness() -> tuple[bool, list[dict[str, Any]]]:
    """汇总所有已启用依赖的探测结果。全部 ok 才返回 (True, ...)。"""
    checks: list[dict[str, Any]] = []
    for component, probe in (
        ("postgres", check_postgres),
        ("redis", check_redis),
        ("vectorstore", check_vectorstore),
    ):
        ok, err = probe()
        checks.append({"component": component, "ok": ok, "error": err})
    return all(c["ok"] for c in checks), checks
