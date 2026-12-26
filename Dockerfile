# 多阶段构建：Node 阶段编译前端，Python 阶段只带产物。
# 为什么不在 Python 镜像里装 Node：镜像体积会大几百 MB，且 Node 只在构建期需要。
# 产物 dist/ 是纯静态文件，运行时和 Python 镜像完全兼容。

# ===== Stage 1: 构建前端 =====
FROM node:22-alpine AS frontend-build
WORKDIR /frontend
COPY frontend/package.json frontend/package-lock.json* ./
RUN npm ci --no-audit --no-fund || npm install --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# ===== Stage 2: API 运行时 =====
FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt requirements-prod.txt ./
RUN pip install --no-cache-dir -r requirements-prod.txt

COPY app/ ./app/
COPY scripts/ ./scripts/
COPY data/ ./data/
# 只拷前端构建产物，不带 node_modules 和源码
COPY --from=frontend-build /frontend/dist ./frontend/dist

RUN useradd --create-home --shell /bin/bash kb && chown -R kb:kb /app
USER kb

EXPOSE 8000

# W3 双探针分工：镜像层探 liveness（进程存活，挂了才重启容器）；
# 编排层（docker-compose/K8s）探 /health/ready（下游就绪，失败摘流量不重启）。
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health/live')" || exit 1

CMD ["uvicorn", "app.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
