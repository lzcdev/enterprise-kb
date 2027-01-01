"""企业 SSO：OIDC（Authorization Code + PKCE）接入与一次性 ticket。

设计要点：
- 标准库实现（urllib + hmac + hashlib），保持 prototype 档零依赖；
  生产建议换 authlib / python-jose，但这里的校验逻辑与边界可以直接讲清楚；
- state 是自包含签名串（payload + HMAC-SHA256），不依赖服务端存储：
  payload 里带 nonce / PKCE code_verifier / 登录后跳转路径 / 过期时间，
  多副本部署天然共享，且被篡改会被签名校验拒绝；
- id_token 只接受 RS256（从 JWKS 取 RSA 公钥做 PKCS#1 v1.5 验签），
  拒绝 none/HS256，避免算法混淆攻击；
- 校验 iss / aud / exp / nonce，任何一项不通过都拒绝；
- 登录成功后签发本地 JWT（与账号密码登录一样带 sub + tv），
  用一次性 ticket 重定向回前端，再换 token——access_token 不出现在 URL 里；
- MFA 边界：走 SSO 登录时多因素由 IdP 负责，本地 MFA 只针对本地账号。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from app.config import settings

SSO_STATE_TTL_SECONDS = 600
SSO_STATE_PREFIX = b"kb-sso-state:"
DISCOVERY_TTL_SECONDS = 3600
ID_TOKEN_LEEWAY_SECONDS = 60

USERNAME_MAX_LENGTH = 32


class OIDCError(Exception):
    """SSO 流程错误基类。API 层映射为通用失败提示。"""


# discovery / JWKS 进程级缓存：登录频率低，但也没必要每次登录都打 IdP。
# 按 URL 缓存并带 TTL；IdP 轮换公钥时由 _pick_signing_key 触发一次强制刷新。
_DISCOVERY_CACHE: dict[str, tuple[float, dict]] = {}
_JWKS_CACHE: dict[str, tuple[float, dict]] = {}
_CACHE_LOCK = threading.Lock()


def _cache_get(cache: dict, key: str) -> Optional[dict]:
    item = cache.get(key)
    if item is not None and item[0] > time.time():
        return item[1]
    return None


def _cache_put(cache: dict, key: str, value: dict) -> None:
    with _CACHE_LOCK:
        cache[key] = (time.time() + DISCOVERY_TTL_SECONDS, value)


def _reset_oidc_cache() -> None:
    """仅供测试：清空 discovery / JWKS 缓存。"""
    with _CACHE_LOCK:
        _DISCOVERY_CACHE.clear()
        _JWKS_CACHE.clear()


class OIDCStateError(OIDCError):
    """state 签名错误或已过期。"""


class OIDCTokenError(OIDCError):
    """id_token 校验失败（签名/iss/aud/exp/nonce）。"""


# ---------- base64url 小工具（与 auth.py 同一套规则） ----------
def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


# ---------- state：签名、自包含、无服务端存储 ----------
def safe_next_path(next_path: str) -> str:
    """登录后跳转路径只允许站内相对路径，避免 open redirect。"""
    text = (next_path or "").strip()
    if not text.startswith("/") or text.startswith("//") or "\\" in text:
        return "/chat"
    return text[:200]


def _state_secret(secret: Optional[str] = None) -> bytes:
    return (secret or settings.JWT_SECRET).encode("utf-8")


def create_sso_state(next_path: str = "/chat", *,
                     ttl: int = SSO_STATE_TTL_SECONDS,
                     secret: Optional[str] = None) -> tuple[str, dict]:
    """生成签名 state 并返回 (state 字符串, payload)。

    payload 中 code_verifier 用于 PKCE：授权请求只发 code_challenge，
    换 token 时才出示 code_verifier，授权码即使被截获也换不到 token。
    """
    payload = {
        "nonce": secrets.token_urlsafe(24),
        "verifier": secrets.token_urlsafe(48),
        "next": safe_next_path(next_path),
        "exp": int(time.time()) + ttl,
    }
    raw = _b64e(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = _b64e(hmac.new(_state_secret(secret), SSO_STATE_PREFIX + raw.encode("ascii"),
                         hashlib.sha256).digest())
    return f"{raw}.{sig}", payload


def verify_sso_state(state: str, *, secret: Optional[str] = None) -> dict:
    """校验 state 签名与过期时间，返回 payload。任何异常都抛 OIDCStateError。"""
    text = (state or "").strip()
    parts = text.split(".")
    if len(parts) != 2:
        raise OIDCStateError("SSO state 格式错误")
    raw, sig = parts
    expected = _b64e(hmac.new(_state_secret(secret), SSO_STATE_PREFIX + raw.encode("ascii"),
                              hashlib.sha256).digest())
    if not hmac.compare_digest(expected, sig):
        raise OIDCStateError("SSO state 签名校验失败")
    try:
        payload = json.loads(_b64d(raw))
    except Exception as exc:
        raise OIDCStateError("SSO state 解析失败") from exc
    if not isinstance(payload, dict):
        raise OIDCStateError("SSO state 内容非法")
    if int(payload.get("exp", 0)) < time.time():
        raise OIDCStateError("SSO state 已过期，请重新发起登录")
    for key in ("nonce", "verifier"):
        if not payload.get(key):
            raise OIDCStateError("SSO state 缺少必要字段")
    return payload


def pkce_challenge(verifier: str) -> str:
    """PKCE S256：challenge = BASE64URL(SHA256(verifier))。"""
    return _b64e(hashlib.sha256(verifier.encode("ascii")).digest())


# ---------- HTTP 请求 ----------
def _fetch_json(url: str, *, form: Optional[dict] = None,
                timeout: float = 5.0) -> dict:
    """GET 或 form POST 一个 JSON；失败只抛 OIDCError，不把上游细节透给客户端。"""
    data = None
    headers = {"Accept": "application/json"}
    if form is not None:
        data = urlencode(form).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    request = Request(url, data=data, headers=headers, method="POST" if data else "GET")
    try:
        with urlopen(request, timeout=timeout) as resp:  # noqa: S310 - URL 来自运维配置的 issuer
            body = resp.read()
    except HTTPError as exc:
        code = ""
        try:
            err = json.loads(exc.read().decode("utf-8", "replace"))
            code = str(err.get("error", ""))[:80]
        except Exception:
            pass
        raise OIDCError(f"身份提供方返回错误（HTTP {exc.code}{(': ' + code) if code else ''}）") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise OIDCError("无法连接身份提供方") from exc
    try:
        parsed = json.loads(body.decode("utf-8"))
    except Exception as exc:
        raise OIDCError("身份提供方响应不是合法 JSON") from exc
    if not isinstance(parsed, dict):
        raise OIDCError("身份提供方响应格式非法")
    return parsed


# ---------- RS256 验签（只依赖 pow，标准库可实现） ----------
def rsa_verify_sha256(n: int, e: int, signing_input: bytes, signature: bytes) -> bool:
    """RSASSA-PKCS1-v1_5 + SHA-256 验签。

    EM = 0x00 || 0x01 || 0xFF...0xFF || 0x00 || DigestInfo(SHA-256)
    DigestInfo 前缀 3031300d060960864801650304020105000420 是 RFC 8017 标准值。
    """
    k = (n.bit_length() + 7) // 8
    if k <= 0 or len(signature) != k:
        return False
    sig_int = int.from_bytes(signature, "big")
    if sig_int >= n:
        return False
    em = pow(sig_int, e, n).to_bytes(k, "big")
    digest = hashlib.sha256(signing_input).digest()
    digest_info = bytes.fromhex("3031300d060960864801650304020105000420") + digest
    padding_len = k - 3 - len(digest_info)
    if padding_len < 8:
        return False
    expected = b"\x00\x01" + b"\xff" * padding_len + b"\x00" + digest_info
    return hmac.compare_digest(em, expected)


@dataclass
class OIDCClaims:
    """从 id_token 中取出的身份声明（只保留登录需要的字段）。"""
    sub: str
    username: str
    email: str = ""
    name: str = ""


def username_from_claims(claims: dict) -> str:
    """把 OIDC claims 规范成本地用户名（符合 USERNAME_RE）。

    优先 preferred_username → email 前缀 → sub；清洗后若太短/非法，用 sub 哈希兜底。
    真正决定"是不是同一个 SSO 用户"的是 sub（external_subject），用户名只是展示名。
    """
    candidates = [
        claims.get("preferred_username"),
        (claims.get("email") or "").split("@")[0] if claims.get("email") else "",
        claims.get("sub"),
    ]
    raw = next((str(c) for c in candidates if c and str(c).strip()), "user")
    name = re.sub(r"[^a-z0-9_.-]+", "-", raw.strip().lower()).strip("._-")
    name = name[:USERNAME_MAX_LENGTH]
    if len(name) < 3 or not name[0].isalnum():
        sub = str(claims.get("sub") or raw)
        name = "u-" + hashlib.sha256(sub.encode("utf-8")).hexdigest()[:10]
    return name


class OIDCClient:
    """OIDC 客户端：discovery、授权 URL、换 token、id_token 验签。"""

    def __init__(self, issuer: str, client_id: str, client_secret: str = "",
                 redirect_uri: str = "", scopes: str = "openid profile email",
                 timeout: float = 5.0):
        self.issuer = (issuer or "").rstrip("/")
        self.client_id = (client_id or "").strip()
        self.client_secret = client_secret or ""
        self.redirect_uri = redirect_uri or ""
        self.scopes = scopes or "openid profile email"
        self.timeout = timeout
        self._discovery: Optional[dict] = None
        self._jwks: Optional[dict] = None

    def discovery(self) -> dict:
        if self._discovery is not None:
            return self._discovery
        if not self.issuer:
            raise OIDCError("OIDC_ISSUER 未配置")
        cached = _cache_get(_DISCOVERY_CACHE, self.issuer)
        if cached is not None:
            self._discovery = cached
            return cached
        doc = _fetch_json(f"{self.issuer}/.well-known/openid-configuration",
                          timeout=self.timeout)
        for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            if not doc.get(key):
                raise OIDCError(f"OIDC discovery 缺少 {key}")
        self._discovery = doc
        _cache_put(_DISCOVERY_CACHE, self.issuer, doc)
        return doc

    def jwks(self, *, refresh: bool = False) -> dict:
        uri = self.discovery()["jwks_uri"]
        if not refresh:
            cached = _cache_get(_JWKS_CACHE, uri)
            if cached is not None:
                self._jwks = cached
                return cached
        doc = _fetch_json(uri, timeout=self.timeout)
        if not isinstance(doc.get("keys"), list):
            raise OIDCError("OIDC JWKS 格式非法")
        self._jwks = doc
        _cache_put(_JWKS_CACHE, uri, doc)
        return doc

    def authorization_url(self, state: str, nonce: str, code_challenge: str) -> str:
        endpoint = self.discovery()["authorization_endpoint"]
        query = urlencode({
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "scope": self.scopes,
            "state": state,
            "nonce": nonce,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        })
        sep = "&" if "?" in endpoint else "?"
        return f"{endpoint}{sep}{query}"

    def exchange_code(self, code: str, code_verifier: str) -> dict:
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
            "client_id": self.client_id,
            "code_verifier": code_verifier,
        }
        if self.client_secret:
            form["client_secret"] = self.client_secret
        tokens = _fetch_json(self.discovery()["token_endpoint"], form=form,
                             timeout=self.timeout)
        if not tokens.get("id_token"):
            raise OIDCTokenError("token 响应缺少 id_token")
        return tokens

    @staticmethod
    def _match_key(jwks: dict, kid: Optional[str]) -> Optional[dict]:
        candidates = [k for k in jwks.get("keys", [])
                      if k.get("kty") == "RSA" and k.get("use") in (None, "sig")]
        if kid:
            return next((k for k in candidates if k.get("kid") == kid), None)
        return candidates[0] if len(candidates) == 1 else None

    def _pick_signing_key(self, kid: Optional[str]) -> dict:
        key = self._match_key(self.jwks(), kid)
        if key is None and kid:
            # 缓存的 JWKS 可能落后于 IdP 密钥轮换：强制刷新一次再匹配
            key = self._match_key(self.jwks(refresh=True), kid)
        if key is None:
            raise OIDCTokenError("无法确定 id_token 签名公钥")
        return key

    def validate_id_token(self, id_token: str, *, nonce: str) -> OIDCClaims:
        """校验 id_token：算法白名单 → 签名 → iss/aud/exp/nonce → 映射用户名。"""
        parts = (id_token or "").split(".")
        if len(parts) != 3:
            raise OIDCTokenError("id_token 格式错误")
        h_b64, p_b64, s_b64 = parts
        try:
            header = json.loads(_b64d(h_b64))
            payload = json.loads(_b64d(p_b64))
            signature = _b64d(s_b64)
        except Exception as exc:
            raise OIDCTokenError("id_token 解析失败") from exc
        if not isinstance(header, dict) or not isinstance(payload, dict):
            raise OIDCTokenError("id_token 结构非法")
        if header.get("alg") != "RS256":
            raise OIDCTokenError("id_token 签名算法必须是 RS256")

        key = self._pick_signing_key(header.get("kid"))
        try:
            n = int.from_bytes(_b64d(str(key["n"])), "big")
            e = int.from_bytes(_b64d(str(key["e"])), "big")
        except Exception as exc:
            raise OIDCTokenError("JWKS 公钥解析失败") from exc
        signing_input = f"{h_b64}.{p_b64}".encode("ascii")
        if not rsa_verify_sha256(n, e, signing_input, signature):
            raise OIDCTokenError("id_token 签名校验失败")

        # 以下各项均以 discovery issuer 为准，防止伪造其他 issuer 的 token
        expected_issuer = (self.discovery().get("issuer") or self.issuer).rstrip("/")
        if str(payload.get("iss", "")).rstrip("/") != expected_issuer:
            raise OIDCTokenError("id_token issuer 不匹配")
        aud = payload.get("aud")
        aud_list = aud if isinstance(aud, list) else [aud]
        if self.client_id not in aud_list:
            raise OIDCTokenError("id_token 受众不匹配")
        now = time.time()
        if int(payload.get("exp", 0)) < now - ID_TOKEN_LEEWAY_SECONDS:
            raise OIDCTokenError("id_token 已过期")
        if payload.get("iat") and int(payload["iat"]) > now + ID_TOKEN_LEEWAY_SECONDS:
            raise OIDCTokenError("id_token 签发时间非法")
        if not hmac.compare_digest(str(payload.get("nonce", "")), nonce):
            raise OIDCTokenError("id_token nonce 不匹配")
        sub = str(payload.get("sub") or "").strip()
        if not sub:
            raise OIDCTokenError("id_token 缺少 sub")

        return OIDCClaims(
            sub=sub,
            username=username_from_claims(payload),
            email=str(payload.get("email") or ""),
            name=str(payload.get("name") or ""),
        )


def build_oidc_client() -> OIDCClient:
    """按当前配置构造 OIDC 客户端（测试 monkeypatch settings 后即生效）。"""
    return OIDCClient(
        issuer=settings.OIDC_ISSUER,
        client_id=settings.OIDC_CLIENT_ID,
        client_secret=settings.OIDC_CLIENT_SECRET,
        redirect_uri=settings.OIDC_REDIRECT_URI,
        scopes=settings.OIDC_SCOPES,
        timeout=settings.OIDC_HTTP_TIMEOUT_SECONDS,
    )


# ---------- 一次性 ticket：回调 → 前端换 token ----------
class InMemorySsoTicketStore:
    """进程内 ticket 表：一次性消费 + TTL，原型/单副本用。"""

    def __init__(self, ttl_seconds: int):
        self.ttl_seconds = ttl_seconds
        self._tickets: dict[str, tuple[float, dict]] = {}
        self._lock = threading.Lock()

    def issue(self, payload: dict, ttl_seconds: Optional[int] = None) -> str:
        ticket = secrets.token_urlsafe(32)
        expires = time.time() + (ttl_seconds or self.ttl_seconds)
        with self._lock:
            now = time.time()
            # 顺手清理过期条目，避免内存无限增长
            self._tickets = {k: v for k, v in self._tickets.items() if v[0] > now}
            self._tickets[ticket] = (expires, dict(payload))
        return ticket

    def consume(self, ticket: str) -> Optional[dict]:
        with self._lock:
            item = self._tickets.pop(ticket or "", None)
        if item is None:
            return None
        expires, payload = item
        if expires < time.time():
            return None
        return payload


class RedisSsoTicketStore:
    """Redis 版 ticket：多副本共享。后端跟随 RATE_LIMIT_BACKEND（生产为 redis）。"""

    def __init__(self, ttl_seconds: int, redis_url: Optional[str] = None):
        try:
            import redis  # 延迟导入：只有选 redis 后端才需要装
        except ImportError as exc:
            raise RuntimeError("RATE_LIMIT_BACKEND=redis 时 SSO ticket 需要 redis 包：pip install redis") from exc
        self.ttl_seconds = ttl_seconds
        self._client = redis.Redis.from_url(redis_url or settings.REDIS_URL)

    def issue(self, payload: dict, ttl_seconds: Optional[int] = None) -> str:
        ticket = secrets.token_urlsafe(32)
        self._client.setex(f"kb:sso:ticket:{ticket}",
                           ttl_seconds or self.ttl_seconds,
                           json.dumps(payload, ensure_ascii=False))
        return ticket

    def consume(self, ticket: str) -> Optional[dict]:
        key = f"kb:sso:ticket:{ticket or ''}"
        pipe = self._client.pipeline()
        pipe.get(key)
        pipe.delete(key)
        raw = pipe.execute()[0]
        if not raw:
            return None
        return json.loads(raw)


_sso_ticket_store = None


def get_sso_ticket_store():
    global _sso_ticket_store
    if _sso_ticket_store is None:
        ttl = settings.SSO_TICKET_TTL_SECONDS
        if settings.RATE_LIMIT_BACKEND == "redis":
            _sso_ticket_store = RedisSsoTicketStore(ttl_seconds=ttl)
        else:
            _sso_ticket_store = InMemorySsoTicketStore(ttl_seconds=ttl)
    return _sso_ticket_store


def _reset_sso_ticket_store() -> None:
    """仅供测试：清空 ticket store 单例。"""
    global _sso_ticket_store
    _sso_ticket_store = None
