"""安全审计日志：谁在什么时候对哪个账号做了什么（登录、改密、MFA、SSO、账号管理…）。

为什么不能只靠普通日志？
    运行日志（tracing.log_event）是给排障用的，会滚动、会按采样丢弃、不保证留存；
    审计日志是合规和追责用的：必须结构稳定、只追加、可查询，能回答
    "某账号在 10:03 被谁停用了 / 谁登录失败了 20 次" 这类问题。
    两者职责不同，但写入同一个事件时都调用（审计写存储 + 结构化日志方便采集）。

存储可拔插：
- memory：进程内环形缓冲，测试/原型用，进程退出即失；
- jsonl：单机追加写文件 data/audit/auth_audit.jsonl，适合小规模单副本部署；
- pg：PostgreSQL auth_audit_logs 表，生产档多副本共享、可按条件查询。
生产档（local-prod / enterprise）启动自检要求 AUDIT_LOG_BACKEND=pg。

写入失败不打断业务：审计存储异常会被捕获并记 "audit_write_failed" 日志，
不能因为审计库抖动导致所有人都登不进来；但失败本身也必须留痕。
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Optional, TypeVar

from app.config import settings
from app.observability.tracing import log_event

T = TypeVar("T")


@dataclass
class AuditRecord:
    ts: float
    action: str
    actor: str = ""       # 发起人账号（登录失败等匿名事件为空）
    target: str = ""      # 被操作账号
    tenant_id: str = ""
    ip: str = ""
    outcome: str = "success"   # success / failure / denied
    detail: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


class MemoryAuditStore:
    """进程内审计存储：有界列表（超出丢最旧），原型/测试用。"""

    def __init__(self, max_records: int = 5000):
        self._records: list[AuditRecord] = []
        self._max_records = max(1, int(max_records))
        self._lock = threading.Lock()

    def append(self, record: AuditRecord) -> None:
        with self._lock:
            self._records.append(record)
            if len(self._records) > self._max_records:
                del self._records[: len(self._records) - self._max_records]

    def query(self, *, action: str = "", actor: str = "", target: str = "",
              tenant_id: str = "", outcome: str = "", limit: int = 50,
              offset: int = 0) -> list[AuditRecord]:
        with self._lock:
            items = list(reversed(self._records))
        return _filter_records(items, action=action, actor=actor, target=target,
                               tenant_id=tenant_id, outcome=outcome,
                               limit=limit, offset=offset)


class JsonlAuditStore:
    """追加写 JSONL 文件：单机持久化，每行一条审计记录。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()

    def append(self, record: AuditRecord) -> None:
        line = json.dumps(record.to_dict(), ensure_ascii=False)
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    def query(self, *, action: str = "", actor: str = "", target: str = "",
              tenant_id: str = "", outcome: str = "", limit: int = 50,
              offset: int = 0) -> list[AuditRecord]:
        if not self.path.exists():
            return []
        records: list[AuditRecord] = []
        with self._lock:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        for line in reversed(lines):
            try:
                records.append(AuditRecord(**json.loads(line)))
            except (ValueError, TypeError):
                continue  # 单行损坏不影响其余记录
        return _filter_records(records, action=action, actor=actor, target=target,
                               tenant_id=tenant_id, outcome=outcome,
                               limit=limit, offset=offset)


class PGAuditStore:
    """PostgreSQL 审计存储：多副本共享、可索引查询。"""

    def __init__(self, dsn: str):
        self.dsn = dsn
        self._conn = None
        self._schema_ready = False
        self._lock = threading.RLock()

    def _connect(self):
        try:
            import psycopg2
        except ImportError as exc:
            raise RuntimeError(
                "PG 审计存储需要 psycopg2-binary：pip install psycopg2-binary"
            ) from exc
        return psycopg2.connect(self.dsn)

    def _load(self):
        if self._conn is None:
            self._conn = self._connect()
        return self._conn

    @staticmethod
    def _is_disconnect(exc: Exception) -> bool:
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
                pass

    def _call(self, fn: Callable[[object], T]) -> T:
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

    def _ensure_schema(self) -> None:
        if self._schema_ready:
            return
        sql = """
        CREATE TABLE IF NOT EXISTS auth_audit_logs (
            id BIGSERIAL PRIMARY KEY,
            ts DOUBLE PRECISION NOT NULL,
            action TEXT NOT NULL,
            actor TEXT NOT NULL DEFAULT '',
            target TEXT NOT NULL DEFAULT '',
            tenant_id TEXT NOT NULL DEFAULT '',
            ip TEXT NOT NULL DEFAULT '',
            outcome TEXT NOT NULL DEFAULT 'success',
            detail TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_auth_audit_ts ON auth_audit_logs (ts DESC);
        CREATE INDEX IF NOT EXISTS idx_auth_audit_action ON auth_audit_logs (action);
        CREATE INDEX IF NOT EXISTS idx_auth_audit_target ON auth_audit_logs (target);
        """

        def op(conn):
            with conn.cursor() as cur:
                cur.execute(sql)
            conn.commit()

        self._call(op)
        self._schema_ready = True

    def append(self, record: AuditRecord) -> None:
        self._ensure_schema()
        sql = """
        INSERT INTO auth_audit_logs
            (ts, action, actor, target, tenant_id, ip, outcome, detail)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """
        params = (
            record.ts, record.action, record.actor, record.target,
            record.tenant_id, record.ip, record.outcome,
            json.dumps(record.detail, ensure_ascii=False),
        )

        def op(conn):
            with conn.cursor() as cur:
                cur.execute(sql, params)
            conn.commit()

        self._call(op)

    def query(self, *, action: str = "", actor: str = "", target: str = "",
              tenant_id: str = "", outcome: str = "", limit: int = 50,
              offset: int = 0) -> list[AuditRecord]:
        self._ensure_schema()
        clauses: list[str] = []
        params: list = []
        for column, value in (("action", action), ("actor", actor),
                              ("target", target), ("tenant_id", tenant_id),
                              ("outcome", outcome)):
            if value:
                clauses.append(f"{column} = %s")
                params.append(value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            "SELECT ts, action, actor, target, tenant_id, ip, outcome, detail "
            f"FROM auth_audit_logs {where} ORDER BY ts DESC, id DESC LIMIT %s OFFSET %s"
        )
        params.extend([int(limit), int(offset)])

        def op(conn):
            with conn.cursor() as cur:
                cur.execute(sql, tuple(params))
                return cur.fetchall()

        rows = self._call(op)
        records: list[AuditRecord] = []
        for row in rows:
            try:
                detail = json.loads(row[7] or "{}")
            except ValueError:
                detail = {}
            records.append(AuditRecord(
                ts=float(row[0]), action=row[1], actor=row[2] or "",
                target=row[3] or "", tenant_id=row[4] or "", ip=row[5] or "",
                outcome=row[6] or "success",
                detail=detail if isinstance(detail, dict) else {},
            ))
        return records

    def close(self) -> None:
        with self._lock:
            self._drop_conn()


def _filter_records(records: list[AuditRecord], *, action: str, actor: str,
                    target: str, tenant_id: str, outcome: str,
                    limit: int, offset: int) -> list[AuditRecord]:
    out: list[AuditRecord] = []
    for rec in records:
        if action and rec.action != action:
            continue
        if actor and rec.actor != actor:
            continue
        if target and rec.target != target:
            continue
        if tenant_id and rec.tenant_id != tenant_id:
            continue
        if outcome and rec.outcome != outcome:
            continue
        out.append(rec)
    offset = max(0, int(offset))
    limit = max(1, min(int(limit), 200))
    return out[offset:offset + limit]


_audit_store = None


def build_audit_store():
    backend = (settings.AUDIT_LOG_BACKEND or "memory").lower()
    if backend == "memory":
        return MemoryAuditStore(max_records=settings.AUDIT_LOG_MAX_MEMORY)
    if backend == "jsonl":
        return JsonlAuditStore(settings.AUDIT_LOG_PATH)
    if backend == "pg":
        return PGAuditStore(dsn=settings.USERS_PG_DSN or settings.PG_DSN)
    raise ValueError(f"未知 AUDIT_LOG_BACKEND: {backend!r}（应为 memory / jsonl / pg）")


def get_audit_store():
    global _audit_store
    if _audit_store is None:
        _audit_store = build_audit_store()
    return _audit_store


def _reset_audit_store() -> None:
    """仅供测试：清空审计存储单例。"""
    global _audit_store
    _audit_store = None


def record_audit(action: str, *, actor: str = "", target: str = "",
                 tenant_id: str = "", ip: str = "", outcome: str = "success",
                 **detail) -> None:
    """记录一条审计事件：写审计存储 + 打结构化日志。任何存储异常都不向上抛。"""
    record = AuditRecord(
        ts=time.time(), action=action, actor=actor, target=target,
        tenant_id=tenant_id, ip=ip, outcome=outcome,
        detail={k: v for k, v in detail.items() if v is not None},
    )
    try:
        get_audit_store().append(record)
    except Exception as exc:  # noqa: BLE001 - 审计存储故障不能拖垮认证链路
        log_event("audit_write_failed", action=action, error=str(exc)[:200])
    log_event("audit", tenant_id=tenant_id or None, action=action, actor=actor,
              target=target, outcome=outcome, **record.detail)
