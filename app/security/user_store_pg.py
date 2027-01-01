"""PostgreSQL 版账号存储：生产持久化实现。

与 PGTenantStore 同一套模式：
- 懒加载 psycopg2（prototype/CI 档不装也不影响 import）；
- 一把 RLock 串行访问 + 断线自动重连重试一次（PG 重启后长连接失效）；
- 显式列出列名（不用 SELECT *），以后加列不会出现位置错位。

表结构见 deploy/schema.sql 的 users 表；init_schema() 里也保留一份，
方便测试/首次部署时自动建表。
"""
from __future__ import annotations

import json
import threading
from typing import Callable, Optional, TypeVar

from app.security.users import (
    User,
    UserExistsError,
    UserNotFoundError,
)

T = TypeVar("T")

_COLUMNS = (
    "username, tenant_id, password_hash, role, status, "
    "token_version, created_at, updated_at, "
    "email, auth_source, external_subject, "
    "mfa_enabled, mfa_secret, mfa_recovery_codes, mfa_last_step, "
    "email_verified"
)
_PLACEHOLDERS = ", ".join(["%s"] * 16)


class PGUserStore:
    """users 表存取：只做 CRUD，认证/策略逻辑仍在 UserService。"""

    def __init__(self, dsn: str):
        self.dsn = dsn
        self._conn = None
        self._lock = threading.RLock()

    def _connect(self):
        try:
            import psycopg2
        except ImportError as exc:
            raise RuntimeError(
                "PG 账号存储需要 psycopg2-binary：pip install psycopg2-binary"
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

    def close(self) -> None:
        with self._lock:
            self._drop_conn()

    def init_schema(self) -> None:
        sql = """
        CREATE TABLE IF NOT EXISTS users (
            username TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'user',
            status TEXT NOT NULL DEFAULT 'active',
            token_version INTEGER NOT NULL DEFAULT 0,
            created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
            updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
            email TEXT NOT NULL DEFAULT '',
            auth_source TEXT NOT NULL DEFAULT 'local',
            external_subject TEXT NOT NULL DEFAULT '',
            mfa_enabled BOOLEAN NOT NULL DEFAULT FALSE,
            mfa_secret TEXT NOT NULL DEFAULT '',
            mfa_recovery_codes TEXT NOT NULL DEFAULT '[]',
            mfa_last_step INTEGER NOT NULL DEFAULT 0,
            email_verified BOOLEAN NOT NULL DEFAULT FALSE
        );
        CREATE INDEX IF NOT EXISTS idx_users_tenant ON users (tenant_id);
        -- 老库升级：已有 users 表补列（幂等）
        ALTER TABLE users ADD COLUMN IF NOT EXISTS email TEXT NOT NULL DEFAULT '';
        ALTER TABLE users ADD COLUMN IF NOT EXISTS auth_source TEXT NOT NULL DEFAULT 'local';
        ALTER TABLE users ADD COLUMN IF NOT EXISTS external_subject TEXT NOT NULL DEFAULT '';
        ALTER TABLE users ADD COLUMN IF NOT EXISTS mfa_enabled BOOLEAN NOT NULL DEFAULT FALSE;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS mfa_secret TEXT NOT NULL DEFAULT '';
        ALTER TABLE users ADD COLUMN IF NOT EXISTS mfa_recovery_codes TEXT NOT NULL DEFAULT '[]';
        ALTER TABLE users ADD COLUMN IF NOT EXISTS mfa_last_step INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS email_verified BOOLEAN NOT NULL DEFAULT FALSE;
        CREATE UNIQUE INDEX IF NOT EXISTS idx_users_external_subject
            ON users (auth_source, external_subject) WHERE external_subject <> '';
        CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email
            ON users (lower(email)) WHERE email <> '';
        """

        def op(conn):
            with conn.cursor() as cur:
                cur.execute(sql)
            conn.commit()

        self._call(op)

    @staticmethod
    def _row_to_user(row) -> User:
        try:
            recovery_codes = json.loads(row[13] or "[]")
        except ValueError:
            recovery_codes = []
        return User(
            username=row[0],
            tenant_id=row[1],
            password_hash=row[2],
            role=row[3],
            status=row[4],
            token_version=int(row[5] or 0),
            created_at=float(row[6] or 0.0),
            updated_at=float(row[7] or 0.0),
            email=row[8] or "",
            auth_source=row[9] or "local",
            external_subject=row[10] or "",
            mfa_enabled=bool(row[11]),
            mfa_secret=row[12] or "",
            mfa_recovery_codes=list(recovery_codes) if isinstance(recovery_codes, list) else [],
            mfa_last_step=int(row[14] or 0),
            email_verified=bool(row[15]),
        )

    @staticmethod
    def _user_params(user: User) -> tuple:
        """INSERT 用的 16 个参数，顺序与 _COLUMNS 完全一致。"""
        return (
            user.username, user.tenant_id, user.password_hash, user.role,
            user.status, user.token_version, user.created_at, user.updated_at,
            user.email, user.auth_source, user.external_subject,
            user.mfa_enabled, user.mfa_secret,
            json.dumps(user.mfa_recovery_codes), user.mfa_last_step,
            user.email_verified,
        )

    def get(self, username: str) -> Optional[User]:
        def op(conn):
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {_COLUMNS} FROM users WHERE username = %s",
                    (username,),
                )
                row = cur.fetchone()
            return self._row_to_user(row) if row else None

        return self._call(op)

    def create(self, user: User) -> None:
        sql = f"""
        INSERT INTO users ({_COLUMNS})
        VALUES ({_PLACEHOLDERS})
        ON CONFLICT (username) DO NOTHING
        """
        params = self._user_params(user)

        def op(conn):
            with conn.cursor() as cur:
                cur.execute(sql, params)
                created = cur.rowcount == 1
            conn.commit()
            return created

        if not self._call(op):
            raise UserExistsError(f"用户名已存在: {user.username}")

    def update(self, user: User) -> None:
        sql = """
        UPDATE users
           SET tenant_id = %s, password_hash = %s, role = %s, status = %s,
               token_version = %s, updated_at = %s,
               email = %s, auth_source = %s, external_subject = %s,
               mfa_enabled = %s, mfa_secret = %s, mfa_recovery_codes = %s,
               mfa_last_step = %s, email_verified = %s
         WHERE username = %s
        """
        params = (
            user.tenant_id, user.password_hash, user.role, user.status,
            user.token_version, user.updated_at,
            user.email, user.auth_source, user.external_subject,
            user.mfa_enabled, user.mfa_secret,
            json.dumps(user.mfa_recovery_codes), user.mfa_last_step,
            user.email_verified, user.username,
        )

        def op(conn):
            with conn.cursor() as cur:
                cur.execute(sql, params)
                updated = cur.rowcount
            conn.commit()
            return updated

        if self._call(op) == 0:
            raise UserNotFoundError(f"账号不存在: {user.username}")

    def list_all(self) -> list[User]:
        def op(conn):
            with conn.cursor() as cur:
                cur.execute(f"SELECT {_COLUMNS} FROM users ORDER BY username")
                rows = cur.fetchall()
            return [self._row_to_user(r) for r in rows]

        return self._call(op)
