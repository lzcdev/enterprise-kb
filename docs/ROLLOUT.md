# 生产级改造执行手册

> 把 `PRODUCTION.md` 的"改什么"落成"按什么顺序改、每步做什么、要准备什么、怎么验收通过"。
> 五个波次严格串行：**先修正确性与安全，再补基础设施，再换真模型，最后上规模**。
> 依赖顺序不可颠倒：未完成正确性与安全加固前上集群，只是把未加固的服务部署到集群环境。

> **状态更新（2026-12-31）**：波次 0–3、真实后端接线修复与账号密码 / MFA / 企业 SSO 身份体系已完成并合入 `main`
> （PR #6/#7/#8/#9/#10/#11/#12）；波次 4.1 的 docker-compose 物料已落地，4.2 K8s 集群部署未做。
> 当前验证基线：`306 passed / 6 skipped`，`verify_local.py` 7/7。下文保留原始执行步骤，
> 并在每波次开头标注真实完成状态。

---

## 全局原则

1. **每一步都必须可回滚**：改配置开关能退回上一档，不删旧代码。
2. **每一步都有验收命令**：跑完贴出真实输出，不靠"我觉得对了"。
3. **每一步都补测试**：生产化不是加功能，是给已有功能加约束，测试数只增不减（当前 306 passed / 6 skipped，39 个测试文件）。
4. **依赖倒置不破**：新增实现一律走 `interfaces.py` 的 Protocol + `factory.py` 配置，不在业务代码里 `if backend == ...`。

---

## 波次 0 · 安全与可观测加固（零依赖，现在就能做）

**状态：✅ 已完成（PR #6 安全加固 + PR #9 混合检索）**。0.1–0.4 已落地；0.5 的 BM25 混合检索在 PR #9 中接入主链路并按 namespace 隔离索引。

**为什么排第一**：这是唯一"不改就 absolutely 不能上线"的一波，而且不需要任何 key、模型、Docker。先做它能立刻把项目从"裸奔"变成"有边界"。

### 0.1 租户身份从 token 解析（✅ PR #6 已修复）

- **原问题**：`Question.tenant_id` 在请求体里，客户端随便填别人的 id 就能查别人数据。
- **实现**：`app/security/auth.py` 提供 `get_current_tenant(authorization: str = Header(...)) -> str`：校验 JWT 签名（HS256，密钥从环境变量 `JWT_SECRET` 读）→ 从 payload 取 `tenant_id`。API 层用 `Depends(get_current_tenant)` 注入，`Question` 里的 `tenant_id` 仅管理端调试可用。
- **签发端**：`/auth/token` 接口已加（仅 prototype / 本地管理用），生产必须关闭 `DEMO_TOKEN_ISSUER` 并设置 `JWT_SECRET`。
- **验收（已通过）**：不带 token 请求 `/ask` → 401；带 A 租户 token 但 body 里写 B → 返回的仍是 A 的数据（证明 body 被忽略）；篡改 token 签名 → 401。

### 0.2 输入校验与 prompt injection 基础防护

- 问题长度上限（如 1000 字符）、空问题拒绝、常见注入模式（"忽略上面的指令"）记录日志并拒绝。
- 放在 API 层，用 pydantic `Field(max_length=...)` + 一个 `validate_question()` 函数。
- **验收**：超长问题返回 422；注入串返回 400 且日志里有标记。

### 0.3 trace_id 贯穿全链路 + 结构化日志

- 每个请求生成 `trace_id`（UUID），塞进 logging 的 `extra`，从 API → RAGService → Retriever → Generator 一路传。
- 日志改成 JSON 行（`{"ts":..., "trace_id":..., "stage":..., "elapsed_ms":...}`），stdout 输出。
- **验收**：一次 `/ask` 能在日志里看到 4 个 stage 的耗时，且 trace_id 相同。

### 0.4 引用校验（防 LLM 编造引用）

- Generator 解析出 `[n]` 后，检查被引用 chunk 的文本与答案句子是否有实质重叠，不通过就丢掉该引用并在答案标"引用存疑"。
- **验收**：注入一条假引用（MockLLM 故意输出 `[9]`）→ 被拦下并告警。

### 0.5 BM25 混合检索（生产 RAG 标配，✅ PR #9 已完成）

- **为什么**：向量检索对"型号 XJ-200"、"订单号 20241123"这类精确串很弱（有损压缩把字符序列拍扁了），BM25 恰好擅长。生产都用两者融合。
- **改法**：`app/retrieval/hybrid.py`，用 `rank_bm25`（纯 Python，很小）+ `jieba` 中文分词；向量 Top20 与 BM25 Top20 用 **RRF（Reciprocal Rank Fusion）** 融合：`score(d) = Σ 1/(k + rank_i(d))`，k 常取 60。不比原始分数（量纲不同），只比排名。
- **验收**：查"XJ-200 保修期"能命中含该型号的 chunk（纯向量档此前命中不了）；`show_hybrid.py` 打印两路各自 top 与融合后 top。

### 波次 0 产出

新增 `security/auth.py`、`retrieval/hybrid.py`；改 `api/main.py`、`generation/generator.py`、日志配置；新增 `scripts/show_hybrid.py`、`tests/test_security.py`、`tests/test_p0_hardening.py`、`tests/test_p3_hybrid.py`。
**测试数**：现已纳入全量 306 passed / 6 skipped。**不需要任何 key 或下载**。

---

## 波次 1 · 数据持久化（需要 Docker，不需要 key）

**状态：✅ 已完成（PR #10，W0+W1）**。PG 元数据、MinIO 原文、Milvus 向量、异步建库流水线均已接入；docker-compose 物料已落地。

**为什么排第二**：波次 0 把边界立住了，现在可以把"进程一停就没"的内存数据挪到磁盘。先做持久化再换模型，因为换模型要全量重建索引——总得先有个能持久的库。

### 1.1 起基础设施（docker-compose v1）

- 写 `deploy/docker-compose.yml`：postgres:16、redis:7、minio、chroma（先不上 Milvus，Chroma 够验证持久化链路，接口本来就兼容）。
- 你本机有 `docker-compose` v1（5.6.1），够用；没有 compose v2 插件不影响。
- 数据卷挂到 `deploy/volumes/`，写进 `.gitignore`。

### 1.2 租户注册表落 PostgreSQL

- `app/tenancy/store_pg.py`：实现与内存注册表一致的接口（换实现不改调用方，这是 `interfaces.py` 抽象的价值兑现）。三张表：`tenants`、`documents`、`ingest_tasks`。
- 用 `psycopg2-binary`（轻），连接池用 `psycopg2.pool`。
- **验收**：服务重启后租户配置还在；`show_tenancy.py` 改用 PG 后端跑通。

### 1.3 向量切 Chroma 持久化

- `VECTORSTORE_BACKEND=chroma`，namespace 仍编码模型版本。全量灌一遍样本数据，停服务再启动，数据还在。
- **验收**：重启前后同一 query 返回相同的 top chunk id。

### 1.4 原文存 MinIO（✅ PR #10 已完成）

- `ObjectStore` 契约 + 本地 / MinIO 双实现；上传原文走 `OBJECT_STORE_BACKEND=minio`，向量库 metadata 只存 `object_key`，不再依赖本地路径。
- **验收**：`tests/test_object_store.py` 用 FakeClient 覆盖 MinIO 路径，删掉本地文件后仍可从对象存储取回原文；`tests/test_document_store_pg.py` 验证 PG 元数据。
- **诚实边界**：CI 不装真实 MinIO 服务，真库联调留部署阶段；`deploy/docker-compose.yml` 已提供 minio 服务与卷挂载。

### 1.5 本波次实际完成与验收记录

| 子项 | 状态 | 验收命令 | 实测结果 |
|---|---|---|---|
| 注册表存储抽象 | ✅ | `pytest -q` | 全量 306 passed / 6 skipped（默认内存档不变） |
| 租户配置落 PG | ✅ | `verify_pg_persistence.py` | 双进程模拟重启，配置与覆盖链都在 |
| 空库播种 | ✅ | 独立空库 + `TENANT_STORE_BACKEND=pg` | default/law_firm/startup 自动写入 |
| PG 集成测试 | ✅ | `KB_PG_TEST=1 pytest tests/test_tenancy_pg.py` | 5 passed |
| 向量落 Chroma | ✅ | `verify_chroma_persistence.py` | 双进程重启前后 top3 id 完全一致 |
| 向量切 Milvus | ✅ | `pytest -q tests/test_milvus.py` | FakeClient 覆盖 COSINE/AUTOINDEX、partition key、表达式转义；真库未联调 |
| 文档元数据落 PG | ✅ | `pytest -q tests/test_document_store_pg.py` | DocumentStore 契约 + PG 实现通过 |
| 原文存 MinIO | ✅ | `pytest -q tests/test_object_store.py` | ObjectStore 契约 + MinIO 实现通过（FakeClient），真库未联调 |
| 异步建库流水线 | ✅ | `pytest -q tests/test_ingest_pipeline.py` | 状态机 + 幂等 chunk_id + 批量 embed |

**环境说明**：Docker daemon（colima）在虚拟机内，无法用宿主机的 HTTP 代理拉镜像；
改用本机已装的 PostgreSQL 18（brew）验证持久化，连接串 `postgresql://lzc@127.0.0.1:5432/enterprise_kb_test`。
这不影响代码正确性——`PGTenantStore` 只认 DSN，不关心 PG 跑在容器还是本机。

**踩坑记录**（都已写进测试）：
1. psycopg2 对 JSONB 列自动反序列化：读回已是 dict/list，再 `json.loads()` 会 TypeError。
2. Python list 传给 JSONB 列会被适配成 PG `text[]`，报类型不匹配；必须用 `psycopg2.extras.Json` 包装。
3. store 连接不关，测试删库报 `database is being accessed by other users`；补 `close()`。

### 资源需求
- Python 包：`psycopg2-binary`、`chromadb`、`minio`、`pymilvus`（延迟导入，CI 不装真依赖）
- Docker 镜像：postgres/redis/minio/chroma 四个（约 1-2GB 下载）；`deploy/docker-compose.yml` 已写好，真镜像未在本机拉取
- **不需要任何 key**

---

## 波次 2 · 真语义模型（需要下载模型，不需要 key）

**为什么排第三**：库持久化了，才有意义谈"换更好的 embedding 重建索引"。这一波是从"看流程"跨到"看质量"的关键，因为能用真实数据对比前后差距。

### 2.1 装推理依赖

- `pip install torch transformers`（arm64 macOS 有原生 wheel，你 24G 内存跑 0.6B 模型没问题）。约 1-2GB 下载。

### 2.2 接入 Qwen3-Embedding-0.6B

- 已有的 `LocalEmbedder` 骨架就是为这一刻写的，补上真正的模型加载和 batch encode。
- 注意点：加 query 指令前缀、L2 归一化、batch 32（历史版本逐条 embed 是性能坑，已在 W0+W1 修复）。
- 模型权重 HuggingFace 公开，**不需要 token**；国内网络若慢可设 `HF_ENDPOINT=https://hf-mirror.com`。

### 2.3 接入 Qwen3-Reranker-0.6B

- `LocalReranker` 同理，交叉编码器批量打分。
- **关键验收**：同一批 query，对比 deterministic 档和真语义档的 Top1 与分数。之前的 `show_embedding.py` 分数只有 0.0488，真语义档应该显著更高。

### 2.4 用 namespace 蓝绿迁移，不覆盖旧索引

- 新模型建新 namespace → 全量重建 → 影子读对比 → 切 `ACTIVE_NAMESPACE` → 保留旧索引观察期。
- 这正是 `PRODUCTION.md` 3.4 的流程，这一波把它从纸面变成你做过的实事。

### 资源需求
- Python 包：`torch`、`transformers`、`accelerate`（约 1-2GB）
- 模型权重：Qwen3-Embedding-0.6B + Qwen3-Reranker-0.6B（约 2.4GB，**无需 token**）
- **不需要任何 API key**

### ✅ 实际完成状态（2026-11-24）

**已完成**：
- 2.1 推理依赖已装：`torch 2.15.0` / `transformers 4.57.6` / `sentence-transformers 5.7.0`
  （arm64 wheel，走阿里云 pip 镜像）。
- 2.2 Qwen3-Embedding-0.6B 已接入并真跑通：模型经 `hf-mirror.com` 下载（HF 直连 502），
  编码输出 1024 维、`model_id=qwen-qwen3-embedding-0.6b`，与 namespace 标记同源。
- 2.4 蓝绿迁移做成了可执行脚本 `scripts/migrate_qwen3.py`，完整五步（建绿→双写→影子读→
  灰度放量→切流→回滚）全部真跑，控制流与真模型质量对比都验证通过。
- **关键工程修复：模型-索引联动**。原 `show_release.py` 用同一 embedder 查蓝绿两套索引，
  这在真模型场景是错的（哈希 query 向量查语义索引 = 噪音）。新增
  `factory.embedder_for_namespace()` 从 namespace 编码的 model_id 反推对应 embedder，
  `Retriever(bind_embedder_to_namespace=True)` 自动绑定。15 项测试固化此约束。

**2.3 Qwen3-Reranker-0.6B 已接入（修了一个真 bug）**：
原 `LocalReranker` 用 `AutoModelForSequenceClassification` 加载，但 Qwen3-Reranker 的
架构是 `Qwen3ForCausalLM`（生成式，无分类头）——那样加载会随机初始化分类头，打分全是噪音。
改用 `sentence_transformers.CrossEncoder`（内置 Qwen3-Reranker 专用 chat template +
yes token logit 取值）。实测相关文档 7.17 分 / 无关 -10.36 分。

**真实验收数据**（`data/eval/model_migration_report.json`）：

| 维度 | 蓝 / 对照 | 绿 / Qwen3 | 差异 |
|---|---|---|---|
| Embedding top1 命中率（4 条字面不重合 query） | Deterministic 0.500 | **0.750** | **+0.250** |
| Reranker 纠正误召回（口语化 query "买的东西不想要了能退吗"） | 确定性重排全 0 分，top1 仍是无关的价格文档 | **Qwen3 把退款文档提到 top1（4.22 分）** | 从错排到正确 |

> 诚实边界：4 题小样本演示，非严格 benchmark（样本小、query 是设计的）。
> 证明的是"语义模型 vs 哈希在字面不重合时的质量差距真实存在"，不能当 SOTA 分数引用。

**未完成 / 降级项（诚实标注，截至 W3）**：
- 真模型评测已单独产出 `data/eval/ragas_report_api.json`（50 题，0.98/0.94/0.72/0.86）；CI 回归门禁默认仍跑 prototype 档零依赖链路，两者刻意分离，避免把"原型对比"混进每次 PR 的门禁。
- ✅ batch encode 已在 W0+W1 完成（见 `app/services/document_service.py`），不再逐条 embed。
- 🟡 未实际部署 vLLM / TEI 独立推理服务；W3 已加 `EMBEDDING_BASE_URL` 可指向独立 embedding 端点（留空回退 `LLM_BASE_URL`），但仍是配置能力，不是已联调的运行态。

---

## 波次 3 · 真 LLM 与自动评测（✅ 已完成，PR #4 / #5）

**状态**：API key 已提供并完成 50 题真模型评测；后续复跑仍需有效 key。生成侧接 `OpenAILikeLLM`，W3 又包了 `CircuitBreakerLLM` 熔断降级。

**为什么排第四**：生成质量和评测都依赖一个真的 LLM。当时需要你提供一个 OpenAI 兼容 key（已提供）。

### 3.1 当时需要提供的（唯一必需项，已提供）

- **一个 OpenAI 兼容的 API key**，推荐 DeepSeek（`https://api.deepseek.com/v1`）。填到 `.env`：
  ```
  LLM_BACKEND=api
  LLM_API_KEY=sk-你的key
  LLM_BASE_URL=https://api.deepseek.com/v1
  LLM_MODEL=deepseek-chat
  ```
- 费用提示：评测跑 100 条问题大约几毛到几块钱，很便宜。
- **替代方案**：如果你不想给 key，可以用本地 vLLM 起一个 7B 模型当 judge，但要额外下载模型、配置更复杂——不推荐，除非你的数据不能出网。

### 3.2 接入真生成 + 流式输出

- `LLM_BACKEND=api` 已有 `OpenAILikeLLM` 骨架，补 SSE 流式接口 `/ask/stream`。
- **验收**：真 LLM 答案比 MockLLM 抽取式明显流畅，引用 `[n]` 正确。

### 3.3 RAGAS 自动评测闭环

- 装 `ragas`（及其依赖），用 DeepSeek 同时当生成模型和 judge 模型。
- 评测集：已落地为 `data/eval/golden.json` 50 条（问题 + 标准答案 + 证据），不再使用旧的 `data/eval_questions.json`。
- 四项指标：`faithfulness`（答案忠于证据）、`answer_relevancy`、`context_precision`、`context_recall`。
- 回归门禁脚本实际为 `scripts/run_eval.py` / `scripts/run_ragas_eval.py`：换 prompt 或模型后跑，指标不降才准合并。
- **验收**：产出一份评测报告（JSON + Markdown），四个分数有基线值；故意改坏 prompt 再跑，指标下降能被测出来。

### 波次 3 产出（✅ 已交付）

`scripts/run_eval.py`、`scripts/run_ragas_eval.py`、`scripts/show_llm_compare.py`；评测集 `data/eval/golden.json` 50 条；报告 `data/eval/ragas_report_api.json` / `.md` 与基线 `ragas_baseline_api.json`。

### ✅ 实际完成状态（2026-11-24）

- 真模型评测：`answer_llm=api-deepseek-chat`，`judge=api`，50 题，耗时约 219s。
- 四项指标：faithfulness **0.98** / answer_relevancy **0.94** / context_precision **0.72** / context_recall **0.86**。
- 与 `ragas_baseline_api.json` 四项完全一致，回归门禁不退化；W2/W3 改动后复跑仍不退化。
- `/ask/stream` SSE 已上线；引用校验与 prompt 版本化（`PROMPT_VERSION=v1|v2`）已落地。

---

## 波次 4 · 部署上线（需要云服务器，可选）

**状态**：4.1 ✅ 物料已落地（`Dockerfile` + `deploy/docker-compose.yml` + `schema.sql`），未在真机拉镜像联调；4.2 ⬜ 未做（需云服务器）。

**为什么排最后**：前面全对了，部署只是搬运；前面没对，部署就是把 bug 搬到云上按小时烧钱。

### 4.1 单机 docker-compose（✅ 物料已落地，本地未拉镜像联调）

- 写生产版 Dockerfile（多阶段构建、非 root 用户、依赖分层缓存）。
- `docker-compose.yml` 加 api 服务，环境变量从 `.env.prod` 读，密钥走 Docker secrets 不进镜像。
- 健康检查分 `/health/live`（进程活）和 `/health/ready`（依赖可用）。
- **验收**：`docker-compose up` 后 curl `/ask` 端到端通；`docker-compose down` 数据不丢。

### 4.2 K8s 集群（⬜ 未做，这一波才需要云服务器）

- 你需要提供：一台云主机（或托管 K8s 集群），建议 4C8G 起；域名可选。
- Deployment + HPA（无状态 API）、ConfigMap/Secret、Ingress（TLS）、Milvus Operator。
- CI/CD：GitHub Actions → 单测 → 评测门禁 → 构建镜像 → 推送 → 滚动更新。
- 配置中心（Nacos/Apollo）管理 `ACTIVE_NAMESPACE`，实现秒级蓝绿切流不重启。

### 资源需求
- 波次 4.1：**不需要云资源**，本机 Docker 就能做
- 波次 4.2：云服务器 1 台（4C8G 起）+ 可选域名/TLS 证书

---

## 资源需求总表（你问的"需要我提供什么"）

| 波次 | 当前状态 | 需要 key？ | 需要下载/工具 | 本机是否够用 |
|---|---|---|---|---|
| 0 安全可观测 | ✅ 已完成（PR #6/#9） | 不需要 | 无（纯代码） | ✅ 已完成 |
| 1 持久化 | ✅ 已完成（PR #10） | 不需要 | 4 个 Docker 镜像 + 4 个 Python 包 | ✅ 代码/物料完成，真镜像未拉 |
| 2 真语义模型 | ✅ 已完成 | 不需要（HF 权重公开） | torch/transformers + 2 个模型约 4.4GB | ✅ 24G 内存跑 0.6B 没问题 |
| 3 真 LLM + 评测 | ✅ 已完成（PR #4/#5） | 已提供；复跑需 key | ragas 包 | ✅ 50 题评测已产出 |
| 4 部署 | 4.1 ✅ 物料 / 4.2 ⬜ 未做 | 4.1 不需要 / 4.2 需要云服务器 | Docker 镜像 | 4.1 本机可做，4.2 需云资源 |

**资源总结**：波次 0~2 无需外部 key 且已完成；波次 3 的 key 已用于产出真模型评测基线，复跑需继续提供；波次 4 的单机 docker-compose 物料已备好，集群部署仍需一台云服务器。
