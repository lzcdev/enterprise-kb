# enterprise-kb

面向企业的多租户知识库 RAG 问答系统。从 RAG 全链路到 Agent 工作台，采用可平滑升级的三层架构，
同一套代码可切换 prototype / local-prod / enterprise 三档后端。

## 文档索引

- **[docs/PRODUCTION.md](docs/PRODUCTION.md)** — 架构体检、P0/P1/P2/P3 生产化清单（含完成状态）、docker-compose 与 K8s 部署方案、蓝绿迁移落地流程
- **[docs/ROLLOUT.md](docs/ROLLOUT.md)** — 生产级改造执行手册：五波次串行步骤、每步验收命令、资源需求总表
- **[docs/DEPLOY_GUIDE.md](docs/DEPLOY_GUIDE.md)** — 部署入门：五种部署方式对比、访问链路、PaaS 与云主机+Docker 上线路线
- **[docs/EVAL.md](docs/EVAL.md)** — 评测集与回归门禁：指标设计、真模型评测与防退化机制
- **[docs/FRONTEND.md](docs/FRONTEND.md)** — Vue 管理后台：页面功能、SSE 流式解析、JWT 边界、前后端联调与部署
- **[docs/AGENT.md](docs/AGENT.md)** — Agent 层：Function Calling、ReAct 循环、护栏、会话记忆
- **[docs/RELEASE.md](docs/RELEASE.md)** — CI/CD 与灰度蓝绿：流水线卡点、五步切流、护栏、workflow 配置与边界限制
- **[docs/DATA_VISUALIZATION.md](docs/DATA_VISUALIZATION.md)** — 数据流可视化：中间产物落库位置与查看方式

## 核心设计：可平滑升级的三层架构

```
业务代码（FastAPI）  →  抽象契约层（Protocol）  →  可替换实现层（按配置切换）
```

- **抽象隔离**：`app/interfaces.py` 定义核心 5 个 Protocol（Parser / Embedder / VectorStore / Reranker / LLM），SessionStore / RateLimiter / ObjectStore / DocumentStore / RetrievalCache 等扩展契约就近定义在对应模块，业务代码只依赖接口，不依赖具体实现。
- **配置驱动**：`app/factory.py` 是唯一读配置、实例化实现的地方；换档位只改环境变量，业务代码零改动。
- **版本化迁移**：namespace 编码模型版本；换 embedding 走蓝绿迁移（建新索引→双写→影子验证→原子切流→保留回滚窗口）。

## 技术栈（同一套代码，切换配置）

| 档位 | 解析 | Embedding | 向量库 | 重排 | 状态 |
|---|---|---|---|---|---|
| prototype | PyMuPDF | 确定性哈希（无语义） | 内存字典 | 关键词启发式 | 内存会话/限流，零依赖跑通全链路 |
| local-prod | Docling | Qwen3-Embedding-0.6B | Chroma | Qwen3-Reranker | Redis 共享会话/限流/建库任务状态（启动自检要求） |
| enterprise | Docling Serve | Qwen3-8B + vLLM | Milvus | vLLM Rerank | Redis 共享会话/限流/建库任务状态（启动自检要求） |

> 原型档的哈希/启发式**只验证控制流、无语义质量**；真语义需切到 local-prod 并安装重依赖。
> 各档位的能力边界见 [docs/PRODUCTION.md](docs/PRODUCTION.md)。

**状态后端与韧性护栏**（与上述档位独立组合，按需切换）：

| 配置项 | 默认 | 可选 | 说明 |
|---|---|---|---|
| `SESSION_STORE_BACKEND` | `memory` | `redis` | 会话记忆：多副本部署用 Redis 共享上下文 + TTL 自动过期 |
| `RATE_LIMIT_BACKEND` | `memory` | `redis` | 限流计数：多副本共享配额，避免 N 副本放大 N 倍限额 |
| `INGEST_TASK_STORE_BACKEND` | `memory` | `redis` | 异步建库任务状态：多副本下上传落 A、轮询落 B 也读到同一任务（避免 404）；Redis 档终态带原生 TTL |
| `LLM_TIMEOUT_SECONDS` / `LLM_MAX_RETRIES` | `30` / `2` | — | OpenAI SDK 原生超时与重试，防上游卡顿挂死 worker |
| `TOOL_TIMEOUT_SECONDS` | `10`（compose 部署默认 `60`） | — | 单工具执行超时，兜底护栏（调用方及时返回）；本地 CPU 模型首轮冷启动 embedding+rerank 约 10~16s，10s 会误超时 |

**韧性与探针**（W3）：

| 配置项 | 默认 | 可选 | 说明 |
|---|---|---|---|
| `LLM_CIRCUIT_ENABLED` | `false` | `true` | LLM 熔断：连续失败跳闸后快速失败，避免 worker 池被拖垮；打开时降级为返回检索片段（答案带 `degraded=true`） |
| `LLM_CIRCUIT_FAILURE_THRESHOLD` / `_COOLDOWN_SECONDS` / `_HALF_OPEN_CALLS` | `5` / `60` / `1` | — | 熔断参数：连续失败阈值 / 冷却时长 / 半开试探请求数 |
| `EMBEDDING_BASE_URL` | 空 | URL | embedding 独立部署端点；留空回退 `LLM_BASE_URL`（单端点部署兼容） |
| 探针端点 | — | — | `/health/live` 进程存活（挂了才重启）、`/health/ready` 按启用后端探测对应 DSN/依赖（PG 区分租户库 `PG_DSN` 与文档库 `DOCUMENTS_PG_DSN`；失败 503 摘流量，不重启）；原 `/health` 保留兼容 |

**账号与访问控制**（账号密码 + MFA + 企业 SSO + 会话续期 + 审计）：

| 配置项 | 默认 | 可选 | 说明 |
|---|---|---|---|
| `USER_STORE_BACKEND` | `memory` | `pg` | 账号存储：memory 仅 prototype（内置演示账号）；local-prod / enterprise 启动自检要求 `pg`（PostgreSQL `users` 表，不预置默认口令） |
| `USERS_PG_DSN` | 空 | DSN | 账号库连接串；留空回退 `PG_DSN` |
| `ACCESS_TOKEN_TTL_SECONDS` | `3600` | — | access token 有效期；改密/重置密码/停用账号/MFA 变更会让旧 token 立即失效（token_version + 实时状态校验） |
| `REFRESH_TOKEN_TTL_SECONDS` | `604800`（7 天） | — | refresh token 有效期（不透明随机串，只存 SHA-256 哈希）；`POST /auth/refresh` 每次刷新轮换（rotation）并返回新 `refresh_token`，已用 token 再次出现视为重放，吊销整个会话家族（family_id）；存储跟随 `RATE_LIMIT_BACKEND`（memory 单进程 / Redis 多副本共享），改密/重置 MFA/停用账号会让旧 refresh token 同步失效（token_version） |
| `LOGIN_MAX_ATTEMPTS` / `LOGIN_WINDOW_SECONDS` | `10` / `60` | — | 登录失败限流（按 IP + 用户名分桶，生产走 Redis 共享） |
| `MFA_ENABLED` / `MFA_ISSUER` | `true` / `enterprise-kb` | — | 本地账号自助绑定 TOTP（RFC 6238，6 位 / 30 秒 / 允许 ±1 时间步）；`/auth/mfa/setup` → `/auth/mfa/enable`，启用后登录第一步只发 5 分钟 `mfa_token`（purpose=mfa，不能访问业务接口），`/auth/mfa/verify` 提交动态码或一次性恢复码才换 access token；同时间步防重放、恢复码用一次即作废 |
| `MFA_MAX_ATTEMPTS` / `MFA_WINDOW_SECONDS` / `MFA_CHALLENGE_TTL_SECONDS` | `5` / `60` / `300` | — | 二次验证失败限流（按 IP + 用户名）与 mfa_token 有效期；关闭 MFA 需密码 + 动态码/恢复码双重确认；管理员可用 `/users/{username}/reset-mfa` 兜底 |
| `OIDC_ENABLED` / `OIDC_PROVIDER_NAME` | `false` / `企业 SSO` | — | 企业 SSO（OIDC Authorization Code + PKCE）：`/auth/sso/login` → IdP 授权页 → `/auth/sso/callback` → 一次性 ticket 302 回前端 `/sso/callback` → `/auth/sso/exchange` 换本地 JWT；access_token 不出现在 URL |
| `OIDC_ISSUER` / `OIDC_CLIENT_ID` / `OIDC_CLIENT_SECRET` / `OIDC_REDIRECT_URI` / `OIDC_SCOPES` | 空 / 空 / 空 / 本机回调 / `openid profile email` | — | IdP 接入参数；id_token 只接受 RS256（JWKS 验签），校验 iss / aud / exp / nonce；state 为自包含 HMAC 签名串（带 PKCE verifier），无需服务端会话存储 |
| `OIDC_AUTO_PROVISION` / `OIDC_DEFAULT_TENANT` | `true` / `default` | — | 首次 SSO 登录自动建号（role=user，归属默认租户）；按 IdP 的 `sub` 映射（display name 变化不会产生新账号）；同名本地账号存在时拒绝自动接管。关闭后须管理员预先建号 |
| `FRONTEND_BASE_URL` / `SSO_TICKET_TTL_SECONDS` | `http://127.0.0.1:5173` / `60` | — | SSO 回调后前端地址与一次性 ticket 有效期（多副本部署 ticket 存 Redis，跟随 `RATE_LIMIT_BACKEND=redis`） |
| `AUDIT_LOG_BACKEND` / `AUDIT_LOG_PATH` / `AUDIT_LOG_MAX_MEMORY` | `memory` / `data/audit/auth_audit.jsonl` / `5000` | `memory` / `jsonl` / `pg` | 安全审计日志：记录登录成功/失败/限流、MFA 启用/关闭/重置、改密、SSO 登录、refresh 重放、管理员用户操作等；`memory` 环形缓冲、`jsonl` 追加文件、`pg` 写 `auth_audit_logs` 表（local-prod / enterprise 自检要求 `pg`）；`GET /audit/logs` 仅 admin 可按 action/actor/target/tenant_id/outcome 过滤分页查询；审计写失败只记结构化日志不阻断业务 |
| `PASSWORD_RESET_ENABLED` | `true` | — | 找回密码开关（`/auth/forgot-password` → `/auth/reset-password`，一次性 token 只存哈希，TTL 见下）；统一返回文案防账号枚举；生产档 `EMAIL_BACKEND=console` 时自检报错 |
| `EMAIL_TOKEN_TTL_SECONDS` / `EMAIL_MAX_ATTEMPTS` / `EMAIL_WINDOW_SECONDS` | `900` / `5` / `60` | — | 邮箱验证 / 找回密码一次性 token 有效期与按 IP 限流 |
| `EMAIL_BACKEND` / `SMTP_*` | `console` / — | `console` / `smtp` | 邮件发送：console 只写结构化日志（本地体验）；smtp 走 `SMTP_HOST/PORT/USERNAME/PASSWORD/FROM/STARTTLS/TIMEOUT_SECONDS`，启用时必须有 `SMTP_HOST` |

> 账号相关入口：`/auth/login`、`/auth/refresh`（轮换）、`/auth/logout`（吊销会话家族）、`/auth/email`（改邮箱需密码，全局唯一）、`/auth/email/verify-request`、`/auth/email/verify`、`/auth/forgot-password`、`/auth/reset-password`、`/auth/options`（登录页读取 SSO / 找回密码开关）。仍未实现：LDAP / SCIM 目录同步、HttpOnly Cookie 存储、MFA TOTP 密钥字段级加密。首次部署创建管理员见 `scripts/create_user.py`（支持 `--email`）；SSO 账号不能走本地密码登录与找回密码。prototype 档的演示口令仅用于本地体验，生产档自检禁止内存账号存储。

**检索模式**（与档位独立组合）：

| 配置项 | 默认 | 可选 | 说明 |
|---|---|---|---|
| `RETRIEVAL_MODE` | `vector` | `hybrid` | `hybrid` = BM25 + 向量两路召回用 RRF 融合，救回型号/订单号等精确串；生产档（local-prod/enterprise）由启动自检要求 `hybrid` |
| `RRF_K` / `HYBRID_VECTOR_K` / `HYBRID_BM25_K` | `60` / `20` / `20` | — | RRF 平滑常数与两路召回条数 |
| `BM25_TOKENIZER` | `char` | `jieba` | BM25 分词器：`char` 字符 bigram（零依赖，精确串整体保留）；`jieba` 中文分词（需装包，未装自动回退 `char`） |

> 混合检索的 BM25 索引按 namespace 懒建，文档数变化时自动重建；灰度期蓝绿索引各用各的索引。
> 默认 `vector` 保持原型档零依赖与历史行为一致，生产建议显式切 `hybrid`。演示见 `scripts/show_hybrid.py`。

**检索质量增强**（W2，全部默认关闭，按需开启）：

| 配置项 | 默认 | 可选 | 说明 |
|---|---|---|---|
| `QUERY_REWRITE_ENABLED` | `false` | `true` | 用会话历史把"它质保多久"补成独立检索句；需请求带 `session_id`，改写只影响检索 query 不改用户看到的问题 |
| `SMALL_TO_BIG_ENABLED` | `false` | `true` | 检索用子块、prompt 喂父段全文，缓解命中片段脱离上下文；入库时多存一份父文本 |
| `RETRIEVAL_CACHE_ENABLED` / `RETRIEVAL_CACHE_BACKEND` | `false` / `memory` | `true` / `redis` | 召回结果缓存，key 含 tenant + namespace + 查询参数，切流换 namespace 自动失效 |
| `RETRIEVAL_CACHE_TTL_SECONDS` | `300` | — | 缓存条目存活时长 |
| `PROMPT_VERSION` | `v1` | `v2` | prompt 模板版本：`v2` 强化资料不足判定（逐条核对/禁止外推），支持 A/B |

> 五项增强均为"新增开关 + 默认关闭"：prototype 零依赖档与历史行为完全一致，故障一律静默回退到基础链路。

> 内存档会话带 TTL（`SESSION_TTL_SECONDS`）与容量上限，防止被遗弃的 session_id 泄漏内存。
> Redis 包延迟导入：prototype/CI 档零依赖；选 redis 后端才需 `pip install redis`。

## 完成进度（截至 2026-12-31，账号密码 + MFA + SSO + 会话续期与审计已补）

- [x] 任务 1 项目骨架：配置（pydantic-settings）、数据契约（pydantic）、抽象接口（Protocol）、组件工厂
- [x] 任务 2 文档解析与切分：PyMuPDF/Docling 双解析器、递归字符切分 + 标题上下文、多格式测试数据
- [x] 任务 3 Embedding 与向量存储：三档 Embedder/VectorStore、namespace 版本化、chunk→向量可视化（PCA 散点）
- [x] 任务 4 检索与重排：双塔召回 + 交叉编码重排级联、相似度阈值防幻觉、租户过滤
- [x] 任务 5 LLM 生成与 FastAPI：三段式 prompt、`[n]` 引用溯源、RAGService 编排、`/health` + `/ask` 接口
- [x] 任务 6 多租户体系：四层配置覆盖链、身份闸门、越权状态码映射、租户管理接口
- [x] P0 安全加固（PR #6）：JWT 鉴权、异常脱敏、启动自检、per-tenant 限流
- [x] P1 链路一致性（PR #7）：灰度分流、解析器工厂、向量删除
- [x] P2 韧性加固（PR #8）：超时护栏、状态外置
- [x] P3 混合检索（PR #9）：RRF 工厂切换、namespace 隔离 BM25
- [x] W0+W1 数据地基（PR #10）：Milvus / MinIO / PG 元数据 / 异步建库流水线（幂等 chunk_id、批量 embed）
- [x] W2 检索与生成质量（PR #11）：hybrid 默认化、中文分词、query rewrite、small-to-big、结果缓存、prompt 版本化
- [x] W3 多副本与高可用（PR #12）：Redis 共享会话/限流、`/health/live` + `/health/ready` 双探针、LLM 熔断降级、embedding 端点解耦
- [x] P0 生产可运行性补齐（PR #14 / #15）：生产后端依赖清单进镜像、readiness 按启用后端探测对应 DSN、异步建库任务状态可切 Redis 多副本共享
- [x] 真实后端接线与多副本修复（PR #16）：Chroma 支持服务端 HttpClient、MinIO 接入文档服务与 readiness 探针、PG 存储断线重连、建库失败清理孤儿对象、检索缓存引入代次失效
- [x] 账号密码身份体系：UserStore（memory / PG）、PBKDF2-HMAC-SHA256 加盐哈希、`/auth/login`、`/auth/me`、自助改密、管理员 `/users` 账号管理（停用/角色/重置密码）、登录失败限流与账号管理控制台；停用/改密后旧 token 立即失效
- [x] MFA 与企业 SSO：本地账号 TOTP 绑定 / 动态码 / 一次性恢复码、mfa_token 挑战凭证与防重放、管理员重置 MFA；OIDC Authorization Code + PKCE、签名 state、RS256 id_token 验签、JIT 建号与一次性 ticket 换 token
- [x] 会话续期、审计与邮箱闭环：refresh token 轮换与重放检测（会话家族吊销、可切 Redis）、`/auth/logout`、安全审计日志（memory / jsonl / pg，`GET /audit/logs` 仅 admin）、邮箱绑定/验证（全局唯一）、忘记/重置密码（一次性 token 只存哈希，防账号枚举）、前端静默续期 + 找回密码/验证邮箱/审计日志页面
- [x] CI/CD 与灰度蓝绿：GitHub Actions 四道卡点 + 分支保护门禁（已实测拦截）、状态机切流与秒级回滚。见 [docs/RELEASE.md](docs/RELEASE.md)
- [x] 真语义模型蓝绿迁移：哈希 0.50 → Qwen3 0.75（+0.25），15 项测试固化模型-索引联动。见 [docs/ROLLOUT.md](docs/ROLLOUT.md)
- [x] Vue 管理后台 + Agent 工作台（PR #4/#5）：登录/文档管理/流式问答/租户配置/效果看板，Function Calling 双实现 + ReAct + 会话记忆
- [x] RAGAS 评测门禁：50 题真模型评测 0.98/0.94/0.72/0.86，回归门禁不退化。见 [docs/EVAL.md](docs/EVAL.md)

## 快速开始

```bash
# 环境准备（Python 3.13）：原型档只需要轻量依赖
python -m venv .venv
.venv/bin/pip install -r requirements-ci.txt

# ★ 一键本地验证：7 层全链路（配置/解析/检索/生成/API/评测门禁/测试）
.venv/bin/python scripts/verify_local.py

# 全量单元测试（340 passed / 6 skipped）
.venv/bin/python -m pytest -q

# 前端控制台：后端 + Vite 双终端启动（详见 docs/FRONTEND.md）
# 登录演示账号（prototype 档内置，密码均为 admin123）：
#   admin（default / 管理员）· law_admin（law_firm / 管理员）· startup_user（startup / 普通用户）
# 生产档（USER_STORE_BACKEND=pg）不预置口令，首次部署创建管理员：
#   .venv/bin/python scripts/create_user.py --username admin --role admin --tenant default
.venv/bin/python -m uvicorn app.api.main:app
cd frontend && npm install && npm run dev   # http://127.0.0.1:5173

# 蓝绿发布五步演示（影子读/灰度分流/切流/回滚）
.venv/bin/python scripts/show_release.py

# 效果评测 + 回归门禁（退化超容忍度则 exit 1，CI 可直接用）
.venv/bin/python scripts/run_eval.py --verbose

# 端到端问答（原型档，零依赖）
.venv/bin/python scripts/show_rag.py "七天无理由退款怎么申请？"

# 多租户三大能力演示（隔离 / 配置覆盖 / 越权拦截）
.venv/bin/python scripts/show_tenancy.py

# 波次1 持久化验证：两个独立进程模拟服务重启，证明数据落盘不丢
pip install -q psycopg2-binary chromadb          # 轻量依赖，无需 key/GPU
.venv/bin/python scripts/verify_pg_persistence.py      # 租户配置跨进程持久化
.venv/bin/python scripts/verify_chroma_persistence.py  # 向量索引跨进程持久化
# PG 集成测试（需本机 PG，默认跳过以免影响 CI）
KB_PG_TEST=1 .venv/bin/python -m pytest -q tests/test_tenancy_pg.py
# 切到 PG 后端：TENANT_STORE_BACKEND=pg PG_DSN=postgresql://... \
#   DOCUMENT_STORE_BACKEND=pg DOCUMENTS_PG_DSN=postgresql://... .venv/bin/python ...

# W3 高可用：多副本共享状态 + 熔断 + 双探针（需本机起 Redis）
# 说明：local-prod/enterprise 档启动自检要求 redis 后端；prototype 档仍可零依赖运行
SESSION_STORE_BACKEND=redis RATE_LIMIT_BACKEND=redis INGEST_TASK_STORE_BACKEND=redis \
  LLM_CIRCUIT_ENABLED=true .venv/bin/python -m uvicorn app.api.main:app
curl http://127.0.0.1:8000/health/live   # 进程存活
curl http://127.0.0.1:8000/health/ready  # 下游依赖就绪，失败返回 503 摘流量

# 波次2 真模型蓝绿迁移：Deterministic(蓝) → Qwen3(绿) 完整五步
.venv/bin/python scripts/migrate_qwen3.py              # 控制流（零依赖，CI 可跑）
pip install -q torch transformers sentence-transformers  # 真模型依赖（首次）
HF_ENDPOINT=https://hf-mirror.com .venv/bin/python scripts/migrate_qwen3.py --quality
                                                        # 追加真模型质量对比（自动下载模型）
# 模型-索引联动的 15 项防回归测试
.venv/bin/python -m pytest -q tests/test_model_namespace_binding.py


# 启动 HTTP 服务并调试 Swagger 文档
.venv/bin/python -m uvicorn app.api.main:app --reload
# 浏览器打开 http://127.0.0.1:8000/docs
```

## 本地工程化（持续迭代的基础）

- **诚实默认**：`config.py` 默认 prototype 档（pymupdf/哈希/内存/mock），名义档位与实际后端一致，开箱可跑；`validate_runtime()` 启动时自检档位一致性与依赖齐全。
- **部署物料**：`Dockerfile`（API 容器，非 root + 健康检查）+ `deploy/docker-compose.yml`（postgres/redis/chroma/minio/api）+ `deploy/schema.sql`（租户表，PG 首次启动自动建表）。
- **评测门禁**：`data/eval/golden.json` 50 条标注集 + `app/eval/` 手写 RAGAS 四指标与回归门禁（真 judge 基线 0.98/0.94/0.72/0.86）。见 [docs/EVAL.md](docs/EVAL.md)。
- **CI/CD**：`.github/workflows/ci.yml` 四道卡点（编译/测试/全链路验证/评测门禁），PR 合并前自动拦退化。
- **灰度蓝绿**：`app/release/` 状态机 + `scripts/release_cli.py`，确定性租户分流、步长护栏、原子切流、秒级回滚；CD workflow 手动触发。见 [docs/RELEASE.md](docs/RELEASE.md)。

## 演示脚本一览

| 脚本 | 看什么 |
|---|---|
| `show_chunks.py` | 文档 → ParsedSection → chunk 全过程，可调 size/overlap |
| `show_video.py` | 视频切分：固定窗口 vs 场景边界，可对比 |
| `show_embedding.py` | chunk → 向量 → 入库 → 检索全链路 |
| `visualize_vectors.py` | 生成自包含 HTML：向量 PCA 散点 + 逐维热力图 + 检索排行 |
| `show_retrieval.py` | 粗召回 vs 精排的顺序变化 |
| `show_rag.py` | 端到端：问题 → 带引用答案 → 溯源 |
| `show_tenancy.py` | 数据隔离 / 配置覆盖 / 越权拦截 |
| `show_hybrid.py` | 纯向量 vs BM25+RRF 混合检索 |
| `show_release.py` | 蓝绿五步：影子读 / 灰度分流 / 切流 / 回滚 |
| `release_cli.py` | 发布控制命令行（workflow 与手动共用） |
| `verify_local.py` / `run_eval.py` | 一键验证 / 评测门禁（CI 卡点） |
| `migrate_embedding.py` | Embedding 蓝绿迁移骨架（历史原型版） |

## 目录结构

```
app/
  config.py           全局配置（pydantic-settings，配置外置）
  models.py           数据契约（DocumentMeta/Chunk/Source/Question/Answer）
  interfaces.py       抽象契约层（5 个 Protocol）
  factory.py          组件工厂（配置驱动 + 蓝绿切流锚点）
  rag_service.py      RAG 全链路编排（检索→重排→生成，空结果短路）
  ingestion/          文档与视频解析切分（loader + splitter + video_segmenter）
  retrieval/          向量化、存储、检索、重排
  generation/         prompt 构造、引用解析、LLM 封装
  tenancy/            租户注册表、配置覆盖链、越权校验、PG store
  security/           JWT 鉴权、账号与 MFA、OIDC SSO、refresh token、审计日志、邮件验证与找回密码、限流（波次0 + 身份体系）
  observability/      trace_id 全链路日志（波次0）
  eval/               评测框架 + 回归门禁
  release/            蓝绿状态机 + 灰度分流 + 回滚（可换配置中心）
  api/                FastAPI 服务（/health /ask /tenants /auth）
scripts/              演示脚本 + verify_local / run_eval / release_cli
docs/                 架构设计 + 生产改造 + 部署 + 评测 + 发布 + 可视化
.github/workflows/    CI 质量门 + CD 部署与灰度发布
deploy/               docker-compose + schema.sql
data/eval/            评测集 golden.json + 基线 baseline.json + 报告
tests/                42 个测试文件，340 passed / 6 skipped
```

## 架构特性

1. **可拔插**：核心 Protocol + 配置工厂（状态/存储/缓存契约就近定义），换模型/存储只改配置，业务代码零分支。
2. **级联检索**：双塔粗召回 + 交叉编码精排，兼顾速度与精度；rerank 分数独立重新排序。
3. **防幻觉**：相似度阈值 + 空结果短路 + prompt 约束 + `[n]` 引用溯源四重保障。
4. **多租户**：四层配置覆盖链（只存差异）+ 身份闸门 + 数据隔离，支持几万租户。
5. **平滑升级**：namespace 编码模型版本 + metadata 版本标记，蓝绿迁移可回滚。
6. **多模态**：可拔插视频切分策略，时间戳贯穿契约，支持跳转播放溯源。
7. **账号与权限**：用户名密码登录（PBKDF2 加盐哈希、登录失败限流、停用/改密后旧 token 立即失效），`user` / `admin` 角色隔离；本地账号支持 TOTP 多因素与一次性恢复码；企业 SSO（OIDC + PKCE）单点登录；refresh token 轮换 + 重放检测实现无感续期，账号关键动作写安全审计日志（可切 PostgreSQL），邮箱验证与找回密码闭环，账号表可切 PostgreSQL。
