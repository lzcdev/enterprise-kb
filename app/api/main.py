"""FastAPI 服务层：把 RAG 能力暴露成 HTTP 接口。

启动：
    .venv/bin/python -m uvicorn app.api.main:app --reload
然后访问 http://127.0.0.1:8000/docs 看 Swagger 文档并直接调试。

为什么用 FastAPI？
- 原生 pydantic 校验：Question/Answer 模型直接当请求/响应体，类型错了自动 422。
- 自动生成 OpenAPI/Swagger 文档，前后端联调成本低。
- 异步友好，适合 LLM 这种慢 IO（本项目先用同步演示，生产可转 async）。

生产化改造（波次 0）：
- 租户身份从 JWT 解析，不再信请求体里的 tenant_id（堵越权漏洞）。
- 输入校验：长度 + 疑似注入检测。
- 每个请求生成 trace_id，全链路日志可串联。
"""
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.agent.factory import build_agent
from app.config import demo_token_issuer_enabled, settings, validate_runtime
from app.models import Answer, Question
from app.services.document_service import DocumentService, build_document_store
from app.services.ingest_tasks import IngestPipeline
from app.observability.tracing import get_trace_id, log_event, new_trace_id
from app.rag_service import RAGService
from app.security.audit import record_audit
from app.security.auth import TokenError, TokenPayload, issue_token, verify_token
from app.security.email_tokens import (
    PURPOSE_EMAIL_VERIFY,
    PURPOSE_PASSWORD_RESET,
    consume_email_token,
    issue_email_token,
    peek_email_token,
)
from app.security.mailer import get_mailer
from app.security.mfa import DIGITS, PERIOD_SECONDS, provisioning_uri
from app.security.refresh_tokens import InvalidRefreshTokenError, get_refresh_service
from app.security.oidc import (
    OIDCError,
    OIDCStateError,
    build_oidc_client,
    create_sso_state,
    get_sso_ticket_store,
    pkce_challenge,
    verify_sso_state,
)
from app.security.passwords import PasswordPolicyError, validate_password_policy
from app.security.ratelimit import (
    get_email_limiter,
    get_limiter,
    get_login_limiter,
    get_mfa_limiter,
)
from app.security.users import (
    ExternalAccountError,
    InvalidCredentialsError,
    InvalidMfaCodeError,
    LastAdminError,
    MfaError,
    SsoAccountConflictError,
    SsoProvisioningDisabledError,
    UserError,
    UserExistsError,
    UserNotFoundError,
    get_user_service,
)
from app.security.validation import ValidationError, validate_question
from app.tenancy.registry import (
    QuotaExceededError, SourceTypeNotAllowedError,
    TenantNotFoundError, TenantSuspendedError,
)

@asynccontextmanager
async def lifespan(application: FastAPI):
    """启动自检：把 validate_runtime 从"只有 verify_local 调"提升为服务启动门禁。

    prototype 档允许带问题启动（原型/测试零依赖，缺重依赖只是警告）；
    生产档一旦配置不一致或命中安全红线（默认密钥/demo 签发/关闭鉴权）直接 fail-fast，
    避免"带着可被伪造身份的服务上线"。
    """
    problems = validate_runtime()
    if problems:
        detail = "; ".join(problems)
        log_event("startup_check", tier=settings.TIER, passed=False, problems=detail)
        if settings.TIER != "prototype":
            raise RuntimeError(f"启动自检未通过 [{settings.TIER}]: {detail}")
    else:
        log_event("startup_check", tier=settings.TIER, passed=True)
    yield


app = FastAPI(
    title="企业知识库问答 API",
    description="多租户 RAG 问答服务：检索 → 重排 → 生成 → 溯源",
    version="0.2.0",
    lifespan=lifespan,
)

# 鉴权开关与 demo 签发开关统一由 config 管理，避免 os.getenv 与 settings 两个真相源。
# 默认：鉴权开启（secure by default）；demo 签发仅 prototype 档开启。
AUTH_ENABLED = settings.AUTH_ENABLED
DEMO_TOKEN_ISSUER = demo_token_issuer_enabled()

# 服务单例：避免每个请求重建 embedder/store（生产用依赖注入 + 连接池）
# enforce_tenant=True：外部 HTTP 请求是不可信输入，必须强制校验租户身份
_service = RAGService(enforce_tenant=True)
# Agent 复用同一个 RAGService 实例（也就复用了它的索引/租户校验）。
# 单例是刻意的：会话记忆必须在进程内跨请求存活，否则"多轮"无从谈起。
_agent = build_agent(_service)

# 文档管理服务：元数据默认落 data/uploads/documents.json（轻量持久化）；
# 与 RAGService 共享同一个 retriever 实例，上传的向量才进当前服务的库。
_doc_store = build_document_store()
_doc_service = DocumentService(
    retriever=_service.retriever, registry=_service.registry, store=_doc_store)
# W1：异步建库管道。build_fn 指向文档服务的异步建库入口，共用同一套建库核心。
_ingest_pipeline = IngestPipeline(build_fn=_doc_service.ingest_async_build)


# ===== 反馈存储：用户点"有用/没用"落到本地 JSON，供评测看板统计 =====
class FeedbackRecord(BaseModel):
    question: str
    answer: str
    useful: bool
    sources: list[dict] = []
    trace_id: str = ""


_FEEDBACK_PATH = settings.DATA_DIR / "eval" / "feedback.jsonl"


def _append_feedback(record: FeedbackRecord) -> None:
    _FEEDBACK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(_FEEDBACK_PATH, "a", encoding="utf-8") as fh:
        fh.write(record.model_dump_json() + "\n")


def _read_feedback() -> list[dict]:
    if not _FEEDBACK_PATH.exists():
        return []
    out = []
    for line in _FEEDBACK_PATH.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue  # 单行损坏不影响整批
    return out


@app.middleware("http")
async def trace_middleware(request: Request, call_next):
    """每个 HTTP 请求生成 trace_id，响应头回传，方便前端报障时提供。"""
    tid = new_trace_id()
    response = await call_next(request)
    response.headers["X-Trace-Id"] = tid
    return response


@app.middleware("http")
async def strip_api_prefix(request: Request, call_next):
    """统一前端的 /api 前缀：让开发态与生产态共用一套路由。

    为什么必须做：
    - 前端 axios/fetch 的 baseURL 写死为 /api（见 client.ts / chat.ts）；
    - 开发态 Vite proxy 会 rewrite 掉 /api，后端收到裸路径；
    - 生产态 FastAPI 同源托管 dist，没有 proxy，请求带 /api 直达后端。
    若不归一化，生产态的 /api/auth/token 会被 SPA 的 GET 兜底匹配成 405，
    /api/health 会返回 index.html（text/html）导致前端 JSON 解析崩溃——
    这就是"点击登录报 Method not allowed"的根因之一。

    实现上直接改 ASGI scope 的 path（路由匹配用的就是它），raw_path 不影响路由。
    注意本中间件注册在 trace_middleware 之后，Starlette 后注册者先执行，
    因此 trace 日志里记录的也是归一化后的路径。
    """
    path = request.scope.get("path", "")
    if path.startswith("/api/"):
        request.scope["path"] = path[4:]  # /api/auth/token -> /auth/token
    return await call_next(request)


def bootstrap_demo_index() -> int:
    """演示 demo：启动时把测试手册灌进服务自己的库实例。

    生产环境不要这么做——正式索引由离线建库流水线写入持久化向量库（Chroma/Milvus），
    API 只负责读。这里是为了让 memory 档（进程内、不共享）的 /ask 开箱可用。
    """
    from app.factory import active_namespace, get_parser
    from app.ingestion.splitter import RecursiveSplitter, section_to_chunks
    from app.interfaces import VectorRecord

    embedder = _service.retriever.embedder
    store = _service.retriever.store
    namespace = active_namespace()
    sections = get_parser().parse("data/测试产品手册.md")
    chunks = []
    for sec in sections:
        chunks.extend(section_to_chunks(sec, RecursiveSplitter(chunk_size=150, overlap=20)))
    vectors = embedder.embed([c.text for c in chunks])
    store.create_namespace(namespace, embedder.dimension)
    store.upsert(namespace, [
        VectorRecord(
            id=c.chunk_id, vector=v, text=c.text,
            metadata={
                "embedding_model": embedder.model_id, "tenant_id": "default",
                "doc_id": c.meta.doc_id, "filename": c.meta.filename,
                "page": c.meta.page, "title_path": c.meta.title_path,
            },
        )
        for c, v in zip(chunks, vectors)
    ])
    return len(chunks)


# 仅在 memory 档自动灌 demo 数据；持久化档由离线流水线建库，不在此处理
if settings.VECTORSTORE_BACKEND == "memory":
    bootstrap_demo_index()


# ===== 身份依赖：FastAPI 的 Depends 机制，把鉴权逻辑统一在一个地方 =====
def get_current_tenant(authorization: Optional[str] = Header(None)) -> TokenPayload:
    """从 Authorization: Bearer <token> 解析租户身份。

    这就是修掉越权漏洞的关键：tenant_id 来自服务端签发的 token，
    客户端改请求体里的 tenant_id 完全无效。
    """
    if not AUTH_ENABLED:
        # 仅演示 demo：关闭鉴权时默认落入 default 租户，并在日志里标记（避免误用不知情）
        return TokenPayload(tenant_id="default", exp=0, role="admin")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="缺少 Bearer token",
                            headers={"WWW-Authenticate": "Bearer"})
    token = authorization[len("Bearer "):].strip()
    try:
        payload = verify_token(token)
    except TokenError as exc:
        raise HTTPException(status_code=401, detail=str(exc),
                            headers={"WWW-Authenticate": "Bearer"}) from exc

    # MFA 挑战凭证（purpose=mfa）只能去 /auth/mfa/verify 换 access token，不能直接访问业务接口
    if payload.purpose != "access":
        raise HTTPException(status_code=401, detail="token 类型不允许访问该接口",
                            headers={"WWW-Authenticate": "Bearer"})

    # 账号密码登录签发的 token 带 sub：每次请求回查账号表，确认账号仍 active
    # 且 token_version 未变（改密/重置密码/停用后旧 token 立即失效），并以库里的
    # tenant_id/role 为准（管理员改角色也立即生效）。演示/历史 token 没有 sub，保持原样。
    if payload.username:
        user = get_user_service().get(payload.username)
        if (user is None or user.status != "active"
                or user.token_version != payload.token_version):
            raise HTTPException(
                status_code=401,
                detail="账号状态已变更，请重新登录",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return TokenPayload(
            tenant_id=user.tenant_id, exp=payload.exp, role=user.role,
            username=user.username, token_version=user.token_version,
        )
    return payload


def require_admin(identity: TokenPayload = Depends(get_current_tenant)) -> TokenPayload:
    """管理接口专用：要求 token 的 role=admin。普通 user token 访问返回 403。"""
    if identity.role != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return identity


def rate_limit(identity: TokenPayload = Depends(get_current_tenant)) -> None:
    """消耗 LLM 的接口限流依赖：按 token 里的 tenant_id 分桶，超限返回 429。

    只挂在 /ask、/ask/stream、/agent/chat 这三个真正烧钱的接口上；
    文档管理等轻量接口不限流。鉴权先跑（Depends 链），拿不到身份就轮不到限流。
    """
    if not settings.RATE_LIMIT_ENABLED:
        return
    if not get_limiter().allow(identity.tenant_id):
        log_event("rate_limited", tenant_id=identity.tenant_id)
        raise HTTPException(status_code=429, detail="请求过于频繁，请稍后再试")


class TokenRequest(BaseModel):
    """demo 签发请求。生产换成真实登录（账号密码/SSO/企业微信扫码）。"""
    tenant_id: str
    role: str = "user"


@app.post("/auth/token")
def create_demo_token(req: TokenRequest):
    """演示用 token 签发接口——仅 DEMO_TOKEN_ISSUER=true 时开放。

    生产必须关掉这个接口，换成真正的登录逻辑：校验凭证后从账号归属关系里
    取 tenant_id 签发，绝不能让调用方自己指定任意 tenant_id，否则等于没鉴权。
    """
    if not DEMO_TOKEN_ISSUER:
        raise HTTPException(status_code=404, detail="未启用 demo 签发接口")
    # demo 档仍允许按需签发 admin（原型/测试需要），但每次签发必留审计日志：
    # 一旦有人在生产误开此接口，签发行为可从日志追溯。
    token = issue_token(req.tenant_id, role=req.role)
    log_event("demo_token_issued", tenant_id=req.tenant_id, role=req.role)
    return {"access_token": token, "token_type": "bearer", "tenant_id": req.tenant_id}


# ===== 账号密码登录（真实身份体系的起点）=====
class LoginRequest(BaseModel):
    username: str
    password: str


class ChangePasswordRequest(BaseModel):
    old_password: str
    new_password: str


class CreateUserRequest(BaseModel):
    username: str
    password: str
    tenant_id: str = "default"
    role: str = "user"
    email: str = ""


class UpdateUserRequest(BaseModel):
    role: Optional[str] = None
    status: Optional[str] = None


class ResetPasswordRequest(BaseModel):
    new_password: str


def _client_ip(request: Request) -> str:
    """取直连对端 IP。不信任 X-Forwarded-For（可伪造），部署在反代后应让反代重写。"""
    return request.client.host if request.client else "unknown"


def _access_payload(user) -> dict:
    """access token 身份报文：tenant_id/role 全部来自账号记录。"""
    token = issue_token(
        user.tenant_id, role=user.role, username=user.username,
        token_version=user.token_version,
    )
    return {
        "access_token": token,
        "token_type": "bearer",
        "expires_in": settings.ACCESS_TOKEN_TTL_SECONDS,
        "username": user.username,
        "tenant_id": user.tenant_id,
        "role": user.role,
    }


def _issue_session(user) -> dict:
    """建立完整登录会话：短期 access token + 可轮换 refresh token。"""
    refresh_token, refresh_expires_in = get_refresh_service().issue(user)
    return {
        **_access_payload(user),
        "refresh_token": refresh_token,
        "refresh_expires_in": refresh_expires_in,
    }


@app.post("/auth/login")
def login(req: LoginRequest, request: Request):
    """账号密码登录：校验通过后签发带账号身份的 JWT。

    做对了几件事：
    - 用户名/密码错误统一返回 401 同一文案，不泄露"账号是否存在"；
    - 按 IP + 用户名限流，挡住最简单的撞库/爆破（多副本走 Redis）；
    - token 里的 tenant_id/role 来自账号记录，客户端无法自报；
    - 账号被停用或租户被禁用时拒绝登录（租户禁用的异常由全局 handler 映射）。
    """
    raw_name = (req.username or "").strip().lower()
    ip = _client_ip(request)
    if not get_login_limiter().allow(f"{ip}:{raw_name}"):
        log_event("login_rate_limited", username=raw_name, ip=ip)
        record_audit("login_failed", actor=raw_name, target=raw_name, ip=ip,
                     outcome="denied", reason="rate_limited")
        raise HTTPException(status_code=429, detail="登录尝试过于频繁，请稍后再试")
    try:
        user = get_user_service().authenticate(req.username, req.password)
    except InvalidCredentialsError as exc:
        log_event("login_failed", username=raw_name, ip=ip)
        record_audit("login_failed", actor=raw_name, target=raw_name, ip=ip,
                     outcome="failure", reason="bad_credentials")
        raise HTTPException(
            status_code=401, detail="用户名或密码错误",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    _service.registry.require_active(user.tenant_id)
    if user.mfa_enabled:
        # 第一阶段只发短期 mfa_token（purpose=mfa）：没有 access token，完成二次验证后才签发
        mfa_token = issue_token(
            user.tenant_id, role=user.role, username=user.username,
            token_version=user.token_version, purpose="mfa",
            ttl=settings.MFA_CHALLENGE_TTL_SECONDS,
        )
        log_event("login_mfa_challenge", username=user.username, tenant_id=user.tenant_id)
        record_audit("login_mfa_challenge", actor=user.username, target=user.username,
                     tenant_id=user.tenant_id, ip=ip)
        return {"mfa_required": True, "mfa_token": mfa_token}
    log_event("login_success", username=user.username,
              tenant_id=user.tenant_id, role=user.role)
    record_audit("login_success", actor=user.username, target=user.username,
                 tenant_id=user.tenant_id, ip=ip, role=user.role)
    return _issue_session(user)


class MfaVerifyRequest(BaseModel):
    mfa_token: str
    code: str


@app.post("/auth/mfa/verify")
def verify_mfa_login(req: MfaVerifyRequest, request: Request):
    """登录第二步：用 mfa_token + 动态码（或恢复码）换取 access token。

    - mfa_token 必须 purpose=mfa 且签名/过期校验通过；
    - 回查账号状态与 token_version：账号停用或期间改密，旧 mfa_token 立即失效；
    - 限流按 IP + 用户名，挡住 6 位数字码的在线穷举；
    - 校验失败统一文案，不区分"码过期/重放/恢复码无效"。
    """
    try:
        payload = verify_token(req.mfa_token)
    except TokenError as exc:
        raise HTTPException(status_code=401, detail="mfa_token 无效或已过期",
                            headers={"WWW-Authenticate": "Bearer"}) from exc
    if payload.purpose != "mfa" or not payload.username:
        raise HTTPException(status_code=401, detail="mfa_token 无效或已过期",
                            headers={"WWW-Authenticate": "Bearer"})
    ip = _client_ip(request)
    if not get_mfa_limiter().allow(f"{ip}:{payload.username}"):
        log_event("mfa_rate_limited", username=payload.username, ip=ip)
        record_audit("mfa_verify_failed", actor=payload.username,
                     target=payload.username, ip=ip, outcome="denied",
                     reason="rate_limited")
        raise HTTPException(status_code=429, detail="验证尝试过于频繁，请稍后再试")
    service = get_user_service()
    user = service.get(payload.username)
    if (user is None or user.status != "active"
            or user.token_version != payload.token_version):
        raise HTTPException(status_code=401, detail="mfa_token 无效或已过期",
                            headers={"WWW-Authenticate": "Bearer"})
    try:
        user = service.verify_mfa(payload.username, req.code)
    except (InvalidMfaCodeError, MfaError) as exc:
        log_event("mfa_failed", username=payload.username, ip=ip)
        record_audit("mfa_verify_failed", actor=payload.username,
                     target=payload.username, ip=ip, outcome="failure",
                     reason="invalid_code")
        raise HTTPException(status_code=401, detail="验证码不正确或已过期") from exc
    _service.registry.require_active(user.tenant_id)
    log_event("mfa_login_success", username=user.username, tenant_id=user.tenant_id)
    record_audit("login_success", actor=user.username, target=user.username,
                 tenant_id=user.tenant_id, ip=ip, role=user.role, mfa=True)
    return _issue_session(user)


class RefreshRequest(BaseModel):
    refresh_token: str = ""


@app.post("/auth/refresh")
def refresh_session(req: RefreshRequest, request: Request):
    """用 refresh token 轮换新会话：旧 refresh token 立刻作废，返回新的 access + refresh。

    - 已轮换过的 token 再次出现视为重放：吊销整条会话家族并记录审计；
    - 账号停用/改密后 token_version 变化，旧 refresh token 一并失效；
    - 账号或租户状态实时校验，与 access token 同一套边界。
    """
    ip = _client_ip(request)
    try:
        user, refresh_token, refresh_expires_in = get_refresh_service().rotate(
            req.refresh_token, get_user_service())
    except InvalidRefreshTokenError as exc:
        record_audit(
            "refresh_reuse_detected" if exc.reused else "refresh_failed",
            actor=exc.username, target=exc.username, ip=ip,
            outcome="denied" if exc.reused else "failure", reason=str(exc),
        )
        raise HTTPException(
            status_code=401, detail=str(exc),
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    _service.registry.require_active(user.tenant_id)
    payload = {
        **_access_payload(user),
        "refresh_token": refresh_token,
        "refresh_expires_in": refresh_expires_in,
    }
    record_audit("token_refreshed", actor=user.username, target=user.username,
                 tenant_id=user.tenant_id, ip=ip)
    return payload


class LogoutRequest(BaseModel):
    refresh_token: str = ""


@app.post("/auth/logout")
def logout(req: LogoutRequest, request: Request):
    """退出登录：吊销 refresh token 所属的整个会话家族。幂等——token 不存在也返回 ok。"""
    username = get_refresh_service().revoke(req.refresh_token)
    if username:
        record_audit("logout", actor=username, target=username, ip=_client_ip(request))
    return {"ok": True}


@app.get("/auth/me")
def auth_me(identity: TokenPayload = Depends(get_current_tenant)):
    """当前登录身份（前端刷新页面后可据此校验 token 是否仍有效）。"""
    user = get_user_service().get(identity.username) if identity.username else None
    return {
        "username": identity.username,
        "tenant_id": identity.tenant_id,
        "role": identity.role,
        "exp": identity.exp,
        "mfa_enabled": bool(user.mfa_enabled) if user else False,
        "auth_source": user.auth_source if user else "",
        "email": user.email if user else "",
        "email_verified": bool(user.email_verified) if user else False,
    }


@app.post("/auth/change-password")
def change_password(req: ChangePasswordRequest, request: Request,
                    identity: TokenPayload = Depends(get_current_tenant)):
    """自助改密：校验原密码 → 写新哈希 → token_version+1 使旧 token 失效。

    返回新会话（access + refresh token），前端替换后当前会话可无缝继续，不需要重新登录。
    """
    if not identity.username:
        raise HTTPException(status_code=400, detail="当前 token 未绑定账号，无法修改密码")
    try:
        user = get_user_service().change_password(
            identity.username, req.old_password, req.new_password)
    except InvalidCredentialsError as exc:
        record_audit("password_change_failed", actor=identity.username,
                     target=identity.username, tenant_id=identity.tenant_id,
                     ip=_client_ip(request), outcome="failure")
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PasswordPolicyError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ExternalAccountError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except UserNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    record_audit("password_changed", actor=user.username, target=user.username,
                 tenant_id=user.tenant_id, ip=_client_ip(request))
    return {"ok": True, **_issue_session(user)}


# ===== MFA 管理（自助绑定 / 启用 / 关闭）=====
class MfaEnableRequest(BaseModel):
    code: str


class MfaDisableRequest(BaseModel):
    password: str
    code: str


def _require_account(identity: TokenPayload) -> str:
    if not identity.username:
        raise HTTPException(status_code=400, detail="当前 token 未绑定账号")
    return identity.username


@app.post("/auth/mfa/setup")
def mfa_setup(identity: TokenPayload = Depends(get_current_tenant)):
    """第一步：生成待验证的 TOTP 密钥与 otpauth URI（此时尚未启用）。

    密钥只在这次响应里返回并写入账号的 pending 字段；未完成 enable 前登录不受影响。
    """
    if not settings.MFA_ENABLED:
        raise HTTPException(status_code=404, detail="未开启 MFA")
    username = _require_account(identity)
    try:
        user, secret = get_user_service().begin_mfa_setup(username)
    except UserNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (MfaError, ExternalAccountError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    record_audit("mfa_setup_started", actor=user.username, target=user.username,
                 tenant_id=user.tenant_id)
    return {
        "secret": secret,
        "otpauth_uri": provisioning_uri(secret, user.username, issuer=settings.MFA_ISSUER),
        "issuer": settings.MFA_ISSUER,
        "digits": DIGITS,
        "period": PERIOD_SECONDS,
    }


@app.post("/auth/mfa/enable")
def mfa_enable(req: MfaEnableRequest,
               identity: TokenPayload = Depends(get_current_tenant)):
    """第二步：提交验证器当前的 6 位码确认绑定；成功后一次性返回恢复码。

    启用会让 token_version+1（旧 token 失效），响应里带新 access_token 供当前会话替换。
    """
    if not settings.MFA_ENABLED:
        raise HTTPException(status_code=404, detail="未开启 MFA")
    username = _require_account(identity)
    try:
        user, recovery_codes = get_user_service().enable_mfa(username, req.code)
    except InvalidMfaCodeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (MfaError, ExternalAccountError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except UserNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    record_audit("mfa_enabled", actor=user.username, target=user.username,
                 tenant_id=user.tenant_id)
    return {"ok": True, "recovery_codes": recovery_codes, **_issue_session(user)}


@app.post("/auth/mfa/disable")
def mfa_disable(req: MfaDisableRequest,
                identity: TokenPayload = Depends(get_current_tenant)):
    """关闭 MFA：需要当前密码 + 动态码（或恢复码）双重确认，防止会话被劫持后直接解绑。"""
    username = _require_account(identity)
    try:
        user = get_user_service().disable_mfa(username, req.password, req.code)
    except (InvalidCredentialsError, InvalidMfaCodeError, MfaError,
            ExternalAccountError) as exc:
        record_audit("mfa_disable_failed", actor=identity.username,
                     target=identity.username, tenant_id=identity.tenant_id,
                     outcome="failure", reason=str(exc))
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except UserNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    record_audit("mfa_disabled", actor=user.username, target=user.username,
                 tenant_id=user.tenant_id)
    return {"ok": True, **_issue_session(user)}


# ===== 企业 SSO（OIDC Authorization Code + PKCE）=====
class SsoExchangeRequest(BaseModel):
    ticket: str


def _sso_error_redirect(code: str) -> RedirectResponse:
    base = settings.FRONTEND_BASE_URL.rstrip("/")
    return RedirectResponse(f"{base}/login?sso_error={code}", status_code=302)


@app.get("/auth/sso/config")
def sso_config():
    """登录页用：是否启用 SSO 与按钮文案。公开接口，不泄露 IdP 细节。"""
    return {"enabled": bool(settings.OIDC_ENABLED),
            "provider": settings.OIDC_PROVIDER_NAME}


@app.get("/auth/sso/login")
def sso_login(next: str = "/chat"):
    """发起 SSO：生成签名 state / nonce / PKCE，302 跳转到 IdP 授权页。"""
    if not settings.OIDC_ENABLED:
        raise HTTPException(status_code=404, detail="未启用 SSO")
    client = build_oidc_client()
    state, payload = create_sso_state(next)
    url = client.authorization_url(
        state=state,
        nonce=payload["nonce"],
        code_challenge=pkce_challenge(payload["verifier"]),
    )
    log_event("sso_login_started", issuer=client.issuer)
    return RedirectResponse(url, status_code=302)


@app.get("/auth/sso/callback")
def sso_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    """IdP 回调：校验 state → 换 token → 验 id_token → 映射/创建本地账号 → 一次性 ticket。

    任何失败都 302 回前端登录页并带 sso_error 错误码（具体原因只写服务端日志 + 审计）。
    """
    if not settings.OIDC_ENABLED:
        raise HTTPException(status_code=404, detail="未启用 SSO")
    ip = _client_ip(request)
    if error:
        log_event("sso_callback_error", provider_error=error[:80])
        record_audit("sso_login_failed", ip=ip, outcome="failure",
                     reason="provider_denied")
        return _sso_error_redirect("provider_denied")
    try:
        payload = verify_sso_state(state)
    except OIDCStateError as exc:
        log_event("sso_state_invalid", error=str(exc))
        record_audit("sso_login_failed", ip=ip, outcome="failure",
                     reason="invalid_state")
        return _sso_error_redirect("invalid_state")
    if not code:
        return _sso_error_redirect("missing_code")

    client = build_oidc_client()
    try:
        tokens = client.exchange_code(code, payload["verifier"])
        claims = client.validate_id_token(tokens["id_token"], nonce=payload["nonce"])
    except OIDCError as exc:
        log_event("sso_token_failed", error=str(exc))
        record_audit("sso_login_failed", ip=ip, outcome="failure",
                     reason="token_failed")
        return _sso_error_redirect("token_failed")

    try:
        user = get_user_service().get_or_create_sso_user(
            auth_source="oidc", subject=claims.sub, username=claims.username,
            email=claims.email, tenant_id=settings.OIDC_DEFAULT_TENANT,
        )
        _service.registry.require_active(user.tenant_id)
    except (SsoAccountConflictError, SsoProvisioningDisabledError) as exc:
        log_event("sso_provision_rejected", error=str(exc))
        record_audit("sso_login_failed", actor=claims.username,
                     target=claims.username, ip=ip, outcome="failure",
                     reason="account_conflict")
        return _sso_error_redirect("account_conflict")
    except (UserError, TenantNotFoundError, TenantSuspendedError) as exc:
        log_event("sso_account_rejected", error=str(exc))
        record_audit("sso_login_failed", actor=claims.username,
                     target=claims.username, ip=ip, outcome="denied",
                     reason="account_disabled")
        return _sso_error_redirect("account_disabled")
    except ValueError:
        log_event("sso_account_rejected", error="invalid username from claims")
        record_audit("sso_login_failed", ip=ip, outcome="failure",
                     reason="invalid_username")
        return _sso_error_redirect("account_conflict")
    if user.status != "active":
        return _sso_error_redirect("account_disabled")

    session = _issue_session(user)
    ticket = get_sso_ticket_store().issue({**session, "next": payload.get("next", "/chat")})
    log_event("sso_login_success", username=user.username, tenant_id=user.tenant_id)
    record_audit("sso_login_success", actor=user.username, target=user.username,
                 tenant_id=user.tenant_id, ip=ip, role=user.role)
    base = settings.FRONTEND_BASE_URL.rstrip("/")
    return RedirectResponse(f"{base}/sso/callback?ticket={ticket}", status_code=302)


@app.post("/auth/sso/exchange")
def sso_exchange(req: SsoExchangeRequest):
    """前端用一次性 ticket 换 access token（ticket 短期有效、用一次即作废）。"""
    data = get_sso_ticket_store().consume(req.ticket)
    if data is None:
        raise HTTPException(status_code=400, detail="ticket 无效或已过期，请重新登录")
    return data


# ===== 邮箱验证与找回密码 =====
def _frontend_link(path: str, token: str) -> str:
    return f"{settings.FRONTEND_BASE_URL.rstrip('/')}{path}?token={token}"


def _send_password_reset_email(user) -> None:
    """签发一次性重置 token 并发邮件；发送失败只记日志（不向调用方泄露账号是否存在）。"""
    token = issue_email_token(
        PURPOSE_PASSWORD_RESET, user.username, user.email, user.token_version)
    link = _frontend_link("/reset-password", token)
    minutes = max(1, settings.EMAIL_TOKEN_TTL_SECONDS // 60)
    text = (
        f"你好 {user.username}：\n\n"
        f"我们收到了重置企业知识库账号密码的请求。请在 {minutes} 分钟内打开下面的链接设置新密码：\n"
        f"{link}\n\n"
        "如果这不是你本人的操作，请忽略本邮件，你的密码不会改变。\n"
    )
    try:
        get_mailer().send(user.email, "企业知识库 - 重置密码", text)
    except Exception as exc:  # noqa: BLE001 - 邮件服务故障不影响接口通用响应
        log_event("email_send_failed", to=user.email, error=str(exc)[:200])


def _send_email_verification(user) -> None:
    """签发邮箱验证 token 并发确认邮件。"""
    token = issue_email_token(
        PURPOSE_EMAIL_VERIFY, user.username, user.email, user.token_version)
    link = _frontend_link("/verify-email", token)
    text = (
        f"你好 {user.username}：\n\n"
        "请打开下面的链接完成企业知识库账号的邮箱验证：\n"
        f"{link}\n\n"
        "如果这不是你本人的操作，请忽略本邮件。\n"
    )
    try:
        get_mailer().send(user.email, "企业知识库 - 验证邮箱", text)
    except Exception as exc:  # noqa: BLE001
        log_event("email_send_failed", to=user.email, error=str(exc)[:200])


class EmailUpdateRequest(BaseModel):
    email: str
    password: str = ""


class EmailTokenRequest(BaseModel):
    token: str = ""


class ForgotPasswordRequest(BaseModel):
    identifier: str = ""


class CompleteResetRequest(BaseModel):
    token: str
    new_password: str


@app.get("/auth/options")
def auth_options():
    """登录页公开配置：是否启用 SSO / 找回密码（不暴露 IdP 或 SMTP 细节）。"""
    return {
        "sso_enabled": bool(settings.OIDC_ENABLED),
        "sso_provider": settings.OIDC_PROVIDER_NAME,
        "password_reset_enabled": bool(settings.PASSWORD_RESET_ENABLED),
    }


@app.post("/auth/email")
def update_email(req: EmailUpdateRequest, request: Request,
                 identity: TokenPayload = Depends(get_current_tenant)):
    """绑定 / 修改邮箱：必须校验当前密码；修改后需重新验证，并发送确认邮件。"""
    username = _require_account(identity)
    ip = _client_ip(request)
    try:
        user = get_user_service().set_email(username, req.email, req.password)
    except (InvalidCredentialsError, ExternalAccountError, UserError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except UserNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    record_audit("email_changed", actor=username, target=username,
                 tenant_id=identity.tenant_id, ip=ip, email=user.email)
    sent = False
    if user.email and get_email_limiter().allow(f"email-change:{ip}"):
        _send_email_verification(user)
        sent = True
    return {"ok": True, "email": user.email, "email_verified": user.email_verified,
            "verification_sent": sent}


@app.post("/auth/email/verify-request")
def request_email_verification(request: Request,
                               identity: TokenPayload = Depends(get_current_tenant)):
    """重新发送邮箱验证邮件（限流按 IP）。"""
    username = _require_account(identity)
    ip = _client_ip(request)
    if not get_email_limiter().allow(f"verify:{ip}"):
        record_audit("email_verification_requested", actor=username, target=username,
                     ip=ip, outcome="denied", reason="rate_limited")
        raise HTTPException(status_code=429, detail="请求过于频繁，请稍后再试")
    user = get_user_service().get(username)
    if user is None:
        raise HTTPException(status_code=404, detail="账号不存在")
    if not user.email:
        raise HTTPException(status_code=400, detail="请先绑定邮箱")
    if user.email_verified:
        return {"ok": True, "email": user.email, "email_verified": True,
                "verification_sent": False}
    _send_email_verification(user)
    record_audit("email_verification_requested", actor=username, target=username,
                 tenant_id=user.tenant_id, ip=ip)
    return {"ok": True, "email": user.email, "email_verified": False,
            "verification_sent": True}


@app.post("/auth/email/verify")
def verify_email(req: EmailTokenRequest, request: Request):
    """消费邮箱验证 token：一次性有效，改过邮箱则旧链接作废。"""
    ip = _client_ip(request)
    record = consume_email_token(PURPOSE_EMAIL_VERIFY, req.token)
    if record is None:
        record_audit("email_verify_failed", ip=ip, outcome="failure",
                     reason="invalid_token")
        raise HTTPException(status_code=400, detail="验证链接无效或已过期，请重新发送")
    try:
        user = get_user_service().mark_email_verified(record.username, record.email)
    except (UserError, UserNotFoundError) as exc:
        record_audit("email_verify_failed", target=record.username, ip=ip,
                     outcome="failure", reason="stale_token")
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    record_audit("email_verified", actor=user.username, target=user.username,
                 tenant_id=user.tenant_id, ip=ip)
    return {"ok": True, "email": user.email, "email_verified": True}


@app.post("/auth/forgot-password")
def forgot_password(req: ForgotPasswordRequest, request: Request):
    """申请重置密码：无论账号/邮箱是否存在都返回同一文案，避免账号枚举。"""
    if not settings.PASSWORD_RESET_ENABLED:
        raise HTTPException(status_code=404, detail="未开启找回密码")
    ip = _client_ip(request)
    identifier = (req.identifier or "").strip()
    generic = {"ok": True, "message": "如果账号存在且已绑定邮箱，重置邮件已发送，请查收"}
    if not get_email_limiter().allow(f"forgot:{ip}"):
        log_event("password_reset_rate_limited", ip=ip)
        record_audit("password_reset_requested", target=identifier[:64], ip=ip,
                     outcome="denied", reason="rate_limited")
        return generic
    user = get_user_service().find_by_identifier(identifier)
    if user is None or user.status != "active" or not user.email:
        record_audit("password_reset_requested", target=identifier[:64], ip=ip,
                     outcome="failure", reason="no_resettable_account")
        return generic
    _send_password_reset_email(user)
    record_audit("password_reset_requested", actor=user.username, target=user.username,
                 tenant_id=user.tenant_id, ip=ip)
    return generic


@app.post("/auth/reset-password")
def complete_password_reset(req: CompleteResetRequest, request: Request):
    """用邮件里的一次性 token 设置新密码：口令策略不通过不烧 token；成功后全部旧会话失效。"""
    if not settings.PASSWORD_RESET_ENABLED:
        raise HTTPException(status_code=404, detail="未开启找回密码")
    ip = _client_ip(request)
    service = get_user_service()
    record = peek_email_token(PURPOSE_PASSWORD_RESET, req.token)
    if record is None:
        record_audit("password_reset_failed", ip=ip, outcome="failure",
                     reason="invalid_token")
        raise HTTPException(status_code=400, detail="重置链接无效或已过期，请重新申请")
    user = service.get(record.username)
    if (user is None or user.status != "active" or user.auth_source != "local"
            or user.token_version != record.token_version
            or user.email.lower() != record.email.lower()):
        # 链接签发后账号改过密码 / 邮箱或被停用：旧链接作废
        record_audit("password_reset_failed", target=record.username,
                     tenant_id=user.tenant_id if user else "", ip=ip,
                     outcome="failure", reason="stale_token")
        raise HTTPException(status_code=400, detail="重置链接无效或已过期，请重新申请")
    try:
        validate_password_policy(req.new_password, username=user.username)
    except PasswordPolicyError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if consume_email_token(PURPOSE_PASSWORD_RESET, req.token) is None:
        record_audit("password_reset_failed", target=record.username, ip=ip,
                     outcome="failure", reason="token_already_used")
        raise HTTPException(status_code=400, detail="重置链接无效或已过期，请重新申请")
    user = service.reset_password(user.username, req.new_password)
    record_audit("password_reset_completed", actor=user.username, target=user.username,
                 tenant_id=user.tenant_id, ip=ip)
    return {"ok": True, "message": "密码已重置，请使用新密码登录"}


# ===== 安全审计查询（管理员）=====
@app.get("/audit/logs")
def list_audit_logs(action: str = "", actor: str = "", target: str = "",
                    tenant_id: str = "", outcome: str = "",
                    limit: int = 50, offset: int = 0,
                    identity: TokenPayload = Depends(require_admin)):
    """管理员查询审计日志（最新在前）。只读，不提供修改/删除接口。"""
    from app.security.audit import get_audit_store

    logs = get_audit_store().query(
        action=action, actor=actor, target=target, tenant_id=tenant_id,
        outcome=outcome, limit=limit, offset=offset)
    return {"logs": [r.to_dict() for r in logs], "count": len(logs)}


# ===== 账号管理（管理员）=====
@app.get("/users")
def list_users(tenant_id: Optional[str] = None,
               identity: TokenPayload = Depends(require_admin)):
    """列出账号（不含密码哈希）。可按 tenant_id 过滤。"""
    return {"users": [u.public_dict()
                      for u in get_user_service().list_users(tenant_id)]}


@app.post("/users", status_code=201)
def create_user(req: CreateUserRequest, request: Request,
                identity: TokenPayload = Depends(require_admin)):
    """管理员创建账号。租户不存在由全局 handler 映射 404。"""
    try:
        user = get_user_service().create_user(
            req.username, req.password, tenant_id=req.tenant_id, role=req.role,
            email=req.email)
    except PasswordPolicyError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except UserExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except UserError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    record_audit("user_created", actor=identity.username, target=user.username,
                 tenant_id=user.tenant_id, ip=_client_ip(request),
                 role=user.role)
    return user.public_dict()


@app.patch("/users/{username}")
def update_user(username: str, req: UpdateUserRequest, request: Request,
                identity: TokenPayload = Depends(require_admin)):
    """修改账号角色/状态（停用立即生效：旧 token 下一次请求即 401）。"""
    try:
        user = get_user_service().update_user(
            username, role=req.role, status=req.status,
            actor_username=identity.username,
        )
    except UserNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (UserError, LastAdminError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    record_audit("user_updated", actor=identity.username, target=user.username,
                 tenant_id=user.tenant_id, ip=_client_ip(request),
                 role=user.role, status=user.status)
    return user.public_dict()


@app.post("/users/{username}/reset-password")
def reset_password(username: str, req: ResetPasswordRequest, request: Request,
                   identity: TokenPayload = Depends(require_admin)):
    """管理员重置密码：旧 token 全部失效，返回不含新密码的确认。"""
    try:
        user = get_user_service().reset_password(username, req.new_password)
    except PasswordPolicyError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except UserNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ExternalAccountError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    record_audit("password_reset_by_admin", actor=identity.username,
                 target=user.username, tenant_id=user.tenant_id,
                 ip=_client_ip(request))
    return {"ok": True, "username": user.username}


@app.post("/users/{username}/reset-mfa")
def reset_user_mfa(username: str, request: Request,
                   identity: TokenPayload = Depends(require_admin)):
    """管理员重置某账号的 MFA 绑定（用户丢失验证器且恢复码用完时的兜底）。

    会清空 TOTP 密钥与恢复码并 token_version+1，使该账号所有旧 token 失效。
    """
    try:
        user = get_user_service().reset_mfa(username)
    except UserNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    record_audit("mfa_reset_by_admin", actor=identity.username,
                 target=user.username, tenant_id=user.tenant_id,
                 ip=_client_ip(request))
    return {"ok": True, "username": user.username, "mfa_enabled": user.mfa_enabled}


@app.get("/health")
def health():
    """健康检查：K8s 探针 / 负载均衡探活用。保留原接口向后兼容。"""
    return {"status": "ok"}


@app.get("/health/live")
def health_live():
    """Liveness：进程存活即 200。挂了才重启容器，不探下游依赖。"""
    return {"status": "ok"}


@app.get("/health/ready")
def health_ready():
    """Readiness：下游依赖就绪才 200，否则 503（K8s 会摘流量但不重启）。

    只探当前配置实际选中的后端：prototype 全内存档无需任何外部服务，直接 ok。
    """
    from app.observability.healthcheck import check_readiness

    ok, checks = check_readiness()
    if not ok:
        log_event("readiness_failed", checks=checks)
        return JSONResponse(
            status_code=503,
            content={"status": "not_ready", "checks": checks},
        )
    return {"status": "ready", "checks": checks}


@app.post("/ask", response_model=Answer)
def ask(question: Question, identity: TokenPayload = Depends(get_current_tenant),
        _limited: None = Depends(rate_limit)):
    """问答主接口：POST /ask。

    请求体用 Question（question/top_k），响应体用 Answer。
    租户身份强制来自 JWT（identity.tenant_id），请求体里的 tenant_id 被忽略——
    这是修复越权漏洞的核心，也是与旧版最大的行为差异。
    """
    try:
        q = validate_question(question.question)
    except ValidationError as exc:
        log_event("input_rejected", tenant_id=identity.tenant_id, reason=str(exc))
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    answer = _service.answer(
        q,
        tenant_id=identity.tenant_id,   # 用 token 里的身份，不信 body
        top_k=question.top_k,
        session_id=question.session_id,  # W2：多轮指代消解句柄（默认 None 不影响单轮）
    )
    return answer


@app.post("/ask/stream")
def ask_stream(question: Question, identity: TokenPayload = Depends(get_current_tenant),
               _limited: None = Depends(rate_limit)):
    """流式问答：POST /ask/stream，返回 SSE 事件流。

    SSE 事件格式（前端用 EventSource 或 fetch 读流）：
        data: {"delta": "根据"}       ← 文本片段，逐字推送
        data: {"delta": "政策..."}
        data: {"event": "done", "sources": [...], "elapsed_ms": 1234}
        data: [DONE]                   ← 流结束标记

    为什么用 SSE 而不是 WebSocket：问答是单向流（服务端推、客户端收），
    SSE 基于 HTTP、能穿透普通代理和 CDN，实现和运维成本都更低。
    真正的双向对话（语音实时打断）才需要 WebSocket。

    注意：鉴权、输入校验、租户身份来源与 /ask 完全一致——流式只是输出方式不同，
    不能成为绕过安全闸门的后门。
    """
    import json

    try:
        q = validate_question(question.question)
    except ValidationError as exc:
        log_event("input_rejected", tenant_id=identity.tenant_id, reason=str(exc))
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    def event_generator():
        try:
            for piece in _service.answer_stream(q, tenant_id=identity.tenant_id,
                                                top_k=question.top_k,
                                                session_id=question.session_id):
                if isinstance(piece, dict) and "__sources__" in piece:
                    # 最后一段：携带引用溯源与总耗时
                    yield "data: " + json.dumps({
                        "event": "done",
                        "sources": piece["__sources__"],
                        "elapsed_ms": round(piece["__elapsed_ms__"], 1),
                    }, ensure_ascii=False) + "\n\n"
                else:
                    yield "data: " + json.dumps(
                        {"delta": piece}, ensure_ascii=False) + "\n\n"
            yield "data: [DONE]\n\n"
        except Exception as exc:
            # 流已经开始，HTTP 状态码改不了了，只能在流内发 error 事件
            log_event("stream_error", tenant_id=identity.tenant_id, error=str(exc))
            yield "data: " + json.dumps(
                {"event": "error", "message": "生成过程中出错"},
                ensure_ascii=False) + "\n\n"

    from fastapi.responses import StreamingResponse
    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",       # 代理别缓存流式响应
            "X-Accel-Buffering": "no",         # nginx 别缓冲，否则首字延迟被吃掉
        },
    )


# ===== Agent 接口：ReAct 循环 + 工具调用 + 多轮会话 =====
class AgentRequest(BaseModel):
    """Agent 请求。session_id 可选：不传就是单轮，传了就有记忆。

    注意 tenant_id 不在这里——身份只从 JWT 取。session_id 只是会话句柄，
    即使客户端故意传别人的 session_id，SessionStore 的复合键也保证取不到对方数据。
    """
    question: str
    session_id: Optional[str] = None


@app.post("/agent/chat")
def agent_chat(req: AgentRequest, identity: TokenPayload = Depends(get_current_tenant),
               _limited: None = Depends(rate_limit)):
    """Agent 对话：返回答案 + 完整轨迹（Thought/Action/Observation）。

    与 /ask 的区别：/ask 是固定流水线（快、可预测），/agent/chat 让模型自己
    决定调什么工具、几轮收敛（灵活、可解释，但慢且贵）。两者并存，按场景选。
    """
    try:
        q = validate_question(req.question)
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    out = _agent.run(q, tenant_id=identity.tenant_id, session_id=req.session_id)
    log_event("agent_chat", tenant_id=identity.tenant_id,
              iterations=out.iterations, hit_limit=out.hit_limit,
              tools=[s.tool_name for s in out.steps if s.kind == "action"])
    return {
        "answer": out.answer,
        "session_id": req.session_id,
        "iterations": out.iterations,
        "hit_limit": out.hit_limit,
        "elapsed_ms": round(out.elapsed_ms, 2),
        "steps": [
            {"kind": s.kind, "content": s.content, "tool_name": s.tool_name,
             "arguments": s.arguments, "elapsed_ms": round(s.elapsed_ms, 2)}
            for s in out.steps
        ],
    }


@app.delete("/agent/session/{session_id}")
def agent_clear_session(session_id: str,
                        identity: TokenPayload = Depends(get_current_tenant)):
    """清空会话。只清当前租户名下那一份——复合键天然隔离。"""
    _agent.sessions.clear(identity.tenant_id, session_id)
    return {"ok": True}


@app.get("/agent/tools")
def agent_tools(identity: TokenPayload = Depends(get_current_tenant)):
    """列出当前 Agent 可用的工具说明书——前端可据此渲染"能力清单"。"""
    return {"tools": [
        {"name": s.name, "description": s.description, "parameters": s.parameters}
        for s in _agent.registry.specs()
    ]}


@app.get("/tenants")
def list_tenants(identity: TokenPayload = Depends(require_admin)):
    """管理接口：列出已注册租户（需 admin token）。"""
    return {"tenants": _service.registry.list_tenants()}


@app.get("/tenants/{tenant_id}/config")
def tenant_config(tenant_id: str, source_type: str = "pdf",
                  identity: TokenPayload = Depends(require_admin)):
    """管理接口：查看某租户的最终生效配置与每层来源，排障用。

    客户说"我调的参数没生效"时，看 sources 就知道被哪层覆盖了。
    """
    cfg = _service.registry.resolve_config(tenant_id, source_type=source_type)
    return {**cfg.as_dict(), "sources": cfg.sources}


# ===== 文档管理接口：前端"知识库"页面用 =====
@app.get("/documents/stats")
def document_stats(identity: TokenPayload = Depends(get_current_tenant)):
    """知识库概览（文档数/chunk数/当前模型）。租户身份来自 JWT。"""
    return _doc_service.stats(identity.tenant_id)


@app.get("/documents")
def list_documents(identity: TokenPayload = Depends(get_current_tenant)):
    """列出当前租户的文档。前端只传 token，不传 tenant_id —— 无法越权查别人。"""
    docs = _doc_service.list_documents(identity.tenant_id)
    return {"documents": [d.__dict__ for d in docs]}


@app.post("/documents/upload", status_code=201)
async def upload_document(file: UploadFile = File(...),
                          identity: TokenPayload = Depends(get_current_tenant)):
    """上传文档：multipart/form-data，字段名为 file。

    异步读取文件内容（UploadFile.read 是 async）后交给同步业务层。
    租户身份来自 token，前端改 body 无效。返回 201 + 文档元数据（含 chunk 数）。
    """
    content = await file.read()
    try:
        info = _doc_service.upload(identity.tenant_id, file.filename or "unnamed", content)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    log_event("document_upload", tenant_id=identity.tenant_id,
              doc_id=info.doc_id, chunks=info.chunk_count, status=info.status)
    return info.__dict__


@app.post("/documents/upload/async", status_code=202)
async def upload_document_async(file: UploadFile = File(...),
                                identity: TokenPayload = Depends(get_current_tenant)):
    """异步上传：立即返回 202 + task_id，后台线程池建库，前端轮询任务状态。

    与同步 /documents/upload 的差异：大文件不占住 worker，返回快；但建库结果
    要轮询 /documents/tasks/{task_id} 拿。两者共用 DocumentService 的建库核心。
    任务键含 tenant_id，A 租户猜 B 的 task_id 也查不到（复合键隔离）。
    """
    content = await file.read()
    # 前置校验同步做：文件类型/大小不合法直接 400，不进线程池空跑。
    from app.services.document_service import _safe_filename, SUPPORTED_SUFFIXES, MAX_FILE_BYTES
    from pathlib import Path as _Path
    filename = _safe_filename(file.filename or "unnamed")
    if _Path(filename).suffix.lower() not in SUPPORTED_SUFFIXES:
        raise HTTPException(status_code=400, detail="不支持的文件类型")
    if len(content) > MAX_FILE_BYTES:
        raise HTTPException(status_code=400, detail="文件超过大小上限")

    task = _ingest_pipeline.submit(identity.tenant_id, filename, content)
    log_event("document_upload_async", tenant_id=identity.tenant_id,
              task_id=task.task_id, filename=filename)
    return {"task_id": task.task_id, "status": task.status,
            "poll_url": f"/documents/tasks/{task.task_id}"}


@app.get("/documents/tasks/{task_id}")
def get_ingest_task(task_id: str,
                    identity: TokenPayload = Depends(get_current_tenant)):
    """查建库任务状态。复合键 (tenant_id, task_id)，越权查询返回 404。"""
    task = _ingest_pipeline.get(identity.tenant_id, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return task.to_dict()


@app.delete("/documents/{doc_id}")
def delete_document(doc_id: str, identity: TokenPayload = Depends(get_current_tenant)):
    """删除文档及其向量。只能删自己租户的（doc_id 查不到就 404）。"""
    if not _doc_service.delete(identity.tenant_id, doc_id):
        raise HTTPException(status_code=404, detail="文档不存在")
    log_event("document_delete", tenant_id=identity.tenant_id, doc_id=doc_id)
    return {"deleted": doc_id}


@app.post("/feedback", status_code=201)
def submit_feedback(fb: FeedbackRecord,
                    identity: TokenPayload = Depends(get_current_tenant)):
    """答案反馈：前端"有用/没用"按钮。落 JSONL 供评测看板统计。

    生产应写数据库并按租户隔离查询；这里写入时把 tenant_id 一起记下，
    读取统计时也按当前租户过滤，避免把别的租户反馈混进来看板。
    """
    if not fb.question or len(fb.question) > 1000:
        raise HTTPException(status_code=400, detail="问题内容不合法")
    # tenant_id 从 token 注入，不信客户端传来的字段 —— 与问答接口同一条信任边界
    payload = {**fb.model_dump(), "tenant_id": identity.tenant_id}
    _FEEDBACK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(_FEEDBACK_PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
    log_event("feedback", tenant_id=identity.tenant_id, useful=fb.useful,
              trace_id=fb.trace_id)
    return {"ok": True}


@app.get("/feedback/stats")
def feedback_stats(identity: TokenPayload = Depends(get_current_tenant)):
    """反馈看板：当前租户的有用率与最近记录（评测闭环的线上信号）。"""
    records = [r for r in _read_feedback() if r.get("tenant_id") == identity.tenant_id]
    total = len(records)
    useful = sum(1 for r in records if r.get("useful"))
    return {
        "total": total,
        "useful": useful,
        "useful_rate": round(useful / total, 4) if total else 0.0,
        "recent": records[-20:][::-1],
    }


@app.get("/eval/report")
def eval_report(identity: TokenPayload = Depends(get_current_tenant)):
    """RAGAS 评测报告：前端看板展示四指标趋势（读磁盘上已生成的报告）。"""
    report_path = settings.DATA_DIR / "eval" / "ragas_report_api.json"
    if not report_path.exists():
        return {"available": False, "metrics": {}}
    data = json.loads(report_path.read_text(encoding="utf-8"))
    return {
        "available": True,
        "metrics": data.get("metrics", {}),
        "case_count": data.get("case_count", 0),
        "judge": data.get("judge", ""),
        "generated_at": data.get("generated_at", ""),
    }


# ===== 前端静态资源托管：生产构建后单端口访问 =====
# 放在所有 API 路由之后——StaticFiles 的 html=True 会兜底所有未匹配路径，
# 若放在前面会把 /ask 这些接口也当静态文件返回 index.html（真实的路由顺序坑）。
_FRONTEND_DIST = Path(__file__).resolve().parent.parent.parent / "frontend" / "dist"
_FRONTEND_BUILT = _FRONTEND_DIST.exists() and (_FRONTEND_DIST / "index.html").exists()
if _FRONTEND_BUILT:
    app.mount("/assets", StaticFiles(directory=_FRONTEND_DIST / "assets"), name="assets")


@app.get("/{spa_path:path}", include_in_schema=False)
def serve_spa(spa_path: str):
    """SPA fallback：/chat、/documents 等前端路由都回 index.html，
    由 Vue Router 决定渲染哪个页面。API 路由已在上面注册，不会被兜底。

    路由本身始终注册，与 dist 是否存在无关：CI 干净检出或未构建前端时
    返回一个说明页（200 text/html），而不是 404。这样本地与 CI 路由表
    一致，避免"本地有 dist 才通过"的环境依赖测试。
    """
    if not _FRONTEND_BUILT:
        return HTMLResponse(
            "<!doctype html><html><body><h1>前端未构建</h1>"
            "<p>请先执行 <code>cd frontend &amp;&amp; npm run build</code>。</p>"
            "</body></html>"
        )
    target = _FRONTEND_DIST / spa_path
    # 防目录穿越：解析后的路径必须仍在 dist 内
    if spa_path and target.is_file() and _FRONTEND_DIST in target.resolve().parents:
        return FileResponse(target)
    return FileResponse(_FRONTEND_DIST / "index.html")


# ===== 租户异常 → HTTP 状态码映射：不同拒绝原因给前端不同语义 =====
@app.exception_handler(TenantNotFoundError)
async def tenant_not_found_handler(request: Request, exc: TenantNotFoundError):
    return JSONResponse(status_code=404, content={"detail": str(exc), "code": "TENANT_NOT_FOUND"})


@app.exception_handler(TenantSuspendedError)
async def tenant_suspended_handler(request: Request, exc: TenantSuspendedError):
    return JSONResponse(status_code=403, content={"detail": str(exc), "code": "TENANT_SUSPENDED"})


@app.exception_handler(SourceTypeNotAllowedError)
async def source_type_denied_handler(request: Request, exc: SourceTypeNotAllowedError):
    return JSONResponse(status_code=403, content={"detail": str(exc), "code": "SOURCE_TYPE_DENIED"})


@app.exception_handler(QuotaExceededError)
async def quota_exceeded_handler(request: Request, exc: QuotaExceededError):
    return JSONResponse(status_code=429, content={"detail": str(exc), "code": "QUOTA_EXCEEDED"})


@app.exception_handler(Exception)
async def global_exception_handler(request, exc):
    """兜底异常处理：内部错误只写日志，响应只回脱敏文案 + trace_id 供报障。

    绝不把 str(exc) 放进响应体——数据库连接串、文件路径、模型报错细节都可能
    藏在异常信息里，回给客户端就是信息泄露。排查凭 trace_id 查服务端日志。
    """
    tid = get_trace_id()
    log_event("error", trace_id=tid, error=str(exc), path=request.url.path)
    return JSONResponse(
        status_code=500,
        content={"detail": "服务内部错误，请稍后重试", "trace_id": tid},
    )
