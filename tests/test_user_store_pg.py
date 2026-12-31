"""PostgreSQL 账号存储集成测试（默认跳过，KB_PG_TEST=1 才跑）。

与 tests/test_tenancy_pg.py 同一套约定：每个用例独立建库、测完删库。
"""
import os
import uuid

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("KB_PG_TEST") != "1",
    reason="需要本机 PostgreSQL；设置 KB_PG_TEST=1 启用",
)

BASE_DSN = os.environ.get("KB_PG_TEST_DSN", "postgresql://lzc@127.0.0.1:5432")


@pytest.fixture
def user_store():
    import psycopg2
    from app.security.user_store_pg import PGUserStore

    db_name = f"kb_users_test_{uuid.uuid4().hex[:12]}"
    admin = psycopg2.connect(BASE_DSN + "/postgres")
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(f'CREATE DATABASE "{db_name}"')
    admin.close()

    store = PGUserStore(dsn=f"{BASE_DSN}/{db_name}")
    store.init_schema()
    try:
        yield store
    finally:
        store.close()
        admin = psycopg2.connect(BASE_DSN + "/postgres")
        admin.autocommit = True
        with admin.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS "{db_name}"')
        admin.close()


def test_pg_crud_roundtrip(user_store):
    from app.security.users import User, UserExistsError, UserNotFoundError

    u = User(username="alice", tenant_id="default", password_hash="pbkdf2_sha256$1$a$b",
             role="admin", status="active", token_version=2, created_at=1.0, updated_at=2.0)
    user_store.create(u)
    got = user_store.get("alice")
    assert got == u
    with pytest.raises(UserExistsError):
        user_store.create(u)

    u.token_version = 3
    u.status = "disabled"
    u.updated_at = 3.0
    user_store.update(u)
    assert user_store.get("alice").token_version == 3
    assert user_store.get("alice").status == "disabled"
    assert [x.username for x in user_store.list_all()] == ["alice"]

    with pytest.raises(UserNotFoundError):
        user_store.update(User(username="ghost", tenant_id="default", password_hash="x"))
