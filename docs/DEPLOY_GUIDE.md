# 部署指南：从本地到公网可访问

> 说明部署模型与三条可选路线，按环境约束和成本选择。

---

## 一、部署模型

部署是把本地运行的代码迁移到一台**长期运行、具备公网 IP、可对外服务**的机器上。

所有部署方式都在回答三个问题：

| 问题 | 不同答案 → 不同方式 |
|---|---|
| 代码运行在哪个环境？ | 本机 / 平台托管 / 云主机 / 多机集群(K8s) |
| 外部如何访问？ | 临时地址(ngrok) / 平台分配地址 / 自有域名+DNS |
| 依赖如何供给？ | 手动安装 / 平台自动安装 / 容器打包 |

## 二、五种方式对比（按复杂度递增）

| 方式 | 本质 | 成本 | 适用场景 | 备注 |
|---|---|---|---|---|
| **内网穿透** | 本机运行，开公网隧道 | 免费~几十/月 | 临时演示 | 本机停服即中断 |
| **PaaS（Render/Railway）** | 连 GitHub，平台自动构建托管 | 免费额度~几十/月 | 快速验证 | 无需管理主机 |
| **云主机 ECS** | 租远程 Linux，自行配置环境 | 30~100元/月 | 单机生产 | 需自行维护 |
| **Docker 容器** | 环境+代码打包成镜像 | 云主机费+免费工具 | 单机生产标准 | 通常与 ECS 配合 |
| **K8s 集群** | 多机编排、自动扩缩 | 数百元/月起 | 多实例规模化 | 运维成本较高 |

## 三、访问链路：一次请求经过什么

```
浏览器 → DNS解析(域名转IP) → HTTPS加密 → 云主机安全组(放行端口)
       → Nginx反向代理(SSL终结/转发) → FastAPI应用 → 向量库/PostgreSQL/LLM
```

术语说明：
- **域名 + DNS**：`ask.example.com` → 服务器 IP，配置域名后添加 A 记录。
- **HTTPS 证书**：Let's Encrypt 免费，Nginx 或平台自动配置。
- **安全组**：云厂商虚拟防火墙，默认全关，必须手动放行 80/443，否则外部无法连通。
- **反向代理 Nginx**：处理证书、转发请求，使应用不直接暴露公网。
- **容器**：代码+环境打包的标准单元，保证构建环境一致性。

---

## 四、路线 A：PaaS 平台

以 **Render** 为例（Railway/Fly.io 类似），无需管理服务器命令行。

### 前提
1. 代码已推到 GitHub（本项目 remote 已有，需要先 push 当前分支）。
2. 注册 Render 账号（可用 GitHub 登录）。

### 步骤
1. **准备启动命令**：Render 用 `uvicorn`，在根目录建 `Procfile`：
   ```
   web: uvicorn app.api.main:app --host 0.0.0.0 --port $PORT
   ```
   注意 `--host 0.0.0.0`（不能是 127.0.0.1，否则外部访问不到）和 `$PORT`（平台动态分配）。

2. **锁定依赖**：确保 `requirements.txt` 完整（本项目已有）。

3. **创建服务**：Render 控制台 → New → Web Service → 连接 GitHub 仓库 →
   - Runtime: Python 3
   - Build Command: `pip install -r requirements.txt`
   - Start Command: 上面的 uvicorn 命令
   - 点 Create Web Service

4. **配环境变量**：在 Environment 里加：
   - `AUTH_ENABLED=true`
   - `JWT_SECRET=<随机长字符串>`
   - `DEMO_TOKEN_ISSUER=false`（生产环境须关闭 demo 签发）
   - `LLM_BACKEND=api` + `LLM_API_KEY=<api key>`

5. **拿网址**：部署成功后平台给 `https://xxx.onrender.com`，直接访问 `/docs` 验证。

### 已知限制
- **冷启动**：免费档久不访问会休眠，首次请求延迟 15~30 秒。
- **大模型文件**：本地 Qwen3（几 GB）上传不便，该路线适用于 mock/deterministic 档或纯 API 档验证。
- **数据不持久**：免费档重启后文件丢失，正式数据需接外部数据库（PostgreSQL）。

---

## 五、路线 B：云主机 + Docker

以**阿里云/腾讯云 ECS** 为例（2核4G，约 100 元/年）。

### 步骤 1：准备服务器并连接
- 选择 Ubuntu 22.04，设置 root 密码。
- 在安全组放行 22(SSH)、80、443 端口。
- SSH 登录：`ssh root@<公网IP>`

### 步骤 2：装 Docker
```bash
# Ubuntu 一键装 Docker
curl -fsSL https://get.docker.com | sh
docker --version
```

### 步骤 3：上传代码
```bash
# 本机执行：传输项目到服务器（不含 .venv）
rsync -av --exclude '.venv' --exclude '.git' enterprise-kb/ root@<公网IP>:/opt/enterprise-kb/
```

### 步骤 4：把 API 加进 compose
在 `deploy/docker-compose.yml` 的 services 里加：
```yaml
  api:
    build: ..
    command: uvicorn app.api.main:app --host 0.0.0.0 --port 8000
    ports:
      - "8000:8000"
    env_file: ../.env.prod
    depends_on:
      - postgres
      - redis
      - chroma
```

### 步骤 5：写 Dockerfile（项目根目录）
```dockerfile
FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
EXPOSE 8000
CMD ["uvicorn", "app.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
```

### 步骤 6：启动
```bash
cd /opt/enterprise-kb
docker-compose -f deploy/docker-compose.yml up -d --build
docker-compose logs -f api   # 查看启动日志
curl http://localhost:8000/health   # 本机连通性检查
```

### 步骤 7：配域名 + HTTPS（可选）
- 买域名 → 加 A 记录指向服务器 IP → 等 DNS 生效。
- 装 Nginx + Certbot 免费证书：
```bash
apt install nginx certbot python3-certbot-nginx -y
certbot --nginx -d ask.example.com   # 自动配 HTTPS
```
- Nginx 配置把 443 的请求转发到 `http://localhost:8000`。

### 步骤 8：验证
浏览器访问 `https://ask.example.com/docs`，调 `/auth/token` 拿 token，再调 `/ask`。

### 已知限制
- **安全组未放行** → 外部无法连通，需先检查安全组规则。
- **host 配置为 127.0.0.1** → 容器外无法访问，须使用 0.0.0.0。
- **密钥明文进代码** → 使用 `.env.prod` + Docker secrets，不得提交到 git。
- **数据卷未挂载** → 容器重建后数据丢失，compose 中须挂载 volume。

---

## 六、路线 C：K8s

管理多实例、需要自动扩缩容和故障自愈时采用 K8s。
流程：编写 Deployment/Service YAML → 打包镜像推到镜像仓库 → kubectl apply →
配置 Ingress 和 HPA。适用能力：无状态 API 水平扩容、模型服务独立扩缩、滚动发布、自愈。

---

## 七、路线选择建议

1. **验证阶段**：路线 A（Render）配合 mock 档，获取可访问的验证地址。
2. **单机阶段**：路线 B 使用 ECS 运行 Docker compose。
3. **能力补齐**：按 ROLLOUT.md 波次 1~3 补持久化、真模型、RAGAS 后重新部署。
4. **规模化阶段**：多实例需求出现时采用路线 C（K8s）。
