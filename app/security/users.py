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
from dataclasses import dataclass, field, replace
from typing import Optional, Protocol, runtime_checkable

from app.config import settings
from app.observability.tracing import log_event
from app.security.mfa import (
    generate_recovery_codes,
    generate_totp_secret,
    hash_recovery_code,
    normalize_recovery_code,
    verify_recovery_code,
    verify_totp,
)
from app.security.passwords import (
    PasswordPolicyError,
    hash_password,
    needs_rehash,
    validate_password_policy,
    verify_password,
)

USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{2,31}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
ROLES = ("user", "admin")
STATUSES = ("active", "disabled")


def normalize_email(raw: str) -> str:
    """邮箱统一小写并做基本格式校验；空串表示未设置。"""
    email = (raw or "").strip().lower()
    if not email:
        return ""
    if len(email) > 254 or not EMAIL_RE.match(email):
        raise ValueError("邮箱格式不正确")
    return email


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


class MfaError(UserError):
    """MFA 状态不允许当前操作（已启用/未开始绑定/未绑定等）。"""


class InvalidMfaCodeError(UserError):
    """MFA 验证码错误、已过期或已被使用（对外统一这一句，避免泄露细节）。"""


class ExternalAccountError(UserError):
    """外部身份（SSO）账号不支持本地密码相关操作。"""


class SsoAccountConflictError(UserError):
    """SSO 身份映射的用户名已被本地账号占用（拒绝接管）。"""


class SsoProvisioningDisabledError(UserError):
    """未开启 JIT 建号且账号不存在。"""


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
    token_version: int = 0        # 改密/重置密码/MFA 变更后 +1，旧 token 立即失效
    created_at: float = 0.0
    updated_at: float = 0.0
    email: str = ""
    auth_source: str = "local"    # local（用户名密码） / oidc（企业 SSO）
    external_subject: str = ""    # IdP 的 sub：SSO 用户唯一且不可变的外部标识
    mfa_enabled: bool = False     # 是否已完成 TOTP 绑定
    mfa_secret: str = ""          # TOTP base32 密钥；绑定中为 pending，启用后生效
    mfa_recovery_codes: list[str] = field(default_factory=list)  # 恢复码哈希，一次性
    mfa_last_step: int = 0        # 最近通过的 TOTP 时间步，防重放
    email_verified: bool = False  # 邮箱是否已通过一次性链接验证

    def public_dict(self) -> dict:
        """对外展示用：绝不包含 password_hash / mfa_secret / 恢复码哈希。"""
        return {
            "username": self.username,
            "tenant_id": self.tenant_id,
            "role": self.role,
            "status": self.status,
            "email": self.email,
            "email_verified": self.email_verified,
            "auth_source": self.auth_source,
            "mfa_enabled": self.mfa_enabled,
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
    def _check_email_available(self, email: str, exclude_username: str = "") -> None:
        """邮箱全局唯一：找回密码靠邮箱定位账号，重名会导致重置到别人账号。"""
        if not email:
            return
        for u in self._store.list_all():
            if u.username != exclude_username and u.email.lower() == email:
                raise UserError("邮箱已被其他账号使用")

    def create_user(self, username: str, password: str, tenant_id: str,
                    role: str = "user", email: str = "") -> User:
        name = normalize_username(username)
        if role not in ROLES:
            raise ValueError(f"角色只能是 {ROLES}")
        if not tenant_id:
            raise ValueError("tenant_id 不能为空")
        self._require_tenant(tenant_id)
        validate_password_policy(password, username=name)
        normalized_email = normalize_email(email)
        with self._lock:
            self._check_email_available(normalized_email)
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
                email=normalized_email,
            )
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
        if user.auth_source != "local":
            # SSO 账号没有本地密码，只能走 IdP 单点登录（保持等时校验，不泄露账号来源）
            verify_password(password if isinstance(password, str) else "", _dummy_hash())
            log_event("login_blocked_non_local", username=name, auth_source=user.auth_source)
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
            if user.auth_source != "local":
                raise ExternalAccountError("外部身份（SSO）账号不支持本地密码，请由 IdP 管理")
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
            if user.auth_source != "local":
                raise ExternalAccountError("外部身份（SSO）账号不支持本地密码，请由 IdP 管理")
            user = self._apply_password(user, new_password)
        log_event("password_reset", username=user.username)
        return user

    # ---------- 邮箱与找回密码 ----------
    def find_by_email(self, email: str) -> Optional[User]:
        """按邮箱找账号（找回密码用）：只返回本地密码账号，找不到返回 None。"""
        try:
            target = normalize_email(email)
        except ValueError:
            return None
        if not target:
            return None
        for u in self._store.list_all():
            if u.auth_source == "local" and u.email.lower() == target:
                return u
        return None

    def find_by_identifier(self, identifier: str) -> Optional[User]:
        """忘记密码输入框允许填用户名或邮箱。"""
        text = (identifier or "").strip()
        if not text:
            return None
        if "@" in text:
            return self.find_by_email(text)
        try:
            user = self.get(text)
        except ValueError:
            return None
        if user is not None and user.auth_source != "local":
            return None
        return user

    def set_email(self, username: str, email: str, password: str) -> User:
        """修改绑定邮箱：必须校验当前密码（防止会话被劫持后改邮箱 → 重置密码接管账号）。

        修改后 email_verified 置 False，需重新通过验证链接确认。
        """
        with self._lock:
            user = self.get(username)
            if user is None:
                raise UserNotFoundError(f"账号不存在: {username}")
            if user.auth_source != "local":
                raise ExternalAccountError("外部身份（SSO）账号的邮箱由 IdP 管理")
            if user.status != "active":
                raise InvalidCredentialsError("账号已停用")
            if not verify_password(password if isinstance(password, str) else "",
                                    user.password_hash):
                raise InvalidCredentialsError("密码不正确")
            normalized = normalize_email(email)
            self._check_email_available(normalized, exclude_username=user.username)
            user.email = normalized
            user.email_verified = False
            user.updated_at = time.time()
            self._store.update(user)
        log_event("email_changed", username=user.username, email=user.email)
        return user

    def mark_email_verified(self, username: str, email: str) -> User:
        """验证链接点击后标记邮箱已验证；邮箱期间被改过则拒绝（旧链接作废）。"""
        with self._lock:
            user = self.get(username)
            if user is None:
                raise UserNotFoundError(f"账号不存在: {username}")
            if user.email.lower() != (email or "").strip().lower() or not user.email:
                raise UserError("邮箱已变更，请重新发送验证邮件")
            if not user.email_verified:
                user.email_verified = True
                user.updated_at = time.time()
                self._store.update(user)
        log_event("email_verified", username=user.username, email=user.email)
        return user

    # ---------- MFA（TOTP + 恢复码） ----------
    def _require_local_user(self, username: str) -> User:
        user = self.get(username)
        if user is None:
            raise UserNotFoundError(f"账号不存在: {username}")
        if user.auth_source != "local":
            raise ExternalAccountError("仅本地账号支持 MFA 绑定，SSO 账号的多因素认证由 IdP 负责")
        return user

    def begin_mfa_setup(self, username: str) -> tuple[User, str]:
        """生成 pending TOTP 密钥（mfa_enabled 仍为 False，验证通过才生效）。"""
        with self._lock:
            user = self._require_local_user(username)
            if user.mfa_enabled:
                raise MfaError("已启用 MFA，如需更换验证器请先关闭再重新绑定")
            secret = generate_totp_secret()
            user.mfa_secret = secret
            user.mfa_recovery_codes = []
            user.mfa_last_step = 0
            user.updated_at = time.time()
            self._store.update(user)
        log_event("mfa_setup_started", username=user.username)
        return user, secret

    def enable_mfa(self, username: str, code: str) -> tuple[User, list[str]]:
        """用一次正确的动态码确认持有验证器后正式启用，并签发一次性恢复码。

        启用会 token_version+1：旧 token 全部失效，API 层返回新 token 给当前会话。
        """
        with self._lock:
            user = self._require_local_user(username)
            if user.mfa_enabled:
                raise MfaError("已启用 MFA")
            if not user.mfa_secret:
                raise MfaError("请先获取 MFA 绑定密钥")
            ok, step = verify_totp(user.mfa_secret, code)
            if not ok:
                raise InvalidMfaCodeError("验证码不正确或已过期")
            codes = generate_recovery_codes()
            user.mfa_recovery_codes = [hash_recovery_code(c) for c in codes]
            user.mfa_enabled = True
            user.mfa_last_step = step
            user.token_version += 1
            user.updated_at = time.time()
            self._store.update(user)
        log_event("mfa_enabled", username=user.username, recovery_codes=len(codes))
        return user, codes

    def verify_mfa(self, username: str, code: str) -> User:
        """校验二次验证码：TOTP（同时间步只能成功一次）或一次性恢复码。

        失败一律抛 InvalidMfaCodeError（不区分原因，避免泄露账号状态）。
        """
        with self._lock:
            user = self.get(username)
            if user is None or user.status != "active":
                raise InvalidMfaCodeError("验证码不正确或已过期")
            if not user.mfa_enabled or not user.mfa_secret:
                raise MfaError("该账号未启用 MFA")
            text = str(code or "").strip()
            if len(text) == 6 and text.isdigit():
                ok, step = verify_totp(user.mfa_secret, text)
                # 严格大于上次成功步长：防止有效期内同一动态码被重放
                if ok and step > user.mfa_last_step:
                    user.mfa_last_step = step
                    user.updated_at = time.time()
                    self._store.update(user)
                    log_event("mfa_verified", username=user.username, method="totp")
                    return user
                raise InvalidMfaCodeError("验证码不正确或已过期")
            normalized = normalize_recovery_code(text)
            for idx, stored in enumerate(user.mfa_recovery_codes):
                if verify_recovery_code(normalized, stored):
                    user.mfa_recovery_codes = (
                        user.mfa_recovery_codes[:idx] + user.mfa_recovery_codes[idx + 1:])
                    user.updated_at = time.time()
                    self._store.update(user)
                    log_event("mfa_verified", username=user.username, method="recovery",
                              remaining=len(user.mfa_recovery_codes))
                    return user
            raise InvalidMfaCodeError("验证码不正确或已过期")

    def disable_mfa(self, username: str, password: str, code: str) -> User:
        """关闭 MFA：必须同时验证密码 + 当前动态码/恢复码，并让旧 token 失效。"""
        with self._lock:
            user = self._require_local_user(username)
            if not user.mfa_enabled:
                raise MfaError("该账号未启用 MFA")
            if not verify_password(password if isinstance(password, str) else "",
                                    user.password_hash):
                raise InvalidCredentialsError("密码不正确")
            self.verify_mfa(username, code)
            user = self._require_local_user(username)
            user.mfa_enabled = False
            user.mfa_secret = ""
            user.mfa_recovery_codes = []
            user.mfa_last_step = 0
            user.token_version += 1
            user.updated_at = time.time()
            self._store.update(user)
        log_event("mfa_disabled", username=user.username)
        return user

    def reset_mfa(self, username: str) -> User:
        """管理员重置 MFA 绑定：丢失验证器且恢复码也丢失时的兜底。"""
        with self._lock:
            user = self.get(username)
            if user is None:
                raise UserNotFoundError(f"账号不存在: {username}")
            user.mfa_enabled = False
            user.mfa_secret = ""
            user.mfa_recovery_codes = []
            user.mfa_last_step = 0
            user.token_version += 1
            user.updated_at = time.time()
            self._store.update(user)
        log_event("mfa_reset_by_admin", username=user.username)
        return user

    # ---------- SSO（OIDC）账号映射 ----------
    def _find_sso_user(self, auth_source: str, subject: str) -> Optional[User]:
        # 账号规模小，线性扫描足够；生产量级可在 PG 上加 (auth_source, external_subject) 唯一索引
        for u in self._store.list_all():
            if u.auth_source == auth_source and u.external_subject == subject:
                return u
        return None

    def get_or_create_sso_user(self, *, auth_source: str, subject: str, username: str,
                               email: str = "", tenant_id: str = "default") -> User:
        """按 IdP 的 sub 找到或创建本地账号（JIT provisioning）。

        安全边界：
        - 同一 IdP 用户由不可变的 sub 识别，modified username/email 不会变成新账号；
        - 同名本地（local）账号已存在时拒绝，不允许 SSO 直接接管已有本地账号；
        - 新账号 role=user、归属配置的默认租户，密码哈希置 "!"（不可密码登录）。
        """
        if auth_source != "oidc":
            raise ValueError("auth_source 仅支持 oidc")
        with self._lock:
            existing = self._find_sso_user(auth_source, subject)
            if existing is not None:
                if existing.status != "active":
                    raise UserError("账号已停用")
                if email and existing.email != email:
                    existing.email = email
                    existing.email_verified = True   # 邮箱来自 IdP 声明，视为已验证
                    existing.updated_at = time.time()
                    self._store.update(existing)
                return existing

            name = normalize_username(username)
            if self._store.get(name) is not None:
                raise SsoAccountConflictError(
                    f"用户名 {name!r} 已被占用，无法自动创建 SSO 账号，请联系管理员")
            if not settings.OIDC_AUTO_PROVISION:
                raise SsoProvisioningDisabledError(
                    f"账号不存在且未开启自动建号，请联系管理员创建账号: {name}")
            self._require_tenant(tenant_id)
            now = time.time()
            user = User(
                username=name, tenant_id=tenant_id, password_hash="!",
                role="user", status="active", token_version=0,
                created_at=now, updated_at=now, email=email,
                email_verified=bool(email),
                auth_source="oidc", external_subject=subject,
            )
            self._store.create(user)
        log_event("sso_user_provisioned", username=user.username,
                  tenant_id=user.tenant_id, auth_source=auth_source)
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
