"""密码哈希与口令策略：账号密码登录的密码学基础。

为什么用标准库 PBKDF2-HMAC-SHA256 而不是 bcrypt/argon2？
- 原型档承诺零第三方依赖（与 JWT 手写同一原则），标准库 hashlib 自带 PBKDF2；
- 存储格式自带算法、迭代次数、随机盐，将来换成 Argon2id/bcrypt 时可以按前缀
  识别旧哈希并在登录成功后透明升级（rehash），不用强制全员改密；
- 生产如果允许加依赖，优先 Argon2id（内存硬，抗 GPU）；PBKDF2 的迭代数
  按 OWASP 建议取 600,000（SHA-256）。

存储格式：
    pbkdf2_sha256$<iterations>$<salt_b64>$<hash_b64>
- 每个用户独立随机盐：彩虹表/相同密码同哈希全部失效；
- verify 用 hmac.compare_digest 常量时间比较，防时序侧信道；
- 不存明文、不存可逆加密，忘记密码只能重置。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

from app.config import settings

ALGORITHM = "pbkdf2_sha256"
SALT_BYTES = 16
KEY_BYTES = 32

MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 128

# 最常见弱口令（小样本，用于挡住 `admin123`/`12345678` 这类首选尝试）。
# 完整实现应接 HaveIBeenPwned k-anonymity 或更大的弱口令字典。
COMMON_PASSWORDS = frozenset({
    "12345678", "123456789", "1234567890", "11111111", "00000000",
    "88888888", "password", "password123", "passw0rd", "admin123",
    "admin1234", "qwerty123", "abc12345", "iloveyou", "letmein123",
})


class PasswordPolicyError(ValueError):
    """口令强度不符合策略（API 层映射为 400）。"""


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def hash_password(password: str, *, iterations: int | None = None,
                  salt: bytes | None = None) -> str:
    """生成可存储的密码哈希。iterations 可注入（测试用低迭代数加速）。"""
    rounds = iterations if iterations is not None else settings.PASSWORD_HASH_ITERATIONS
    if rounds <= 0:
        raise ValueError("PBKDF2 迭代次数必须为正数")
    salt = salt if salt is not None else secrets.token_bytes(SALT_BYTES)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, rounds, dklen=KEY_BYTES
    )
    return f"{ALGORITHM}${rounds}${_b64e(salt)}${_b64e(digest)}"


def _parse(stored: str) -> tuple[int, bytes, bytes] | None:
    """解析存储串；格式不对返回 None（verify 视为校验失败，不抛异常）。"""
    try:
        algorithm, rounds_s, salt_s, digest_s = stored.split("$")
        if algorithm != ALGORITHM:
            return None
        rounds = int(rounds_s)
        if rounds <= 0:
            return None
        salt = _b64d(salt_s)
        digest = _b64d(digest_s)
        if len(salt) < 8 or len(digest) < 16:
            return None
        return rounds, salt, digest
    except (ValueError, TypeError, AttributeError):
        return None


def verify_password(password: str, stored: str) -> bool:
    """校验明文密码与存储哈希是否匹配。任何异常输入都返回 False。"""
    if not isinstance(password, str) or not isinstance(stored, str):
        return False
    parsed = _parse(stored)
    if parsed is None:
        return False
    rounds, salt, expected = parsed
    actual = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, rounds, dklen=len(expected)
    )
    return hmac.compare_digest(actual, expected)


def needs_rehash(stored: str) -> bool:
    """旧哈希的迭代次数低于当前配置时返回 True（登录成功后应重算）。"""
    parsed = _parse(stored)
    if parsed is None:
        return True
    rounds, _, _ = parsed
    return rounds < settings.PASSWORD_HASH_ITERATIONS


def validate_password_policy(password: str, *, username: str = "") -> None:
    """口令基线：长度 8~128、不常见、不包含用户名。

    不强制"大小写+数字+符号"组合——NIST SP 800-63B 已明确组合规则收益低、
    反而诱导用户用可预测的变体；限制长度上限是为了防 PBKDF2 被超长口令拖死。
    """
    if not isinstance(password, str) or not password:
        raise PasswordPolicyError("密码不能为空")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise PasswordPolicyError(f"密码至少 {MIN_PASSWORD_LENGTH} 位")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise PasswordPolicyError(f"密码最多 {MAX_PASSWORD_LENGTH} 位")
    if password.strip() != password or not password.strip():
        raise PasswordPolicyError("密码首尾不能是空白字符")
    lowered = password.lower()
    if lowered in COMMON_PASSWORDS:
        raise PasswordPolicyError("密码过于常见，请更换更复杂的密码")
    if username and username.lower() in lowered:
        raise PasswordPolicyError("密码不能包含用户名")
