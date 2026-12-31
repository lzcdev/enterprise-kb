"""账号体系：User 模型、UserStore 契约与 UserService。

身份体系的落点：
- 账号归属于某个租户（tenant_id）+ 角色（user / admin），登录成功后签发的 JWT
  里 tenant_id/role 来自账号记录，而不是客户端自报；
- 密码只存 PBKDF2 哈希（见 passwords.py），User.public_dict() 永远不吐哈希；
- token_version 是"改密/重置密码后旧 token 立即失效"的版本号：JWT 里带 tv，
  请求鉴权时与账号当前 token_version 比对，不一致就 401；
- 账号状态 active/disabled 同样在鉴权时实时校验，停用立即生效（不必等 token 过期）。

存储可拔插：
- InMemoryUserStore：原型/测试零依赖；prototype 档会播种演示账号（仅内存、重启即失）；
- PGUserStore：生产落 PostgreSQL（见 user_store_pg.py），首次部署用 scripts/create_user.py
  创建管理员，不预置默认密码。

生产档（local-prod / enterprise）启动自检要求 USER_STORE_BACKEND=pg，避免多副本
各自持有内存账号表导致"在 A 副本能登录、到 B 副本 401"。
"""
from __future__ import annotations

import re
import secrets
import threading
import time
from dataclasses import dataclass, replace
from typing import Optional, Protocol, runtime_checkable

from app.config import settings
from app.observability.tracing import log_event
from app.security.passwords import (
    PasswordPolicyError,
    hash_password,
    needs_rehash,
    validate_password_policy,
    verify_password,
)

USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{2,31}$")
ROLES = ("user", "admin")
STATUSES = ("active", "disabled")


class UserError(Exception):
    """账号相关错误基类。"""


class UserExistsError(UserError):
    """用户名已存在（API 层 → 409）。"""


class UserNotFoundError(UserError):
    """账号不存在（API 层 → 404）。"""


class InvalidCredentialsError(UserError):
    """用户名或密码错误（登录失败统一返回这个，避免枚举账号）。"""


class LastAdminError(UserError):
    """不能停用/降级最后一个可用管理员，否则系统会被锁死。"""


def normalize_username(raw: str) -> str:
    """用户名统一小写（登录不区分大小写），并校验字符集。"""
    name = (raw or "").strip().lower()
    if not USERNAME_RE.match(name):
        raise ValueError("用户名需为 3-32 位小写字母、数字或 _ . -，且以字母或数字开头")
    return name


@dataclass
class User:
    username: str
    tenant_id: str
    password_hash: str
    role: str = "user"            # user / admin
    status: str = "active"        # active / disabled
    token_version: int = 0        # 改密/重置密码后 +1，旧 token 立即失效
    created_at: float = 0.0
    updated_at: float = 0.0

    def public_dict(self) -> dict:
        """对外展示用：绝不包含 password_hash。"""
        return {
            "username": self.username,
            "tenant_id": self.tenant_id,
            "role": self.role,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@runtime_checkable
class UserStore(Protocol):
    """账号存储契约：内存 / PostgreSQL 都实现这四个方法。"""

    def get(self, username: str) -> Optional[User]: ...
    def create(self, user: User) -> None: ...   # 重复用户名抛 UserExistsError
    def update(self, user: User) -> None: ...   # 不存在抛 UserNotFoundError
    def list_all(self) -> list[User]: ...


class InMemoryUserStore:
    """进程内账号表：零依赖，原型与单测用。

    存取一律用 replace() 复制：与 PostgreSQL 的"每次查询返回独立行对象"语义一致，
    避免调用方修改返回对象时意外改到存储内部状态（真实踩过的别名 bug）。
    """

    def __init__(self, users: Optional[list[User]] = None):
        self._users: dict[str, User] = {}
        self._lock = threading.RLock()
        for u in users or []:
            self._users[u.username] = replace(u)

    def get(self, username: str) -> Optional[User]:
        with self._lock:
            user = self._users.get(username)
            return replace(user) if user is not None else None

    def create(self, user: User) -> None:
        with self._lock:
            if user.username in self._users:
                raise UserExistsError(f"用户名已存在: {user.username}")
            self._users[user.username] = replace(user)

    def update(self, user: User) -> None:
        with self._lock:
            if user.username not in self._users:
                raise UserNotFoundError(f"账号不存在: {user.username}")
            self._users[user.username] = replace(user)

    def list_all(self) -> list[User]:
        with self._lock:
            return [replace(u) for u in self._users.values()]


# 用于"账号不存在时也做一次等价哈希计算"，避免通过响应耗时枚举是否注册。
_DUMMY_HASH: Optional[str] = None


def _dummy_hash() -> str:
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = hash_password(secrets.token_urlsafe(16))
    return _DUMMY_HASH


class UserService:
    """账号业务逻辑：注册/认证/改密/停用/角色管理，全部只依赖 UserStore 契约。"""

    def __init__(self, store: UserStore):
        self._store = store
        self._lock = threading.RLock()

    # ---------- 查询 ----------
    def get(self, username: str) -> Optional[User]:
        try:
            name = normalize_username(username)
        except ValueError:
            return None
        return self._store.get(name)

    def list_users(self, tenant_id: Optional[str] = None) -> list[User]:
        users = self._store.list_all()
        if tenant_id is not None:
            users = [u for u in users if u.tenant_id == tenant_id]
        return sorted(users, key=lambda u: u.username)

    @staticmethod
    def _require_tenant(tenant_id: str) -> None:
        # 延迟 import：避免 users ↔ tenancy 在模块加载阶段互相牵制
        from app.tenancy.registry import TenantNotFoundError, get_registry

        if get_registry().get(tenant_id) is None:
            raise TenantNotFoundError(f"租户未注册: {tenant_id}")

    # ---------- 创建 ----------
    def create_user(self, username: str, password: str, tenant_id: str,
                    role: str = "user") -> User:
        name = normalize_username(username)
        if role not in ROLES:
            raise ValueError(f"角色只能是 {ROLES}")
        if not tenant_id:
            raise ValueError("tenant_id 不能为空")
        self._require_tenant(tenant_id)
        validate_password_policy(password, username=name)
        now = time.time()
        user = User(
            username=name,
            tenant_id=tenant_id,
            password_hash=hash_password(password),
            role=role,
            status="active",
            token_version=0,
            created_at=now,
            updated_at=now,
        )
        with self._lock:
            self._store.create(user)
        log_event("user_created", username=user.username,
                  tenant_id=user.tenant_id, role=user.role)
        return user

    # ---------- 认证 ----------
    def authenticate(self, username: str, password: str) -> User:
        """校验账号密码。任何失败都抛 InvalidCredentialsError（不区分原因）。"""
        try:
            name = normalize_username(username)
        except ValueError:
            verify_password(password if isinstance(password, str) else "", _dummy_hash())
            raise InvalidCredentialsError("用户名或密码错误")

        user = self._store.get(name)
        if user is None:
            verify_password(password if isinstance(password, str) else "", _dummy_hash())
            raise InvalidCredentialsError("用户名或密码错误")

        ok = verify_password(password if isinstance(password, str) else "", user.password_hash)
        if not ok:
            raise InvalidCredentialsError("用户名或密码错误")
        if user.status != "active":
            # 密码对了但账号被停用：对外仍返回统一错误，日志里可区分
            log_event("login_disabled", username=name)
            raise InvalidCredentialsError("用户名或密码错误")

        if needs_rehash(user.password_hash):
            with self._lock:
                fresh = self._store.get(name)
                if fresh is not None and fresh.password_hash == user.password_hash:
                    fresh.password_hash = hash_password(password)
                    fresh.updated_at = time.time()
                    self._store.update(fresh)
                    user = fresh
        return user

    # ---------- 修改 ----------
    def _active_admin_count(self) -> int:
        return sum(1 for u in self._store.list_all()
                   if u.role == "admin" and u.status == "active")

    def update_user(self, username: str, *, role: Optional[str] = None,
                    status: Optional[str] = None,
                    actor_username: Optional[str] = None) -> User:
        """改角色/状态（单次原子写入）。带两个防锁死护栏。"""
        with self._lock:
            user = self.get(username)
            if user is None:
                raise UserNotFoundError(f"账号不存在: {username}")
            if role is not None and role not in ROLES:
                raise ValueError(f"角色只能是 {ROLES}")
            if status is not None and status not in STATUSES:
                raise ValueError(f"状态只能是 {STATUSES}")
            if actor_username and user.username == actor_username.lower():
                if status == "disabled" or (role is not None and role != "admin"):
                    raise UserError("不能停用或降级当前登录账号")
            new_role = role if role is not None else user.role
            new_status = status if status is not None else user.status
            if user.role == "admin" and user.status == "active" and (
                    new_role != "admin" or new_status != "active"):
                if self._active_admin_count() <= 1:
                    raise LastAdminError("至少保留一个可用的管理员账号")
            user.role = new_role
            user.status = new_status
            user.updated_at = time.time()
            self._store.update(user)
        log_event("user_updated", username=user.username, role=user.role,
                  status=user.status, actor=actor_username or "")
        return user

    def _apply_password(self, user: User, new_password: str) -> User:
        validate_password_policy(new_password, username=user.username)
        user.password_hash = hash_password(new_password)
        user.token_version += 1          # 旧 token 全部失效
        user.updated_at = time.time()
        self._store.update(user)
        return user

    def change_password(self, username: str, old_password: str,
                        new_password: str) -> User:
        """用户自助改密：先校验原密码，再落新哈希并让旧 token 失效。"""
        with self._lock:
            user = self.get(username)
            if user is None:
                raise UserNotFoundError(f"账号不存在: {username}")
            if user.status != "active":
                raise InvalidCredentialsError("账号已停用")
            if not verify_password(old_password if isinstance(old_password, str) else "",
                                    user.password_hash):
                raise InvalidCredentialsError("原密码不正确")
            if isinstance(new_password, str) and new_password == old_password:
                raise PasswordPolicyError("新密码不能与原密码相同")
            user = self._apply_password(user, new_password)
        log_event("password_changed", username=user.username)
        return user

    def reset_password(self, username: str, new_password: str) -> User:
        """管理员重置密码：不需要原密码，同样让旧 token 失效。"""
        with self._lock:
            user = self.get(username)
            if user is None:
                raise UserNotFoundError(f"账号不存在: {username}")
            user = self._apply_password(user, new_password)
        log_event("password_reset", username=user.username)
        return user


# ===== 演示账号（仅 prototype + memory 档，生产 pg 档不预置任何密码） =====
_DEMO_PASSWORD = "admin123"
_DEMO_ACCOUNTS = (
    ("admin", "default", "admin"),
    ("law_admin", "law_firm", "admin"),
    ("startup_user", "startup", "user"),
)


def _seed_demo_users(service: UserService, store: UserStore) -> None:
    if store.list_all():
        return
    now = time.time()
    for username, tenant_id, role in _DEMO_ACCOUNTS:
        user = User(
            username=username,
            tenant_id=tenant_id,
            password_hash=hash_password(_DEMO_PASSWORD),
            role=role,
            status="active",
            token_version=0,
            created_at=now,
            updated_at=now,
        )
        try:
            store.create(user)
        except UserExistsError:
            pass


def build_user_service() -> UserService:
    """按 USER_STORE_BACKEND 装配账号服务（唯一决策点）。"""
    backend = (settings.USER_STORE_BACKEND or "memory").lower()
    if backend == "memory":
        store = InMemoryUserStore()
        service = UserService(store)
        # 预置弱口令演示账号只在 prototype 档允许（生产档自检会拒绝 memory 后端）
        if settings.TIER == "prototype":
            _seed_demo_users(service, store)
        return service
    if backend == "pg":
        from app.security.user_store_pg import PGUserStore

        dsn = settings.USERS_PG_DSN or settings.PG_DSN
        store = PGUserStore(dsn=dsn)
        store.init_schema()
        return UserService(store)
    raise ValueError(f"未知的 USER_STORE_BACKEND: {backend!r}（应为 memory / pg）")


_user_service: Optional[UserService] = None


def get_user_service() -> UserService:
    global _user_service
    if _user_service is None:
        _user_service = build_user_service()
    return _user_service


def _reset_user_service() -> None:
    """仅供测试：清空单例，让每个用例拿到干净的账号服务。"""
    global _user_service
    _user_service = None
