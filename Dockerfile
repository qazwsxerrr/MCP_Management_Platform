ARG NODE_IMAGE=docker.m.daocloud.io/library/node:22-alpine
ARG PYTHON_IMAGE=docker.m.daocloud.io/library/python:3.12-slim

# ==========================================
# Stage 1: 构建前端静态工作台 (frontend/dist)
# ==========================================
FROM ${NODE_IMAGE} AS frontend-builder

ARG NPM_REGISTRY=https://registry.npmmirror.com

WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund --registry="${NPM_REGISTRY}"

COPY frontend/ ./
RUN npm run build

# ==========================================
# Stage 2: 统一后端与独立 Mock MCP 运行镜像
# ==========================================
FROM ${PYTHON_IMAGE} AS runtime

ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# 先安装依赖以最大化层缓存复用（优先国内源，缺失包自动回源 PyPI）
COPY requirements.txt pyproject.toml ./
RUN pip install -i "${PIP_INDEX_URL}" --extra-index-url https://pypi.org/simple -r requirements.txt

# 拷贝平台后端、下游 Mock 与配置模板，并完成可编辑安装
COPY backend/ ./backend/
COPY mock_fleet/ ./mock_fleet/
COPY config/ ./config/
COPY langgraph.json ./
COPY --from=frontend-builder /build/frontend/dist ./frontend/dist

RUN pip install -e . --no-deps --no-build-isolation

EXPOSE 8000 8002 8003 8005

CMD ["langgraph", "dev", "--host", "0.0.0.0", "--port", "8005", "--no-browser", "--no-reload", "--allow-blocking"]
