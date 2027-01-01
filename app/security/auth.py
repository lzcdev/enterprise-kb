"""租户身份鉴权：从 JWT 解析 tenant_id，堵住"客户端自报租户"的越权漏洞。

为什么不用请求体里的 tenant_id？
    原来的 Question.tenant_id 在 POST body 里，客户端随便改成别人的 id
    就能查别人数据——这是 to B 产品的红线级漏洞。
    正确做法：租户身份必须由服务端签发的凭证（JWT）携带，客户端改不了。

为什么手写 JWT 而不是 pip install PyJWT？
    1. 本地实现：JWT 由 base64url 三段拼接 + HMAC 签名构成，显式实现便于核对签名机制。
    2. 零依赖：保持原型档的承诺——不装任何新包就能跑通。
    3. 生产建议换 PyJWT/Authlib（有成熟的算法白名单、时钟偏移处理），
       此处显式实现便于在注释中标出各生产注意点。

JWT 结构（三段用 . 连接）：
    header.payload.signature
    header    = {"alg":"HS256","typ":"JWT"} 的 base64url
    payload   = {"tenant_id":"law_firm","exp":...} 的 base64url
    signature = HMAC-SHA256(secret, header + "." + payload) 的 base64url

防篡改原理：payload 改一个字节，服务端用同样的 secret 重算签名就和传来的对不上。
注意：JWT 只是"签名"不是"加密"——payload 是 base64 明文，客户端能看但不能改。
"""
import base64
import hashlib
import hmac
import json
import logging
import time
from dataclasses import dataclass
from typing import Optional

from app.config import JWT_DEFAULT_SECRET, settings

# 生产必须从 Secret Manager / 环境变量读，绝不能硬编码进代码或 git。
# 这里给默认值只是为了本地 prototype 档能跑；生产档由 validate_runtime 强制拦截。
# 兼容旧导出名 DEFAULT_SECRET（测试在用），统一由 config 提供唯一真相源。
DEFAULT_SECRET = JWT_DEFAULT_SECRET
SECRET_KEY = settings.JWT_SECRET

# token 有效期默认值（秒）；实际签发读 settings.ACCESS_TOKEN_TTL_SECONDS，便于按环境配置。
TOKEN_TTL_SECONDS = 3600


class TokenError(Exception):
    """token 无效：签名不对、过期、格式错。API 层映射成 401。"""


@dataclass
class TokenPayload:
    """从 token 里解析出的身份信息。

    username / token_version 是账号体系引入的：
    - 演示/历史 token（通过 /auth/token 签发）没有 sub，username 为空；
    - 账号密码登录签发的 token 带 sub + tv，鉴权时会回查账号表确认
      账号仍 active 且 token_version 未变（改密/重置/停用立即失效）。
    """
    tenant_id: str
    exp: int
    role: str = "user"   # user / admin，管理接口要用
    username: str = ""
    token_version: int = 0
    purpose: str = "access"   # access（访问 API）/ mfa（只用于完成二次验证的短期挑战凭证）


def _b64url_encode(raw: bytes) -> str:
    """base64url 编码：把标准 base64 的 + / 换成 - _，并去掉尾部 =。
    JWT 用在 URL/Header 里，不能出现 + / = 这些会被转义的字符。
    """
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    """解码 base64url，补回被去掉的 = 填充。"""
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def issue_token(tenant_id: str, *, role: str = "user",
                username: str = "", token_version: int = 0,
                ttl: Optional[int] = None, purpose: str = "access",
                secret: str = SECRET_KEY) -> str:
    """签发 JWT（服务端调用，登录成功后发凭证）。

    账号密码登录时传入 username 与 token_version（写入 sub / tv）；
    历史调用（演示签发、测试）不传则生成不带 sub 的旧格式 token，保持兼容。
    """
    if ttl is None:
        ttl = settings.ACCESS_TOKEN_TTL_SECONDS
    if secret == DEFAULT_SECRET:
        # 默认密钥只应出现在 prototype/测试档；每次签发告警一次，不再静默 pass。
        logging.getLogger("enterprise_kb").warning(
            "JWT 使用默认密钥 %r：仅 prototype 档允许，生产必须通过 JWT_SECRET 覆盖",
            DEFAULT_SECRET,
        )
    now = int(time.time())
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "tenant_id": tenant_id,
        "role": role,
        "iat": now,                 # issued at：签发时间
        "exp": now + ttl,           # expiration：过期时间，校验时必须检查
    }
    if username:
        payload["sub"] = username
        payload["tv"] = token_version
    if purpose != "access":
        # MFA 挑战凭证带 purpose=mfa：API 鉴权只认 access，拿它访问业务接口一律 401
        payload["purpose"] = purpose
    h = _b64url_encode(json.dumps(header, separators=(",", ":")).encode())
    p = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode())
    signing_input = f"{h}.{p}".encode()
    sig = _b64url_encode(hmac.new(secret.encode(), signing_input, hashlib.sha256).digest())
    return f"{h}.{p}.{sig}"


def verify_token(token: str, *, secret: str = SECRET_KEY) -> TokenPayload:
    """校验 JWT 并返回身份。任何一步失败都抛 TokenError（API 层 → 401）。

    校验顺序有讲究：先验签名，再解析 payload。
    如果先信 payload 再验签，攻击者可以通过构造 payload 触发解析异常，
    虽然这里危害有限，但"先验签再用内容"是安全编码的基本纪律。
    """
    parts = token.split(".")
    if len(parts) != 3:
        raise TokenError("token 格式错误：应为三段")

    h, p, sig = parts
    signing_input = f"{h}.{p}".encode()

    # 头部声明 alg 必须是 HS256：防止 token 头被改成 none/其它算法造成混淆。
    try:
        header = json.loads(_b64url_decode(h))
    except Exception as exc:
        raise TokenError("token header 解析失败") from exc
    if not isinstance(header, dict) or header.get("alg") != "HS256":
        raise TokenError("不支持的 token 签名算法")

    # 用同样的 secret 重算签名。compare_digest 是常量时间比较，
    # 防止通过比较耗时逐字节猜出正确签名（时序攻击）。
    expected = hmac.new(secret.encode(), signing_input, hashlib.sha256).digest()
    try:
        provided = _b64url_decode(sig)
    except Exception as exc:
        raise TokenError("token 签名编码错误") from exc
    if not hmac.compare_digest(expected, provided):
        raise TokenError("token 签名校验失败")

    # 签名过了才敢解析 payload。base64 解码 + JSON 反序列化。
    try:
        payload = json.loads(_b64url_decode(p))
    except Exception as exc:
        raise TokenError("token 内容解析失败") from exc

    # 检查过期。生产要考虑时钟偏移（各机器时间不完全一致），
    # 通常允许几十秒的 clock skew，这里简化为严格比较。
    exp = payload.get("exp", 0)
    if exp < time.time():
        raise TokenError("token 已过期")

    tenant_id = payload.get("tenant_id")
    if not tenant_id:
        raise TokenError("token 缺少 tenant_id")

    purpose = str(payload.get("purpose") or "access")
    if purpose not in ("access", "mfa"):
        raise TokenError("不支持的 token 类型")

    return TokenPayload(
        tenant_id=tenant_id,
        exp=exp,
        role=payload.get("role", "user"),
        username=payload.get("sub", "") or "",
        token_version=int(payload.get("tv", 0) or 0),
        purpose=purpose,
    )
