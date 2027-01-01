# 前端控制台：从 API 到"能用的产品"

这是项目从"后端工具"迈向"to B 产品"的关键一块。对标萝卜塔这类企业智能体产品，**只有 Swagger 文档不算产品**——客户要的是能登录、能传文件、能问答、能看效果的界面。本前端用 Vue 3 + TypeScript + Element Plus 实现完整管理后台。

## 一、技术选型与理由

| 选型 | 理由 |
|---|---|
| Vue 3 组合式 API | 国内企业后台主流，模板语法直观；`script setup` 编译期优化好 |
| TypeScript | 前后端类型契约对齐——后端字段改了，前端编译期就报错，不会等运行时白屏 |
| Element Plus | 蚂蚁系企业后台组件库，表格/上传/表单开箱即用，不用自己造轮子 |
| Pinia | 状态管理：对话列表跨路由不丢、登录态全局可用 |
| Vite | 秒级热更新，构建产物是纯静态文件，后端可直接托管 |

## 一·五、设计系统与响应式（现代化改造）

早期版本只有几十行全局 CSS——固定的 220px 侧栏、写死 `:span="6"` 的栅格、平面卡片，是"能用的 demo"而不是产品。改造后建立 token 驱动的设计系统：

**设计 token（`styles.css` 的 `:root`）**：品牌色阶、语义色、中性色阶、侧栏深色、圆角/阴影/间距、动效曲线全部集中定义。关键点是**用 CSS 变量覆盖 Element Plus 主题**（`--el-color-primary` 等），让组件库原生控件和我们自定义卡片视觉统一——只改 `:root`，全站生效，不用逐个组件改样式。

**视觉层次**：渐变主按钮 + 柔光阴影、统计卡顶部彩色描边、状态徽章、微交互 hover 抬升（`@media (prefers-reduced-motion: reduce)` 自动降级）、骨架化空状态。登录页做成分屏设计：左侧品牌叙事（渐变+网格纹理+特性卡），右侧表单。

**响应式断点**：
- 侧栏在 <768px 自动切换为汉堡菜单 + 抽屉导航；宽屏可手动折叠（状态存 localStorage）
- 所有 `el-col` 用 `:xs/:sm/:md` 响应式（统计卡手机两列、租户页单列）
- 移动端隐藏顶栏租户标签（头像下拉里仍可查看）、快捷问题竖排、发送按钮收进输入框
- 指标网格 `repeat(4,1fr) → repeat(2,1fr)` 自适应

**两个验证踩坑（写在这里避免重复）**：
1. 页面入场动画原本含 `opacity: 0→1`，无头浏览器截图时停在中间帧导致整页发白。改为**只做位移动画**——即使截屏/弱设备停在中间帧，内容也完全可读。
2. Chrome headless 的 `--window-size=390` 实际 CSS 视口是 **500px**（有最小宽度限制），截出来的 390px 图片右侧被截是假象，不是布局 bug。真实验证要用 CDP 的 `Emulation.setDeviceMetricsOverride({width:390, mobile:true})`，再用 `document.documentElement.scrollWidth === window.innerWidth` 断言零横向溢出。

## 二、页面与功能

| 路由 | 页面 | 核心能力 |
|---|---|---|
| `/login` | 登录 | 账号密码登录（POST `/auth/login`）；已绑定 MFA 的账号自动切到第二步输入 6 位动态码或恢复码（`/auth/mfa/verify`）；启动时调 `GET /auth/options` 读取 SSO 按钮与「忘记密码？」入口；演示账号提示 |
| `/sso/callback` | SSO 回调 | 接收后端 302 传来的一次性 ticket，`POST /auth/sso/exchange` 换取 access token / refresh token 后跳转回原页面 |
| `/forgot-password` | 找回密码 | 输入用户名或邮箱申请重置（`POST /auth/forgot-password`），统一提示不暴露账号是否存在 |
| `/reset-password` | 重置密码 | 邮件链接 `?token=` 带入一次性 token，设置新密码（`POST /auth/reset-password`），成功后跳登录页 |
| `/verify-email` | 验证邮箱 | 邮件链接 `?token=` 自动 `POST /auth/email/verify`，展示成功/失效状态 |
| `/chat` | 问答工作台 | SSE 流式打字机、引用溯源折叠卡、有用/没用反馈、停止生成 |
| `/documents` | 知识库管理 | 拖拽上传+进度、文档列表、chunk 数/状态、删除、概览统计 |
| `/tenants` | 租户与配置 | 租户列表、四层配置覆盖链与来源标记（需 admin） |
| `/users` | 账号管理 | 账号列表（含邮箱与验证状态 / 登录方式 / MFA 状态）、新建账号（可填邮箱）、停用启用、切换角色、重置密码、重置 MFA（需 admin） |
| `/security` | 账号安全 | 当前账号自助：邮箱展示/修改（需密码）/发送验证邮件、修改密码、开启/关闭 MFA（base32 密钥与 otpauth 链接、一次性展示恢复码） |
| `/audit` | 审计日志 | 管理员筛选（action / outcome / actor / target）与分页查看安全审计记录（需 admin） |
| `/evaluation` | 效果看板 | RAGAS 四指标、用户反馈有用率、最近反馈明细 |

## 三、目录结构与每层职责

```
frontend/src/
├── api/
│   ├── client.ts        # axios 实例：baseURL、JWT 注入、401 静默续期（单飞 refresh + 重放原请求）、续期失败跳登录
│   ├── chat.ts          # /ask + /ask/stream（SSE 帧解析）
│   └── resources.ts     # 文档/反馈/评测看板的接口
├── stores/
│   ├── auth.ts          # 登录态、access / refresh token 持久化、refreshSession、logout（吊销会话家族）
│   └── chat.ts          # 消息列表、流式状态、反馈
├── router/index.ts      # 路由 + 守卫（前端第一道门，非安全边界）
├── layouts/MainLayout.vue  # 侧边栏+顶栏 shell
├── views/               # 页面视图（登录/SSO 回调/找回与重置密码/验证邮箱/问答/文档/租户/账号/账号安全/审计/看板）
├── types/index.ts       # 与后端 pydantic 模型对齐的 TS 类型
└── main.ts              # 应用入口：Pinia/Router/ElementPlus 装配
```

## 四、两个关键技术点

### 1. SSE 流式输出为什么不用 axios

axios 要等响应体完整才交给调用方，做不到打字机效果。用原生 `fetch` + `ReadableStream` 读 chunk，自己按 SSE 规范切帧（`\n\n` 分隔）。两个必须处理的细节：

- **粘包**：TCP 不保证一帧正好落在一个 chunk 里，用 `buffer` 存残留，凑齐空行再解析；
- **流结束**：后端发 `[DONE]` 标记 + `done` 事件携带 sources，前端在 `done` 里一次性设置引用（不能边流边解析引用，未完成的 `[n]` 会被误判）。

代码见 `src/api/chat.ts::askStream`。

### 2. 401 为什么放拦截器而不是每个组件处理

token 过期是全局事件。每个 API 调用点各写一遍 401 跳转，漏一处就是"页面挂着但数据全失败"的诡异 BUG。axios 响应拦截器单点兜底：收到 401 且本地有 refresh token 时，先走 `refreshSession()`（单飞 `refreshPromise`，并发 401 只发一次刷新）拿新 access token，再带 `_retried` 标记重放原请求；刷新失败才 `clearSession()` 并跳登录页（带 `redirect` 参数）。`/auth/login`、`/auth/mfa/verify`、`/auth/sso/*`、`/auth/refresh`、`/auth/logout` 这些认证端点自身豁免，401 留给页面展示错误。同理，JWT 请求头在请求拦截器统一注入，组件里看不到 token 细节。

## 五、本地启动与联调

```bash
# 终端 1：后端（8000）
.venv/bin/python -m uvicorn app.api.main:app --reload

# 终端 2：前端（5173，Vite 代理 /api → 8000）
cd frontend && npm install && npm run dev

# 浏览器打开 http://127.0.0.1:5173
```

端口冲突时：`VITE_API_TARGET=http://127.0.0.1:8001 npm run dev` 改代理目标。**务必确认代理指向的是本项目后端**——浏览器里登录报 `Method not allowed` 十有八九是代理打到了别的服务的 8000 端口（可用 `lsof -nP -iTCP:8000 -sTCP:LISTEN` 查是谁占着）。

**生产模式**：`cd frontend && npm run build` 生成 `dist/`，重启 FastAPI 后直接访问 `http://127.0.0.1:8000/`——后端 `StaticFiles` 托管静态资源并给 SPA 路由兜底（`app/api/main.py` 末尾）。Docker 多阶段构建已集成前端编译，一个镜像同时提供 API 和界面。

### 一个真实踩坑：开发/生产两种形态的 `/api` 前缀

前端 axios 和 fetch 的 `baseURL` 统一写 `/api`，但两条链路对前缀的处理不同：

| 形态 | 请求路径 | 谁剥离 `/api` | 后端收到 |
|---|---|---|---|
| 开发（Vite dev + proxy） | `/api/auth/token` | Vite `rewrite` | `/auth/token` |
| 生产（FastAPI 托管 dist） | `/api/auth/token` | 无人剥离 → **必须后端自己处理** | `/auth/token` |

早期后端只注册裸路径 `/auth/token`，生产形态下 `/api/auth/token` 命中不到接口，被 SPA 的 `@app.get("/{spa_path:path}")` 兜底按"路径匹配但方法不对"返回 **405 Method not allowed**——表现就是"点进入控制台报错"。同时 `/api/health` 被兜底返回 `index.html`（200 但 content-type 是 `text/html`），前端 JSON 解析也会崩。

修复（`app/api/main.py` 的 `strip_api_prefix` 中间件）：在 ASGI 层把 `scope["path"]` 的 `/api` 前缀剥掉，让两种形态共用一套路由。这样前端不用为不同部署方式维护两套 baseURL，后端也不必把每个接口注册两遍。回归测试见 `tests/test_api_prefix.py`（5 项：带前缀的登录/健康/问答、裸路径兼容、SPA 兜底不被破坏）。

## 六、安全边界（诚实说明）

- 前端路由守卫只防"手滑访问"，**真正的安全在后端 JWT**：租户身份来自 token，`/documents`、`/feedback` 全部按 token 里的 tenant_id 过滤，前端改 body 无效。
- 登录页是**账号密码登录**（`POST /auth/login`）：身份（租户/角色）由账号记录决定，客户端不能自报。已绑定 MFA 的账号第一步只拿到短期 `mfa_token`（auth store 不落 token），必须通过 `/auth/mfa/verify` 才建立会话；axios 拦截器对 `/auth/login`、`/auth/mfa/verify`、`/auth/sso/*` 的 401 不跳转，留给页面展示错误。`/auth/token` 演示签发接口在 prototype 档仍保留做兼容/联调，生产必须 `DEMO_TOKEN_ISSUER=false` 并切 `USER_STORE_BACKEND=pg`。
- 企业 SSO 登录：登录页读取 `GET /auth/sso/config` 决定是否显示 IdP 按钮；回调用一次性 ticket 换 token，access_token 不出现在 URL；SSO 账号的 MFA 由 IdP 负责，本地「账号安全」页只对本地账号开放绑定。
- 会话续期：access token 过期时由 axios 拦截器自动用 refresh token 轮换续期（单飞，失败才跳登录）；退出登录调 `/auth/logout` 吊销服务端会话家族。refresh token 与 access token 一样存 localStorage，生产应换 HttpOnly Cookie 防 XSS；仍未做：LDAP / SCIM 目录同步、CSP / 安全响应头（建议在反代统一加）。

## 七、端到端实测（真实命令输出）

```
登录 → POST /auth/login                     200，token 205 字符（账号 admin）
上传 → POST /documents/upload (客服FAQ.md) 201，7 chunks，status=ready
统计 → GET  /documents/stats                1 文档 / 7 chunks / deterministic-hash
问答 → POST /ask (忘记密码怎么办？)         命中并溯源到 客服FAQ.md
流式 → POST /ask/stream                     delta 帧 + done(sources) + [DONE]
反馈 → POST /feedback + GET /feedback/stats  有用率 1.0
页面 → GET / 与 /chat                       200 text/html（SPA 兜底正常）
构建 → npm run build                        ✓ 1703 modules，2.05s
```
