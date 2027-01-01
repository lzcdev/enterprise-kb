"""MFA（多因素认证）：TOTP 动态码与一次性恢复码，全部基于标准库。

为什么手写 TOTP 而不是 pyotp？
- 与手写 JWT / PBKDF2 同一原则：prototype 档零第三方依赖；
- TOTP 本身就是 RFC 6238 的 10 行实现：HMAC-SHA1(secret, 时间步) 截断成 6 位数字；
- 生产若允许加依赖，可换 pyotp，但存储格式（base32 secret、恢复码哈希）不变。

TOTP 关键参数（RFC 6238 默认，Google Authenticator / 各类验证器都支持）：
    HMAC-SHA1，时间步 30 秒，6 位数字，允许前后各 1 个时间步的时钟偏移。

防重放：verify_totp 返回匹配到的时间步，User 记录 mfa_last_step，
只有严格大于上次使用值的步长才通过——同一个验证码不能在有效期内被用两次。

恢复码（recovery codes）：
- 8 个一组，每个 10 位（去除易混字符的 32 字符表），注册时一次性明文展示；
- 服务端只存"盐 + SHA-256"哈希（恢复码是高熵随机串，不需要 PBKDF2 慢哈希，
  而且验证时要遍历 8 个，用慢哈希会拖慢登录）；
- 每个码用一次即作废（UserService.verify_mfa 用后从列表删除）。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import time

DIGITS = 6
PERIOD_SECONDS = 30
WINDOW_STEPS = 1
TOTP_ALGORITHM = "SHA1"

SECRET_BYTES = 20          # 160 bit，RFC 4226 建议
RECOVERY_CODE_COUNT = 8
RECOVERY_CODE_LENGTH = 10  # 32^10 ≈ 2^50 熵
RECOVERY_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # 去掉 0/O/1/I


def generate_totp_secret() -> str:
    """生成 base32 编码的 TOTP 密钥（无 padding，方便用户手动输入）。"""
    raw = secrets.token_bytes(SECRET_BYTES)
    return base64.b32encode(raw).decode("ascii").rstrip("=")


def _decode_secret(secret_b32: str) -> bytes:
    text = (secret_b32 or "").strip().replace(" ", "").upper()
    text += "=" * (-len(text) % 8)
    return base64.b32decode(text)


def totp(secret_b32: str, *, at: float | None = None, digits: int = DIGITS,
         period: int = PERIOD_SECONDS) -> str:
    """计算指定时刻的 TOTP 动态码（RFC 6238，HMAC-SHA1）。"""
    counter = int((time.time() if at is None else at) // period)
    key = _decode_secret(secret_b32)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(code_int % (10 ** digits)).zfill(digits)


def verify_totp(secret_b32: str, code: str, *, at: float | None = None,
                digits: int = DIGITS, period: int = PERIOD_SECONDS,
                window: int = WINDOW_STEPS) -> tuple[bool, int]:
    """校验动态码，返回 (是否通过, 匹配到的时间步)。

    允许 ±window 个时间步的时钟偏移（默认 ±1，即前后 30 秒），
    避免客户端/服务端时钟有几十秒偏差就登录失败。
    时间步返回给调用方做防重放判断：必须 strict > 上次使用步长。
    """
    text = str(code or "").strip()
    if len(text) != digits or not text.isdigit():
        return False, 0
    now = time.time() if at is None else at
    base_step = int(now // period)
    for delta in range(-window, window + 1):
        step = base_step + delta
        if step < 0:
            continue
        expected = totp(secret_b32, at=step * period, digits=digits, period=period)
        if hmac.compare_digest(expected, text):
            return True, step
    return False, 0


def provisioning_uri(secret_b32: str, username: str, *, issuer: str,
                     digits: int = DIGITS, period: int = PERIOD_SECONDS) -> str:
    """生成 otpauth:// URI：前端/用户把它导入 Google Authenticator 等验证器。

    格式：otpauth://totp/<issuer>:<username>?secret=...&issuer=<issuer>&digits=6&period=30
    标签与 issuer 都要 URL 编码（用户名允许 . _ -，issuer 可能含空格/中文）。
    """
    from urllib.parse import quote

    label = quote(f"{issuer}:{username}", safe="")
    params = (
        f"secret={quote(secret_b32, safe='')}"
        f"&issuer={quote(issuer, safe='')}"
        f"&algorithm={TOTP_ALGORITHM}"
        f"&digits={digits}&period={period}"
    )
    return f"otpauth://totp/{label}?{params}"


def normalize_recovery_code(code: str) -> str:
    """恢复码规范化：大写、去掉分隔符与空白（用户输入可带 - 或空格）。"""
    return "".join(ch for ch in str(code or "").upper() if ch.isalnum())


def generate_recovery_codes(count: int = RECOVERY_CODE_COUNT,
                            length: int = RECOVERY_CODE_LENGTH) -> list[str]:
    """生成一次性恢复码，展示格式 XXXXX-XXXXX。"""
    codes = []
    for _ in range(count):
        raw = "".join(secrets.choice(RECOVERY_CODE_ALPHABET) for _ in range(length))
        codes.append(f"{raw[:length // 2]}-{raw[length // 2:]}")
    return codes


def hash_recovery_code(code: str) -> str:
    """恢复码哈希：sha256$<salt_hex>$<hash_hex>，每个码独立随机盐。"""
    normalized = normalize_recovery_code(code)
    salt = secrets.token_hex(16)
    digest = hashlib.sha256((salt + normalized).encode("utf-8")).hexdigest()
    return f"sha256${salt}${digest}"


def verify_recovery_code(code: str, stored: str) -> bool:
    """常量时间校验恢复码。stored 格式非法直接 False，不抛异常。"""
    normalized = normalize_recovery_code(code)
    if not normalized or not isinstance(stored, str):
        return False
    parts = stored.split("$")
    if len(parts) != 3 or parts[0] != "sha256":
        return False
    salt = parts[1]
    expected = hashlib.sha256((salt + normalized).encode("utf-8")).hexdigest()
    return hmac.compare_digest(expected, parts[2])
