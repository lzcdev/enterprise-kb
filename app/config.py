"""全局配置：用 pydantic-settings 从环境变量/.env 读取配置。

为什么用 pydantic-settings？
- 类型校验：配置写错类型启动时就报错，不会跑到一半才崩
- 环境隔离：开发/生产用不同 .env，代码不用改
- 这是企业项目的标准做法
"""
from pydantic_settings import BaseSettings, SettingsConfigDict
from pathlib import Path

# JWT 默认密钥的唯一定义处。auth.py 从此处引用，validate_runtime 用此常量比对。
# 生产档必须显式覆盖，否则 validate_runtime 会拦截。
JWT_DEFAULT_SECRET = "dev-only-secret-change-me"


class Settings(BaseSettings):
    # 项目根目录
    BASE_DIR: Path = Path(__file__).resolve().parent.parent
    DATA_DIR: Path = BASE_DIR / "data"

    # ===== 向量库 =====
    # backend: "chroma"（本地生产档持久化） / "milvus"（企业档） / "memory"（原型档零依赖）
    VECTORSTORE_BACKEND: str = "memory"
    CHROMA_PERSIST_DIR: Path = DATA_DIR / "chroma"
    CHROMA_COLLECTION: str = "knowledge_base"
    # Chroma 服务端地址（如 http://chroma:8000）：留空走进程内 PersistentClient
    # （单机/原型档）；设置后走 HttpClient，多副本共享同一 Chroma 服务。
    CHROMA_URL: str = ""
    MILVUS_URI: str = "http://localhost:19530"
    COLLECTION_NAME: str = "knowledge_base"

    # ===== 租户存储（波次1 数据持久化）=====
    # backend: "memory"（默认，零依赖） / "pg"（PostgreSQL 持久化租户配置）
    # 为什么单独一个开关而非跟着 TIER 走？租户数据是否持久化与向量库档位是两件事，
    # 允许"向量库还在内存、但租户配置已落库"这种渐进升级组合。
    TENANT_STORE_BACKEND: str = "memory"
    PG_DSN: str = "postgresql://lzc@127.0.0.1:5432/enterprise_kb_test"

    # ===== 档位切换：prototype / local-prod / enterprise =====
    # 同一套代码，换这个配置即可切换整条链路的实现，不改业务代码。
    #
    # [诚实默认] 这里必须是 prototype：默认值要和【实际安装了依赖、能跑通】的档位一致。
    # 之前默认写 local-prod，但 EMBEDDING/VECTORSTORE/LLM 全是 prototype 实现，
    # 且 docling 根本没装 —— 名义实不符，按默认配置跑真实上传会崩（get_parser 抛错）。
    # 想升级到生产档，用 .env 显式覆盖各 BACKEND，并用 validate_runtime() 校验依赖。
    TIER: str = "prototype"

    # ===== 文档解析配置 =====
    # backend: "pymupdf"（零依赖快速通道，默认）或 "docling"（结构感知+表格+溯源坐标）
    # 默认 pymupdf：docling 是重依赖（torch/transformers），原型档不预装。
    PARSER_BACKEND: str = "pymupdf"
    # Docling PDF 管线默认开启 OCR（EasyOCR）。OCR 模型不在 Docling 包里，
    # 首次解析会去 GitHub 下载；离线/受限网络直接失败，文字型 PDF 也被拖慢。
    # 默认关闭：文字层 PDF 直接用内嵌文本 + 版面/表格模型即可；扫描件再显式打开并预置权重。
    DOCLING_OCR_ENABLED: bool = False

    # ===== Embedding 配置 =====
    # backend:
    #   "local"         - sentence-transformers 本地模型（生产档，需 torch）
    #   "api"           - OpenAI 兼容嵌入接口（需 key）
    #   "deterministic" - 哈希确定性向量（原型档，零依赖跑通链路，无语义质量）
    EMBEDDING_BACKEND: str = "deterministic"
    # 本地生产档用 Qwen3-0.6B：MTEB 多语言分数超过 text-embedding-3-large，CPU 可跑
    # 原型档可改 bge-small-zh-v1.5 更快
    EMBEDDING_MODEL: str = "Qwen/Qwen3-Embedding-0.6B"
    EMBEDDING_DIM: int = 1024                         # 0.6B 原生维度，支持 MRL 截断
    # 指令感知：Qwen3 加指令可提升 1~5% 检索效果
    EMBEDDING_QUERY_INSTRUCTION: str = "Given a user question, retrieve relevant passages that answer it"
    # W3 推理分离：embedding 可独立部署（vLLM/TEI），与 LLM 不必同一端点。
    # 留空表示回退到 LLM_BASE_URL（保持历史行为与单端点部署兼容）。
    EMBEDDING_BASE_URL: str = ""

    # ===== Rerank 配置（企业档/本地生产档启用）=====
    RERANK_ENABLED: bool = True
    # backend: "deterministic"(零依赖验证链路) / "local"(Qwen3交叉编码器,需torch) / "off"(关闭)
    RERANK_BACKEND: str = "deterministic"
    RERANK_MODEL: str = "Qwen/Qwen3-Reranker-0.6B"

    # ===== LLM 配置 =====
    # backend: "mock"(零依赖抽取式,验证链路) / "api"(OpenAI兼容接口,需key) / "off"
    LLM_BACKEND: str = "mock"
    LLM_API_KEY: str = ""
    LLM_BASE_URL: str = "https://api.deepseek.com/v1"
    LLM_MODEL: str = "deepseek-chat"
    # 韧性配置：LLM 是慢 IO 且按量计费，必须有超时和重试，否则一次上游卡顿
    # 能挂住 worker（OpenAI SDK 默认 timeout 600s），或让瞬时故障直接失败。
    LLM_TIMEOUT_SECONDS: float = 30.0
    LLM_MAX_RETRIES: int = 2
    # W3 熔断：上游 LLM 连续失败时快速失败，避免每个请求都等满 timeout
    # 把 worker 线程池耗尽（超时是单请求保护，熔断是全局保护）。
    LLM_CIRCUIT_ENABLED: bool = False   # 默认关闭，prototype 档零影响
    LLM_CIRCUIT_FAILURE_THRESHOLD: int = 5      # 连续失败多少次后打开熔断
    LLM_CIRCUIT_COOLDOWN_SECONDS: float = 60.0  # 打开后冷却多久进半开试探
    LLM_CIRCUIT_HALF_OPEN_CALLS: int = 1        # 半开态放几个试探请求
    # 单工具执行超时：Agent 的工具可能是任意 IO，卡住会拖死整个 worker。
    TOOL_TIMEOUT_SECONDS: float = 10.0

    # ===== 视频处理配置（多模态扩展位）=====
    # 这些参数演示分层配置的思想：视频有自己的"切分参数"（按时间切），
    # 就像文档有 chunk_size（按字符切）。后面可做租户级/类型级覆盖。
    VIDEO_FRAME_FPS: float = 1.0          # 抽帧频率：每秒 1 帧为基线
    VIDEO_SEGMENT_SECONDS: int = 30       # 固定窗口策略的时间窗口（兜底基线）
    VIDEO_CAPTION_ENABLED: bool = False   # 是否用 VLM 给帧生成描述（贵，默认关）
    # 切分策略：fixed=固定窗口 / scene=场景边界优先+时长约束（可拔插，见 video_segmenter.py）
    VIDEO_SEGMENT_STRATEGY: str = "fixed"
    # 场景策略的时长约束：短于 min 合并（防碎片），长于 max 强切（防巨型块）
    VIDEO_MIN_SEGMENT_MS: int = 10000     # 10 秒
    VIDEO_MAX_SEGMENT_MS: int = 60000     # 60 秒

    # ===== 切分参数 =====
    CHUNK_SIZE: int = 500
    CHUNK_OVERLAP: int = 50

    # ===== 鉴权与安全 =====
    # 默认开启鉴权（secure by default）：不配置也是安全的。
    AUTH_ENABLED: bool = True
    # None = 跟随 TIER：prototype 档默认开启（原型/测试可用），
    # local-prod / enterprise 档默认关闭。显式设置 True/False 时以显式值为准。
    # 这样测试无需 conftest 注入环境变量，生产档又不会默认敞开签发接口。
    DEMO_TOKEN_ISSUER: bool | None = None
    # JWT 签名密钥：prototype 档允许默认密钥；生产档 validate_runtime 会强制拒绝。
    JWT_SECRET: str = JWT_DEFAULT_SECRET
    # access token 有效期（秒）：配合 refresh token 后生产建议缩短到 900 秒左右
    ACCESS_TOKEN_TTL_SECONDS: int = 3600
    # refresh token 有效期（秒）：不透明随机串，只存哈希；每次刷新轮换，检测重放后吊销整个会话家族。
    # 存储跟随 RATE_LIMIT_BACKEND：memory（prototype 单进程）/ redis（生产档多副本共享）。
    REFRESH_TOKEN_TTL_SECONDS: int = 7 * 24 * 3600

    # ===== 账号体系（用户名密码登录）=====
    # backend: "memory"（默认，零依赖，prototype 档预置演示账号）
    #          "pg"（PostgreSQL，生产档要求；不预置默认密码，用 scripts/create_user.py 建管理员）
    USER_STORE_BACKEND: str = "memory"
    # 账号库 DSN：留空回退 PG_DSN（与租户库同实例）；
    # 生产档若与租户库分库，可单独指定 USERS_PG_DSN。
    USERS_PG_DSN: str = ""
    # PBKDF2-HMAC-SHA256 迭代次数：OWASP 2023 建议 600,000；
    # 测试可调低加速，哈希串内自带迭代数，不影响历史哈希校验。
    PASSWORD_HASH_ITERATIONS: int = 600_000
    # 登录失败限流（按 IP + 用户名，窗口内最多尝试次数）：防暴力破解
    LOGIN_MAX_ATTEMPTS: int = 10
    LOGIN_WINDOW_SECONDS: int = 60

    # ===== MFA（TOTP 动态码 + 一次性恢复码）=====
    # 是否允许本地账号启用 MFA；开启后账号密码校验通过只发 mfa_token（短期挑战凭证），
    # 必须再通过 /auth/mfa/verify 提交动态码或恢复码才签发 access token。
    MFA_ENABLED: bool = True
    # 验证器 app 里显示的发行方名称（otpauth URI issuer）
    MFA_ISSUER: str = "enterprise-kb"
    # mfa_token 有效期（秒）：只够完成一次二次验证，且不能当 access token 用
    MFA_CHALLENGE_TTL_SECONDS: int = 300
    # 二次验证失败限流（按 IP + 用户名）：防 6 位数字码被暴力枚举
    MFA_MAX_ATTEMPTS: int = 5
    MFA_WINDOW_SECONDS: int = 60

    # ===== 安全审计日志 =====
    # backend: "memory"（原型/测试，进程内，进程退出即失）
    #          "jsonl"（单机追加写文件，适合小规模部署）
    #          "pg"（PostgreSQL，生产档多副本共享、可查询）
    AUDIT_LOG_BACKEND: str = "memory"
    AUDIT_LOG_PATH: Path = DATA_DIR / "audit" / "auth_audit.jsonl"
    # memory 后端最多保留的记录数（超出丢弃最旧的，防止长时间运行内存增长）
    AUDIT_LOG_MAX_MEMORY: int = 5000

    # ===== 邮箱验证与找回密码 =====
    # 关闭后 /auth/forgot-password 等接口返回 404；生产档默认建议关闭，配好 SMTP 后再打开
    PASSWORD_RESET_ENABLED: bool = True
    # 重置密码 / 邮箱验证 token 有效期（秒）；token 只存哈希、一次性消费
    EMAIL_TOKEN_TTL_SECONDS: int = 900
    # 发送重置/验证邮件限流（按 IP，窗口内最多次数）：防止邮件轰炸
    EMAIL_MAX_ATTEMPTS: int = 5
    EMAIL_WINDOW_SECONDS: int = 60
    # backend: "console"（只写结构化日志，仅 prototype 档允许）/ "smtp"（标准库 smtplib 发送）
    EMAIL_BACKEND: str = "console"
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USERNAME: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM: str = "no-reply@enterprise-kb.local"
    SMTP_STARTTLS: bool = True
    SMTP_TIMEOUT_SECONDS: float = 10.0

    # ===== 企业 SSO（OIDC Authorization Code + PKCE）=====
    OIDC_ENABLED: bool = False
    # 登录页 SSO 按钮文案
    OIDC_PROVIDER_NAME: str = "企业 SSO"
    # IdP 的 issuer（如 https://idp.example.com/realms/corp），discovery 地址为 <issuer>/.well-known/openid-configuration
    OIDC_ISSUER: str = ""
    OIDC_CLIENT_ID: str = ""
    OIDC_CLIENT_SECRET: str = ""
    # IdP 后台登记的 redirect URI，必须精确等于 <后端地址>/auth/sso/callback
    OIDC_REDIRECT_URI: str = "http://127.0.0.1:8000/auth/sso/callback"
    OIDC_SCOPES: str = "openid profile email"
    # 首次 SSO 登录是否自动创建本地账号（JIT provisioning，role=user、归属 OIDC_DEFAULT_TENANT）
    # 关闭时只允许管理员预先建好的账号通过 SSO 登录
    OIDC_AUTO_PROVISION: bool = True
    OIDC_DEFAULT_TENANT: str = "default"
    OIDC_HTTP_TIMEOUT_SECONDS: float = 5.0
    # 回调一次性 ticket 有效期（秒）：后端回调 → 302 到前端 → 前端换 access_token
    SSO_TICKET_TTL_SECONDS: int = 60
    # 前端地址：SSO 回调成功后重定向到这里（前端 /sso/callback 路由负责换 token）
    FRONTEND_BASE_URL: str = "http://127.0.0.1:5173"
    # ===== 发布/切流配置 =====
    # 生产由配置中心（Nacos/Apollo）下发 ACTIVE_NAMESPACE 或写 data/release/state.json；
    # 显式设置此值优先级最高，可用于紧急人工覆盖。
    ACTIVE_NAMESPACE: str | None = None

    # ===== 请求限流（per-tenant，防止单租户打爆 LLM 配额）=====
    # backend: "memory"（进程内滑动窗口，单机/原型档） / "redis"（多副本共享计数）
    # 协议已抽象（见 ratelimit.py），换后端不改调用方。redis 包按需安装。
    RATE_LIMIT_BACKEND: str = "memory"
    RATE_LIMIT_ENABLED: bool = True
    RATE_LIMIT_PER_MINUTE: int = 60   # 单租户每分钟允许的请求数
    RATE_LIMIT_WINDOW_SECONDS: int = 60

    # ===== 会话记忆后端 =====
    # backend: "memory"（进程内，单机） / "redis"（多副本共享 + TTL 自动过期）
    SESSION_STORE_BACKEND: str = "memory"
    SESSION_TTL_SECONDS: int = 1800   # 会话 30 分钟无活动过期（防内存泄漏）
    # Redis 连接：仅当选 redis 后端时才需要，redis 包延迟导入。
    REDIS_URL: str = "redis://localhost:6379/0"

    # ===== 异步建库流水线（W1）=====
    # 线程池并发上限：限制同时建库数，防止一次并发上传把 CPU/显存打满。
    INGEST_MAX_WORKERS: int = 2
    # 已完成任务保留时长（秒）：超时后 prune，防任务表无限增长。
    INGEST_TASK_TTL_SECONDS: int = 3600
    # 任务状态后端：memory（默认，单机）/ redis（多副本共享）。
    # 多副本下上传落副本 A、轮询落副本 B 必须读到同一任务状态，否则 404。
    # redis 包延迟导入，prototype/CI 档零依赖。
    INGEST_TASK_STORE_BACKEND: str = "memory"
    # 批量 embed 大小：一次性全量 embed 会打爆内存，分批是吞吐与稳定的平衡。
    EMBED_BATCH_SIZE: int = 32

    # ===== 检索参数 =====
    TOP_K: int = 10          # 粗召回数量
    TOP_N: int = 3           # 重排后送入 LLM 的数量
    SCORE_THRESHOLD: float = 0.3   # 相似度低于此值认为"没找到"

    # ===== 原文对象存储（与档位独立组合）=====
    # local：落 data/uploads（历史行为，零依赖）；minio：对象存储，多副本/重启不丢。
    OBJECT_STORE_BACKEND: str = "local"
    MINIO_ENDPOINT: str = "localhost:9000"
    MINIO_ACCESS_KEY: str = "minioadmin"
    MINIO_SECRET_KEY: str = "minioadmin"
    MINIO_BUCKET: str = "kb-documents"
    MINIO_SECURE: bool = False

    # ===== 文档元数据持久化（与档位独立组合）=====
    # json：data/uploads/documents.json（历史行为，零依赖）；memory：纯内存；pg：PostgreSQL。
    DOCUMENT_STORE_BACKEND: str = "json"
    DOCUMENTS_PG_DSN: str = "postgresql://kb_user:dev_password_change_me@localhost:5432/enterprise_kb"

    # ===== 检索模式 =====
    # vector：单路向量召回（原型档默认，零依赖，行为与历史一致）
    # hybrid：BM25 + 向量两路召回用 RRF 融合，救回"型号 XJ-200/订单号"这类精确串
    RETRIEVAL_MODE: str = "vector"
    RRF_K: int = 60                 # RRF 平滑常数，越大越弱化头部排名差异（论文常取 60）
    HYBRID_VECTOR_K: int = 20       # 混合模式向量路召回数（大于 TOP_K 给融合留余量）
    HYBRID_BM25_K: int = 20         # 混合模式 BM25 路召回数
    # BM25 分词器：char=字符 bigram（零依赖，历史行为）；jieba=中文分词（需装 jieba）。
    # jieba 用延迟导入 + 失败回退 char，未装包也不会让检索崩。
    BM25_TOKENIZER: str = "char"

    # ===== 检索质量增强（W2，全部默认关闭以保持原型档行为不变）=====
    # query rewrite：用会话历史把"它质保多久"这类指代问句补成独立检索句。
    QUERY_REWRITE_ENABLED: bool = False
    # small-to-big：检索用子块、prompt 喂父块，缓解"命中片段脱离上下文"。
    SMALL_TO_BIG_ENABLED: bool = False
    # 检索结果缓存：key 含 tenant+namespace，切流换 namespace 自动失效。
    RETRIEVAL_CACHE_ENABLED: bool = False
    RETRIEVAL_CACHE_BACKEND: str = "memory"   # memory / redis（redis 延迟导入）
    RETRIEVAL_CACHE_TTL_SECONDS: int = 300
    # prompt 模板版本：v1 为历史模板；v2 加显式"资料不足"判定规则，支持 A/B。
    PROMPT_VERSION: str = "v1"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


settings = Settings()


# ===== 配置一致性校验：让"名义实不符"在启动时就暴露，而不是跑到一半才崩 =====
# 每个档位约定的一套后端组合。TIER 是"名义档位"，各 BACKEND 是"实际实现"，
# 两者必须匹配——否则出现"写着 local-prod 却在用哈希向量"这种自欺欺人的状态。
TIER_BACKEND_EXPECTATIONS: dict[str, dict[str, str]] = {
    "prototype": {
        "PARSER_BACKEND": "pymupdf",
        "EMBEDDING_BACKEND": "deterministic",
        "VECTORSTORE_BACKEND": "memory",
        "RERANK_BACKEND": "deterministic",
        "LLM_BACKEND": "mock",
    },
    "local-prod": {
        "PARSER_BACKEND": "docling",
        "EMBEDDING_BACKEND": "local",
        "VECTORSTORE_BACKEND": "chroma",
        "RERANK_BACKEND": "local",
        "LLM_BACKEND": "api",
        # 生产档要求混合检索：精确串（型号/订单号）单路向量救不回来。
        "RETRIEVAL_MODE": "hybrid",
        # W3 状态外置：多副本部署时进程内会话/限流各记各的，必须共享 Redis。
        "SESSION_STORE_BACKEND": "redis",
        "RATE_LIMIT_BACKEND": "redis",
        # 异步建库任务状态同样外置：上传与轮询可能落不同副本。
        "INGEST_TASK_STORE_BACKEND": "redis",
        # 账号表必须落库：内存账号表在多副本间不一致，且 prototype 档会预置演示口令。
        "USER_STORE_BACKEND": "pg",
        # 安全审计日志必须落库：多副本下内存日志各记各的，没法统一查询/留存。
        "AUDIT_LOG_BACKEND": "pg",
    },
    "enterprise": {
        "PARSER_BACKEND": "docling",
        "EMBEDDING_BACKEND": "local",
        "VECTORSTORE_BACKEND": "milvus",
        "RERANK_BACKEND": "local",
        "LLM_BACKEND": "api",
        "RETRIEVAL_MODE": "hybrid",
        "SESSION_STORE_BACKEND": "redis",
        "RATE_LIMIT_BACKEND": "redis",
        "INGEST_TASK_STORE_BACKEND": "redis",
        "USER_STORE_BACKEND": "pg",
        "AUDIT_LOG_BACKEND": "pg",
    },
}

# 每个后端需要的第三方包（import 名，用于依赖预检）。None 表示零依赖。
BACKEND_DEPENDENCIES: dict[str, dict[str, str | None]] = {
    "PARSER_BACKEND": {"pymupdf": "fitz", "docling": "docling", "video": None},
    "EMBEDDING_BACKEND": {"deterministic": None, "local": "sentence_transformers", "api": "openai"},
    "VECTORSTORE_BACKEND": {"memory": None, "chroma": "chromadb", "milvus": "pymilvus"},
    "RERANK_BACKEND": {"deterministic": None, "local": "sentence_transformers", "off": None},
    "LLM_BACKEND": {"mock": None, "api": "openai", "off": None},
    # 状态后端：memory 零依赖；redis 需 redis-py。
    "SESSION_STORE_BACKEND": {"memory": None, "redis": "redis"},
    "RATE_LIMIT_BACKEND": {"memory": None, "redis": "redis"},
    "INGEST_TASK_STORE_BACKEND": {"memory": None, "redis": "redis"},
    "OBJECT_STORE_BACKEND": {"local": None, "minio": "minio"},
    "DOCUMENT_STORE_BACKEND": {"json": None, "memory": None, "pg": "psycopg2"},
    "USER_STORE_BACKEND": {"memory": None, "pg": "psycopg2"},
    "AUDIT_LOG_BACKEND": {"memory": None, "jsonl": None, "pg": "psycopg2"},
    # jieba 是可选增强：配了 jieba 没装包会启动自检提示，运行时仍回退 char 不崩。
    "BM25_TOKENIZER": {"char": None, "jieba": "jieba"},
}


def validate_runtime(cfg: Settings | None = None) -> list[str]:
    """运行时自检：返回问题列表，空列表表示配置一致、依赖齐全。

    检查三类问题：
    1. TIER 名义档位与各 BACKEND 实际实现是否匹配（名义实不符）。
    2. 选中的后端所需第三方包是否已安装（避免跑到一半 ImportError）。
    3. 关键安全配置：api 档缺 key、JWT 用默认密钥。

    为什么返回列表而不是直接抛异常？
    - 让调用方决定严格程度：本地验证脚本全量报告，API 启动只 warning，
      CI 可把非空列表当失败。设计成"纯函数 + 数据"而非"带副作用的断言"，
      才容易测试和复用。
    """
    import importlib.util

    cfg = cfg or settings
    problems: list[str] = []

    # ① 名义实一致性
    expected = TIER_BACKEND_EXPECTATIONS.get(cfg.TIER)
    if expected is None:
        problems.append(f"未知 TIER={cfg.TIER!r}，应为 prototype/local-prod/enterprise")
    else:
        for key, want in expected.items():
            actual = getattr(cfg, key)
            if actual != want:
                problems.append(
                    f"档位不一致: TIER={cfg.TIER} 期望 {key}={want!r}，实际 {actual!r}"
                )

    # ② 依赖预检：只查当前实际选中的后端
    for backend_key, mapping in BACKEND_DEPENDENCIES.items():
        backend = getattr(cfg, backend_key)
        dep = mapping.get(backend, "__UNKNOWN__")
        if dep == "__UNKNOWN__":
            problems.append(f"未知 {backend_key}={backend!r}，无依赖映射")
        elif dep is not None and importlib.util.find_spec(dep) is None:
            problems.append(
                f"缺少依赖: {backend_key}={backend!r} 需要包 {dep!r}（pip install 后重试）"
            )

    # ③ 关键安全/凭证配置
    if cfg.EMBEDDING_BACKEND == "api" and not cfg.LLM_API_KEY:
        problems.append("EMBEDDING_BACKEND=api 但未配置 LLM_API_KEY")
    if cfg.LLM_BACKEND == "api" and not cfg.LLM_API_KEY:
        problems.append("LLM_BACKEND=api 但未配置 LLM_API_KEY（生成会失败）")

    # ④ 生产档安全红线：prototype 档仅用于本地验证，允许默认密钥与 demo 签发接口；
    #    local-prod / enterprise 档必须收紧，否则 JWT 身份可被任意伪造（越权）。
    #    与 TIER 绑定而非一刀切，是为了不破坏 prototype 档的开箱可用与现有测试。
    if cfg.TIER != "prototype":
        if cfg.JWT_SECRET == JWT_DEFAULT_SECRET:
            problems.append("生产档禁止使用默认 JWT_SECRET，必须通过环境变量覆盖")
        if demo_token_issuer_enabled(cfg):
            problems.append("生产档禁止开启 DEMO_TOKEN_ISSUER（可伪造任意租户 admin token）")
        if not cfg.AUTH_ENABLED:
            problems.append("生产档禁止 AUTH_ENABLED=false（所有请求将落入 default 租户）")
        # 找回密码邮件：生产档禁止只用 console（重置链接只会进日志，等于把重置权交给能看日志的人）
        if cfg.PASSWORD_RESET_ENABLED and cfg.EMAIL_BACKEND == "console":
            problems.append(
                "生产档开启 PASSWORD_RESET_ENABLED 时禁止 EMAIL_BACKEND=console，"
                "请配置 SMTP 或关闭找回密码")
        if cfg.PASSWORD_RESET_ENABLED and cfg.EMAIL_BACKEND == "smtp" and not cfg.SMTP_HOST:
            problems.append("EMAIL_BACKEND=smtp 但未配置 SMTP_HOST")

    # ⑥ 企业 SSO（OIDC）：开启时必填项必须齐全，否则登录按钮点了也必然失败
    if cfg.OIDC_ENABLED:
        if not cfg.OIDC_ISSUER:
            problems.append("OIDC_ENABLED=true 但未配置 OIDC_ISSUER")
        elif not cfg.OIDC_ISSUER.startswith(("https://", "http://")):
            problems.append("OIDC_ISSUER 必须是 http(s) 地址")
        if not cfg.OIDC_CLIENT_ID:
            problems.append("OIDC_ENABLED=true 但未配置 OIDC_CLIENT_ID")
        if not cfg.OIDC_REDIRECT_URI:
            problems.append("OIDC_ENABLED=true 但未配置 OIDC_REDIRECT_URI")

    return problems


def demo_token_issuer_enabled(cfg: Settings | None = None) -> bool:
    """demo 签发接口是否开启：显式配置优先，否则按档位决定。

    prototype 档默认开启（原型/测试可签 token），生产档默认关闭。
    抽成函数是为了让 main.py 与 validate_runtime 共用同一套判定，不出现两处逻辑漂移。
    """
    cfg = cfg or settings
    if cfg.DEMO_TOKEN_ISSUER is not None:
        return cfg.DEMO_TOKEN_ISSUER
    return cfg.TIER == "prototype"
