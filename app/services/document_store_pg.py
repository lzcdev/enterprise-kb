"""PostgreSQL 版文档元数据存储（企业档）：多副本共享 + 事务 + 备份恢复。

为什么文档元数据要落 PG：
- JSON 文件是单进程内的，多副本部署时 A 副本上传的文档 B 副本看不到（列表缺失、
  删除漏向量）；进程重启也可能丢。元数据是业务数据，必须进关系库。
- 与原文（MinIO）、向量（Milvus）三者分工：关系库存元数据 + 状态机，对象库存原文，
  向量库存可检索向量——各司其职，生命周期独立。

沿用 tenancy/store_pg.py 的模式：psycopg2 延迟导入、建表幂等、ON CONFLICT 幂等写入。
表结构见 deploy/schema.sql 的 documents 表（新增列请同步改 _row_to_info 的顺序）。

连接管理：psycopg2 长连接可能被服务端重启/网络闪断掐掉，且 connection 非线程安全。
这里用进程内锁串行访问 + 断线自动重连重试一次（写 SQL 均幂等：ON CONFLICT / 先查后删）。
"""
from __future__ import annotations

import threading
from typing import Callable, Optional, TypeVar

from app.services.document_service import DocumentInfo

T = TypeVar("T")


class PGDocumentStore:
    """PostgreSQL 文档元数据。懒加载 psycopg2，未安装时可 import 不报错。"""

    def __init__(self, dsn: str, *, table: str = "documents"):
        self.dsn = dsn
        self.table = table  # 允许测试用临时表名隔离
        self._conn = None
        self._lock = threading.RLock()

    def _connect(self):
        try:
            import psycopg2
            from psycopg2.extras import RealDictCursor
        except ImportError as exc:
            raise RuntimeError(
                "DOCUMENT_STORE_BACKEND=pg 需要 psycopg2-binary："
                "pip install psycopg2-binary，并先起 postgres 容器。"
            ) from exc
        return psycopg2.connect(self.dsn, cursor_factory=RealDictCursor)

    def _load(self):
        if self._conn is None:
            self._conn = self._connect()
        return self._conn

    @staticmethod
    def _is_disconnect(exc: Exception) -> bool:
        """连接级故障才重连；SQL 语法/约束错误（ProgrammingError 等）直接抛。"""
        try:
            import psycopg2
        except ImportError:
            return False
        return isinstance(exc, (psycopg2.OperationalError, psycopg2.InterfaceError))

    def _drop_conn(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass  # 连接已经坏了，close 失败无需掩盖原始错误

    def _call(self, fn: Callable[[object], T]) -> T:
        """带锁执行并在连接断开时重连重试一次。

        PG 重启后池里的长连接会变成死连接（server closed the connection
        unexpectedly）；不重连的话 Readiness 用新连接探活成功，业务请求却全 500。
        """
        with self._lock:
            for attempt in (0, 1):
                conn = self._load()
                try:
                    return fn(conn)
                except Exception as exc:
                    if attempt == 0 and self._is_disconnect(exc):
                        self._drop_conn()
                        continue
                    try:
                        conn.rollback()
                    except Exception:
                        self._drop_conn()
                    raise
        raise AssertionError("unreachable")  # pragma: no cover

    def init_schema(self) -> None:
        """建表（生产用 Alembic 迁移；这里保持 demo 零额外依赖）。"""
        sql = f"""
        CREATE TABLE IF NOT EXISTS {self.table} (
            doc_id        TEXT NOT NULL,
            tenant_id     TEXT NOT NULL,
            filename      TEXT NOT NULL DEFAULT '',
            source_type   TEXT NOT NULL DEFAULT '',
            size_bytes    INTEGER NOT NULL DEFAULT 0,
            chunk_count   INTEGER NOT NULL DEFAULT 0,
            status        TEXT NOT NULL DEFAULT 'ready',
            error         TEXT NOT NULL DEFAULT '',
            created_at    DOUBLE PRECISION NOT NULL DEFAULT 0,
            content_hash  TEXT NOT NULL DEFAULT '',
            namespace     TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (tenant_id, doc_id)
        );
        CREATE INDEX IF NOT EXISTS idx_{self.table}_hash
            ON {self.table} (tenant_id, content_hash);
        """

        def op(conn):
            with conn.cursor() as cur:
                cur.execute(sql)
            conn.commit()

        self._call(op)

    def add(self, info: DocumentInfo) -> None:
        """幂等写入（ON CONFLICT 更新），重试不报错。"""
        sql = f"""
        INSERT INTO {self.table} (doc_id, tenant_id, filename, source_type,
            size_bytes, chunk_count, status, error, created_at, content_hash, namespace)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (tenant_id, doc_id) DO UPDATE SET
            filename = EXCLUDED.filename, source_type = EXCLUDED.source_type,
            size_bytes = EXCLUDED.size_bytes, chunk_count = EXCLUDED.chunk_count,
            status = EXCLUDED.status, error = EXCLUDED.error,
            created_at = EXCLUDED.created_at, content_hash = EXCLUDED.content_hash,
            namespace = EXCLUDED.namespace;
        """
        params = (
            info.doc_id, info.tenant_id, info.filename, info.source_type,
            info.size_bytes, info.chunk_count, info.status, info.error,
            info.created_at, info.content_hash, info.namespace,
        )

        def op(conn):
            with conn.cursor() as cur:
                cur.execute(sql, params)
            conn.commit()

        self._call(op)

    def get(self, tenant_id: str, doc_id: str) -> Optional[DocumentInfo]:
        def op(conn):
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT * FROM {self.table} WHERE tenant_id = %s AND doc_id = %s",
                    (tenant_id, doc_id),
                )
                row = cur.fetchone()
            return self._row_to_info(row) if row else None

        return self._call(op)

    def list(self, tenant_id: str) -> list[DocumentInfo]:
        def op(conn):
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT * FROM {self.table} WHERE tenant_id = %s ORDER BY created_at DESC",
                    (tenant_id,),
                )
                rows = cur.fetchall()
            return [self._row_to_info(r) for r in rows]

        return self._call(op)

    def delete(self, tenant_id: str, doc_id: str) -> Optional[DocumentInfo]:
        """删前先取回（供调用方删原文/向量），再删元数据，返回被删记录。"""
        def op(conn):
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT * FROM {self.table} WHERE tenant_id = %s AND doc_id = %s",
                    (tenant_id, doc_id),
                )
                row = cur.fetchone()
                if row is None:
                    return None
                info = self._row_to_info(row)
                cur.execute(
                    f"DELETE FROM {self.table} WHERE tenant_id = %s AND doc_id = %s",
                    (tenant_id, doc_id),
                )
            conn.commit()
            return info

        return self._call(op)

    def find_by_hash(self, tenant_id: str, content_hash: str) -> Optional[DocumentInfo]:
        """内容判重：同租户同 SHA256 视为同一份知识，命中索引快速查。"""
        def op(conn):
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT * FROM {self.table} WHERE tenant_id = %s "
                    f"AND content_hash = %s ORDER BY created_at DESC LIMIT 1",
                    (tenant_id, content_hash),
                )
                row = cur.fetchone()
            return self._row_to_info(row) if row else None

        return self._call(op)

    def close(self) -> None:
        with self._lock:
            self._drop_conn()

    @staticmethod
    def _row_to_info(row) -> DocumentInfo:
        """DB 行 → DocumentInfo。RealDictCursor 返回 dict，按列名取值不依赖顺序。"""
        return DocumentInfo(
            doc_id=row["doc_id"], tenant_id=row["tenant_id"],
            filename=row["filename"], source_type=row["source_type"],
            size_bytes=row["size_bytes"], chunk_count=row["chunk_count"],
            status=row["status"], error=row["error"],
            created_at=row["created_at"], content_hash=row["content_hash"],
            namespace=row["namespace"],
        )
