# 从原型到生产：架构诊断、改进清单与部署方案

> 本文回答三个问题：当前架构到底处在什么水平？上生产要补什么？怎么部署？
> 所有结论基于对 `app/` 全部实现的逐行复核，不是泛泛而谈。

> **状态更新（2026-12-26，P0 可运行性补齐已合并）**：P0/P1/P2/P3 与 W0–W3 的工程改造均已合入 `main`；
> PR #14 补齐生产后端依赖清单，PR #15 修复 readiness 按启用后端探测对应 DSN、异步建库任务状态可切 Redis 多副本共享。
> 本文保留原始诊断与清单，并逐项标注完成状态。真正未落地的是**真集群联调 / 配置中心 / 监控告警**，
> 不是代码骨架。验证基线：`340 passed / 6 skipped`，`verify_local.py` 7/7。

---

## 一、架构诊断：诚实的自我评价

### 1.1 已经具备的生产级设计

| 设计 | 代码位置 | 为什么是生产级的 |
|---|---|---|
| 抽象契约层 | `app/interfaces.py` | 5 个 `Protocol` 用结构化子类型，第三方库（Docling/Chroma）无需继承我们的类即可接入，符合依赖倒置原则 |
| 配置驱动工厂 | `app/factory.py` | 唯一读配置处、懒加载重依赖，换实现只改环境变量，业务代码零 `if TIER ==` |
| 版本化 namespace | `factory.active_namespace()` | 索引名来自**实际 embedder 的 model_id**，与 metadata 版本标记同源，蓝绿迁移不误判 |
| 级联检索 | `retriever.py` + `reranker_local.py` | 双塔召回 + 交叉编码精排，rerank 分数独立重排，兼顾速度与精度 |
| 分层配置覆盖 | `tenancy/registry.py` | 只存差异、来源追踪，解决几万租户配置爆炸 |
| 空结果短路 | `rag_service.py` | 无证据不调 LLM，防幻觉的第一性设计 |
| 对象存储 / 元数据分离 | `services/object_store.py`、`services/document_store_pg.py` | 原文走 MinIO、元数据走 PG，本地档仍可零依赖运行 |
| 异步建库状态机 | `services/ingest_tasks.py` | `pending→parsing→chunking→embedding→done/failed`，幂等 chunk_id + 批量 embed；`TaskStore` 可切 Redis 多副本共享 |
| LLM 熔断降级 | `generation/circuit_breaker.py`、`factory.py` | 连续失败跳闸后返回检索片段，答案标 `degraded=true`，避免 worker 池被拖垮 |
| 双探针 | `observability/healthcheck.py`、`api/main.py` | `/health/live` 只判进程，`/health/ready` 按启用后端探下游（PG 区分 `PG_DSN` 与 `DOCUMENTS_PG_DSN`），失败 503 摘流量 |

### 1.2 原型替身与生产替换项（均可通过配置切换）

| 组件 | prototype 档实现 | local-prod / enterprise 档实现 |
|---|---|---|
| Embedding | `DeterministicEmbedder`（md5 哈希，无语义） | `LocalEmbedder` Qwen3-Embedding-0.6B / `ApiEmbedder`（独立端点） |
| Rerank | `DeterministicReranker`（2-gram 重叠） | `LocalReranker` Qwen3-Reranker（CrossEncoder）/ vLLM Rerank |
| LLM | `MockLLM`（抽取式，会选错证据） | `OpenAILikeLLM`（DeepSeek 等）+ `CircuitBreakerLLM` 熔断包装 |
| 向量库 | `InMemoryStore`（进程内存，重启丢失） | Chroma 持久化 / Milvus（`partition_key` 租户分区） |
| 租户注册表 | 内存 dict（重启丢失） | PostgreSQL + Redis 共享会话/限流/建库任务状态 |
| 原文存储 | 本地文件路径 | MinIO / S3（`ObjectStore` 契约） |
| 文档元数据 | JSON 文件 | PostgreSQL（`DocumentStore` 契约） |
| 迁移脚本 | 只打印日志的骨架 | `scripts/migrate_qwen3.py` 五步真跑（建绿→双写→影子读→切流→回滚） |

### 1.3 已修复：租户身份伪造漏洞（P0 / PR #6）

**原问题**：`Question.tenant_id` 在 POST body 里，客户端可任意伪造，冒充其他租户查询。
**现状**：租户身份由服务端签发的 JWT 解析（`Depends(get_current_tenant)`），请求体里的 `tenant_id` 仅管理端调试用，普通用户请求一律忽略；无 token 401，跨租户访问被拒。demo token 签发接口仅 prototype 档开放，生产必须设置 `JWT_SECRET` 并关闭 `DEMO_TOKEN_ISSUER`。这是 to B 产品的红线，已由 `tests/test_security.py` / `tests/test_p0_hardening.py` 固化。

---

## 二、生产级改进清单（按优先级分层）

> 状态标记：✅ 已合入 `main`；🟡 部分完成（代码有骨架，外部资源/服务未接）；⬜ 未落地（部署或平台阶段）。
> P0/P1/P2/P3 分别对应 PR #6/#7/#8/#9，W0–W3 对应 PR #10/#11/#12。

### P0：不补不能上线（✅ 已完成，PR #6）

**① 身份与安全（✅ 账号密码 + MFA + 企业 SSO + 会话续期 + 审计 + 邮箱闭环 已补齐）**
- ✅ 账号密码登录：`users` 表（PG）或内存演示账号（prototype）；PBKDF2-HMAC-SHA256 加盐哈希（默认 60 万次迭代，常量时间校验），`/auth/login`、`/auth/me`、`/auth/change-password`
- ✅ 管理员账号管理：`/users` 创建/列表、停用/启用、切换角色、重置密码、重置 MFA；禁止停用/降级当前登录账号与最后一个可用管理员（防自锁）
- ✅ MFA（TOTP + 恢复码）：本地账号可自助绑定（`/auth/mfa/setup` → `/auth/mfa/enable`），登录第一步只发 5 分钟 `mfa_token`（purpose=mfa，不能访问业务接口），`/auth/mfa/verify` 提交 6 位动态码或一次性恢复码才换 access token；同时间步防重放、恢复码只存哈希且用一次即作废、二次验证按 IP + 用户名限流（默认 5 次/分钟）；关闭需密码 + 验证码双重确认；启用/关闭/管理员重置都会让旧 token 失效
- ✅ 企业 SSO（OIDC Authorization Code + PKCE）：`/auth/sso/login` → IdP → `/auth/sso/callback`；state 是自包含 HMAC 签名串（带 nonce 与 PKCE verifier，无服务端会话存储），id_token 只接受 RS256 并以 JWKS 验签，校验 iss / aud / exp / nonce；回调后发一次性 ticket 302 回前端 `/sso/callback` 再换 token（access_token 不出现在 URL）；首次登录按 `sub` JIT 建号（role=user），同名本地账号拒绝接管；停用账号/租户拒绝登录；SSO 账号的 MFA 由 IdP 负责
- ✅ 旧 token 立即失效：JWT 带 `sub` + `tv`，鉴权时回查账号状态与 `token_version`；停用、改密、重置密码、MFA 变更后旧 token 下一次请求即 401
- ✅ refresh token 无感续期：登录/刷新时发不透明随机串（只存 SHA-256 哈希），`POST /auth/refresh` 每次轮换并返回新 token；已用 token 再次出现判定为重放，吊销整个会话家族（`family_id`）并写审计；`POST /auth/logout` 吊销当前会话家族；存储跟随 `RATE_LIMIT_BACKEND`（memory 单进程 / Redis 多副本共享，`SET NX` 原子标记已用）；改密/重置 MFA/停用账号通过 `token_version` 让旧 refresh token 同步失效（`REFRESH_TOKEN_TTL_SECONDS` 默认 7 天）
- ✅ 安全审计日志：`AUDIT_LOG_BACKEND` 三后端 `memory`（环形有界）/ `jsonl`（追加文件）/ `pg`（`auth_audit_logs` 表，生产档自检要求）；覆盖登录成功/失败/限流、MFA 启用/关闭/重置、改密、SSO 登录结果、refresh 重放、管理员账号操作等；`GET /audit/logs` 仅 admin，支持 action/actor/target/tenant_id/outcome 过滤与分页；审计写失败不阻断业务（记 `audit_write_failed` 结构化日志）
- ✅ 邮箱验证与找回密码：`users.email` 全局唯一（PG 唯一索引 `lower(email)`），改邮箱需密码校验且改后旧验证链接作废；一次性 token 只存哈希（TTL 默认 15 分钟，按 IP 限流），`/auth/forgot-password` 统一返回文案防账号枚举，`/auth/reset-password` 先校验口令策略再消费 token（策略不合法不烧链接），重置成功后旧 token 与 refresh token 全部失效；邮件发送可切 SMTP（`EMAIL_BACKEND=smtp`），生产档禁止 `console` 且找回密码开启时自检报错
- ✅ 登录防护：失败统一文案（不泄露账号是否存在）、账号不存在时做 dummy 哈希等时校验、按 IP + 用户名的失败限流（生产走 Redis）
- ✅ JWT 鉴权，租户身份从 token 解析（见 1.3），body 里的 tenant_id 被忽略
- ✅ per-tenant 限流（Redis 共享配额）：防止单租户打爆 LLM 配额
- ✅ 输入校验：问题长度上限、prompt injection 标记与拒绝
- 🟡 密钥管理：`LLM_API_KEY` / `JWT_SECRET` / `OIDC_CLIENT_SECRET` 走环境变量，生产建议接 Secret Manager（代码不绑定具体 vault）；MFA 的 TOTP 密钥目前存 `users.mfa_secret` 字段，生产建议做字段级加密
- ⬜ 企业身份扩展剩余：LDAP / SCIM 目录同步、TOTP 密钥字段级加密、HttpOnly Cookie 会话存储（当前 token 存 localStorage）

**② 数据持久化（✅ 主体，PR #10）**
- ✅ 租户配置落 PostgreSQL；文档元数据走 `DocumentStore`（PG 实现），原文走 `ObjectStore`（MinIO 实现）
- ✅ 向量库可切 Milvus（COSINE + `partition_key_field="tenant_id"` 租户分区），Chroma 仍可用于 local-prod
- ✅ 异步建库流水线：状态机 + 幂等 chunk_id + 批量 embed，避免重试产生重复向量
- ⬜ 备份与恢复：向量库快照 + 关系库定期备份（部署运维阶段）

**③ 可观测性（✅ 基础，🟡 平台化）**
- ✅ 结构化日志（JSON）+ trace_id 贯穿全链路
- ✅ 健康检查分 readiness（`/health/ready`，按启用后端探下游，PG 分别探 `PG_DSN` / `DOCUMENTS_PG_DSN`）和 liveness（`/health/live`，只判进程）
- ⬜ OpenTelemetry 链路追踪：解析→检索→重排→生成每段耗时（未接）
- ⬜ 核心指标看板：QPS、P95 延迟、首字延迟、召回空结果率、引用校验失败率、租户配额使用率（未接）

### P1：上生产后影响质量（✅ 主体完成，PR #7 / #11）

**④ 离线建库流水线（✅ PR #10）**
- ✅ 异步建库：`POST /documents/upload/async` 返回 task_id，`GET /documents/tasks/{task_id}` 查状态；`TaskStore` 可切 Redis（`INGEST_TASK_STORE_BACKEND`，多副本共享），执行器为进程内线程池（可替换为 Celery/RQ）
- ✅ 状态机：`pending → parsing → chunking → embedding → done/failed`，失败写入 failed
- ✅ 增量更新：文档 `content_hash` 比对，重复上传直接复用；变更按 doc_id 删旧 chunk 再插新
- ✅ 批量 embed：W0+W1 改为 batch 32/64，不再逐条 `embed([text])`
- ✅ 幂等 chunk_id：`hash(doc_id + chunk_index + content_hash)`，重试不产生重复向量

**⑤ 检索质量增强（✅ PR #9 / #11）**
- ✅ **混合检索**：向量 + BM25（中文 `jieba`，未装自动回退字符 bigram），RRF 融合排序；精确串整体保留
- ✅ 查询改写：结合 `session_id` 会话历史把口语化追问补成独立检索句（只改检索 query）
- ✅ small-to-big：检索用子块、prompt 喂父段全文，缓解命中片段脱离上下文
- ✅ 元数据过滤下推：tenant_id / namespace 在向量库层过滤
- ✅ 结果缓存：可切 Redis，key 含 tenant + namespace + 查询参数，切流自动失效
- ⬜ rerank 服务化：当前进程内 CrossEncoder，未独立部署批量打分

**⑥ 生成质量增强（✅ 主体）**
- ✅ 流式输出（SSE）：`/ask/stream` 边生成边返回
- ✅ 引用校验：检查答案里的 `[n]` 是否真对应 chunk 内容，防编造引用
- ⬜ 结构化输出：JSON schema 约束（答案/引用/置信度分离）未做
- ✅ prompt 版本管理：`PROMPT_VERSION=v1|v2`，支持 A/B 测试
- ✅ 多轮对话：会话历史存储 + query rewrite（`SESSION_STORE_BACKEND` 可切 Redis）

### P2：规模化与团队效率（🟡 代码就绪，平台未落地）

**⑦ 弹性与高可用**
- ✅ 在线服务无状态化：会话/限流计数/建库任务状态可切 Redis，多副本共享；`/health/live` + `/health/ready` 供 K8s 探活摘流量
- ✅ 熔断降级：LLM 连续失败跳闸后返回检索片段，答案标 `degraded=true`（W3）
- ✅ 推理地址解耦：`EMBEDDING_BASE_URL` 可独立部署 embedding，留空回退 `LLM_BASE_URL`
- ⬜ HPA 按 QPS 扩缩容、vLLM 独立扩缩（GPU/CPU 分离）、Milvus 集群化与分片（部署阶段）

**⑧ 评测与反馈闭环**
- ✅ 评测集：`data/eval/golden.json` 50 条问题-标准答案-证据三元组
- ✅ RAGAS 四指标：faithfulness / answer_relevancy / context_precision / context_recall，真模型 judge
- ✅ 回归门禁：改 prompt / 换模型必须跑评测，指标不降才准上线；实测基线 0.98/0.94/0.72/0.86
- ✅ 线上反馈：点赞/点踩接口 + 会话日志落 `data/eval/feedback.jsonl`
- 🟡 自动挖掘 bad case 并补进评测集：有数据留存，未做自动闭环

**⑨ CI/CD**
- ✅ GitHub Actions：push → 单测 → 全链路验证 → 评测门禁；分支保护已实测拦截退化
- ✅ 蓝绿切流：`scripts/release_cli.py` 确定性分流 + 步长护栏 + 原子切流 + 秒级回滚
- 🟡 配置中心（Nacos/Apollo）：当前靠环境变量/脚本切 `ACTIVE_NAMESPACE`，未接配置中心（部署阶段）

---

## 三、部署方案

### 3.1 三级演进路径

```
阶段 A 本地原型：单进程 uvicorn + 内存/Chroma + prototype 档（默认，零依赖可跑）
   ↓ 验证业务逻辑
阶段 B 单机生产：docker-compose 起全套依赖，local-prod / enterprise 档代码已就绪（W0–W3）
   ↓ 验证正确性与性能
阶段 C 集群生产：K8s + Milvus 集群 + vLLM 推理服务 + 配置中心（⬜ 未落地部署，代码已留开关）
```

### 3.2 阶段 B：docker-compose 单机部署（✅ 物料已落地）

`deploy/docker-compose.yml` 已包含下列服务，并配置 `depends_on.condition: service_healthy` 与 Redis 密码：

服务组成：
| 服务 | 镜像 | 作用 |
|---|---|---|
| api | 自建 Dockerfile | FastAPI 在线服务，非 root + `/health/ready` 健康检查 |
| postgres | postgres:16 | 租户 / 文档元数据（首次启动自动执行 `schema.sql`） |
| redis | redis:7 | 共享会话 / per-tenant 限流 / 建库任务状态 / 检索缓存（W3，`requirepass`） |
| chroma | chromadb/chroma | 默认向量库；enterprise 档可切 Milvus |
| minio | minio | 原始文件对象存储（W0+W1） |
| embed/rerank | 进程内加载 | 可经 `EMBEDDING_BASE_URL` 指向独立服务（未部署） |

关键配置：
- 环境变量从 `.env.prod` 注入，默认值仅供本地；生产必须覆盖 `JWT_SECRET` / `REDIS_PASSWORD` / `PG_PASSWORD`，账号存储用 `USER_STORE_BACKEND=pg` 并由 `scripts/create_user.py` 创建管理员
- 日志 stdout 输出，交给 logrotate / 采集器
- API 健康检查探 `/health/ready`；`/health/live` 供进程级探活
- 数据卷持久化：postgres data、redis data、chroma data、minio data、release data

### 3.3 阶段 C：K8s 集群部署（⬜ 未落地）

- **无状态 API**：Deployment + HPA（按 CPU/QPS 扩容），ConfigMap 存配置、Secret 存密钥
- **模型服务**：vLLM 独立 Deployment，embedding/rerank/LLM 三个服务分开扩缩
- **向量库**：Milvus Operator 或 Helm Chart 部署集群，独立存储卷
- **异步任务**：Celery worker 独立 Deployment，队列长度驱动扩容
- **灰度发布**：namespace 版本化 + 配置中心切流，天然支持蓝绿；配合 K8s 的滚动更新做双层灰度
- **Ingress**：按租户域名/路径路由，TLS 终止

> 异步任务状态可外置 Redis（`INGEST_TASK_STORE_BACKEND=redis`，多副本共享）；执行器仍为进程内线程池，K8s 阶段再把执行器替换为独立队列 worker；在线服务本身已无状态化。

### 3.4 迁移上线流程（✅ 五步已由 `scripts/migrate_qwen3.py` 真跑）

1. 用新 embedding 建绿 collection（新 namespace），离线全量重建
2. 双写：增量文档同时写蓝绿两套
3. 影子读：线上 query 双查，只返回蓝结果，记录绿结果做质量对比
4. RAGAS 评测达标 → 原子切流到绿（当前靠环境变量 / `release_cli.py`，配置中心未接）
5. 观察期保留蓝索引 1~2 周，异常秒级回滚

真模型质量对比：哈希 0.50 → Qwen3 0.75（+0.25，4 题小样本演示，非严格 benchmark）。
