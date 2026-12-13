# MCP Management Platform

面向多来源工具的无状态 **MCP 管理平台**：将海量下游 MCP 工具收敛为固定 3 个网关工具（`search_tools` / `describe_tool` / `call_tool`）+ 权威审批元数据资源（`gateway://tools/approval`），提供混合检索重排、RBAC 权限隔离、三层缓存、影子快照与发布门禁、人工审批流式对话与可视化治理工作台。

---

## 核心能力

- **控制面 / 数据面进程级故障隔离**：数据面网关（`mcp-gateway`）与控制面（`mcp-control`）完全拆分进程与生命周期，经 Nginx（`mcp-ingress :8000`）统一对外路由；控制面停服期间，数据面保持最后一次正式配置视图继续服务，并支持不依赖控制面独立冷重启。
- **无状态 FastMCP 网关（`/mcp`）**：对外固定暴露 `search_tools`、`describe_tool`、`call_tool` 与已鉴权资源 `gateway://tools/approval`，结合 JWT 验签与带外 `_meta` 上下文透传，彻底隔离业务入参与身份字段。
- **混合检索与精排**：PostgreSQL (`pgvector`) 稠密检索 + 本地正式配置视图 BM25 稀疏检索 + RRF 融合 + 在线 Cross-Encoder Rerank + MMR 去重，配合渐进式 Schema 披露降低上下文 Token 占用。
- **三层缓存与实时同步**：① 下游协议 `ttlMs` 元数据缓存 + 网关本地正式配置视图（`PublishedConfigView`）、② Redis 检索缓存（绑定版本与可见工具哈希）、③ 白名单结果缓存与写后实体标签失效；通过 Redis Pub/Sub 推送 + 定期全量核对保持多实例配置一致。
- **统一接入治理与影子发布**：控制面通过官方 MCP 订阅（`Client.listen(tools_list_changed=True)`，旧协议回退 `MessageHandler`）+ 定时轮询自动发现下游变更，进入规则质检、离线 LLM 描述整理与分类、影子快照隔离构建、全量基线回归评测门禁、原子切流发布与秒级回滚。
- **对话运行时与人工审批（HITL）**：基于 LangChain `create_agent` + `MCPAdapter` + `HumanInTheLoopMiddleware` 与官方 LangGraph Agent Server 原生托管线程、流式回复与显式 `require_approval` 敏感工具挂起/批准/拒绝。

---

## 运行架构（控制面 / 数据面隔离）

```text
                    浏览器 / MCP 客户端
                            │
                            ▼
                Nginx 统一入口  127.0.0.1:8000  (mcp-ingress)
              ┌─────────────┴─────────────┐
              │ /mcp · /health            │ 其余路径：前端页 / /api/*
              │ /v1/servers               │ /threads · /runs · /ok
              ▼                           ▼
┌───────────────────────────┐   ┌─────────────────────────────────┐
│ 数据面网关 (mcp-gateway)   │   │ 控制面 (mcp-control :8005)      │
│ FastMCP 无状态三工具网关   │   │ 官方 langgraph dev 托管          │
│ PublishedConfigView 视图   │   │ 前端静态页 + /api/* + 治理任务   │
│ Redis 推送 + 定期全量核对  │   │ 统一下游变更发现（仅建候选）      │
└─────────────┬─────────────┘   └────────────────┬────────────────┘
              │                                  │
              ├────────────────┬─────────────────┤
              ▼                ▼                 ▼
   PostgreSQL 16 + pgvector   Redis LRU     mcp-mock-fleet (:8002)
   正式权威状态 (:5432)       缓存与通知     独立下游 100 工具 Mock
```

---

## 目录结构

```text
MCP_Management_Platform/
├── backend/                 # 平台后端 Python 代码（core 公共设施、gateway 数据面、control 控制面）
│   ├── core/                # 配置加载、日志、PG/Redis 连接、显式初始化 DDL (schema.py)、只读服务连接类型
│   ├── gateway/             # 数据面：无状态 FastMCP 网关、正式配置热更新、检索、重排、缓存、RBAC 策略、校验与路由
│   ├── control/             # 控制面：服务注册与运行配置写入、下游监听同步、描述治理、候选快照、评测门禁、发布回滚与管理 API
│   │   ├── api/             # 管理 REST/SSE 路由、异步任务、独立控制面应用装配 (app.py / unified_app.py)
│   │   └── evaluation/      # 端到端检索评测、影子回放 (retrieval.py) 与指标门禁判定 (gate.py)
│   ├── agent/               # LangGraph 智能体编排工厂 (graph.py) 与本地命令行入口 (cli.py)
│   └── cli/                 # 运维命令入口：seed.py（显式初始化与密钥准备）、sync.py（同步/发布）、dev.py（Windows 控制面薄入口）
├── frontend/                # React + TypeScript + Vite 管理工作台（构建产物位于 frontend/dist）
├── mock_fleet/              # 独立下游被测 Mock MCP 服务（与网关保持真实网络/协议边界）
│   ├── server.py            # FastMCP 100 工具下游服务入口 (:8002)
│   ├── generator.py         # 100 工具定义与 211 条评测集生成器
│   └── fixtures/            # mock_tools_data.json / mock_tools_eval.json / mock_tools_additional_20.json
├── config/                  # 运行配置（mcp_servers.yaml、synonyms.yaml、nginx.conf）
├── tests/                   # 单元测试、集成测试与控制面故障隔离端到端测试
├── docs/                    # 架构设计、分阶段方案、子系统文档与评测指南
├── Dockerfile               # 多阶段镜像（Stage 1 构建 frontend/dist，Stage 2 运行后端与 Mock）
├── docker-compose.yml       # Docker Compose 进程/网络隔离编排（mcp-redis / mcp-gateway / mcp-control / mcp-ingress / mcp-mock-fleet）
├── langgraph.json           # LangGraph Agent Server 图与独立控制面 HTTP 应用挂载配置
├── pyproject.toml           # Python 包定义（backend + mock_fleet）
└── requirements.txt         # Python 依赖清单
```

---

## 快速开始

### 方式 A：Docker Compose 一键部署（推荐，含 Nginx 进程隔离入口）

前提：已运行公共基建网络 `ai-infra-net` 下的 `ai-postgres`（PG 16 + pgvector），并已将 `.env.example` 复制为 `.env` 填入真实模型与数据库配置。

```powershell
# 1. 构建镜像并拉起基础设施与独立控制面/数据面/入口/下游容器
docker compose up -d --build

# 2. 首次显式初始化数据库表、本地开发 JWT 密钥对、100 工具向量索引与默认策略（若库已初始化可仅执行 --keys-only）
docker compose exec mcp-control python -m backend.cli.seed

# 若首次启动时 mcp-gateway 因尚未初始化正式版本或密钥而未就绪，完成 seed 后重启一次即可：
docker compose restart mcp-gateway

# 3. 查看容器健康态与日志
docker compose ps
docker compose logs -f mcp-gateway mcp-control
```

启动后直接通过统一入口 <http://127.0.0.1:8000> 访问：
- **`mcp-ingress`（`:8000`）**：Nginx 反向代理，将 `/mcp`、`/health`、`/v1/servers` 转发至 `mcp-gateway`，其余页面、`/api/*` 与 LangGraph Agent Server 转发至 `mcp-control`。
- **`mcp-gateway`（内部 `:8000`）**：无状态数据面网关，仅从 PostgreSQL 加载正式配置视图，经 `mcp-internal` 服务名直连 `mcp-mock-fleet:8002`，不依赖 `mcp-control` 存活。
- **`mcp-control`（内部 `:8005`）**：使用官方 `langgraph dev` 托管前端工作台、管理 API、后台下游发现与对话 Agent。
- **`mcp-mock-fleet`（`:8002`）**：独立下游容器，保留宿主机 `127.0.0.1:8002` 端口映射供本机测试客户端直接访问。

常用 Docker 运维与故障隔离验证命令：
```powershell
# 按需拉起 20 工具附加演示 MCP (:8003)
docker compose --profile demo up -d

# 模拟控制面故障隔离（停控制面、冷重启网关、再恢复控制面）
docker compose stop mcp-control
docker compose restart mcp-gateway
docker compose start mcp-control

# 一键全停
docker compose down
```

---

### 方式 B：宿主机本地启动（Python 3.12 + Node 20+）

#### 1. 环境准备与显式初始化

```powershell
# 1. 复制环境变量模板并填入真实数据库、Redis 与模型配置
Copy-Item .env.example .env

# 2. 创建虚拟环境并安装后端依赖（含可编辑安装）
python -m venv .venv
.venv\Scripts\pip.exe install -r requirements.txt
.venv\Scripts\pip.exe install -e . --no-deps --no-build-isolation

# 3. 启动专属缓存 Redis 容器
docker compose up -d mcp-redis

# 4. 构建前端静态产物（由控制面直接托管）
cd frontend
npm install
npm run build
cd ..

# 5. 显式初始化数据库表、本地开发 JWT 密钥对、100 工具向量索引与默认角色策略
.venv\Scripts\python.exe -m backend.cli.seed
# （若库已初始化仅缺本地开发密钥，可运行：.venv\Scripts\python.exe -m backend.cli.seed --keys-only）
```

#### 2. 本地分进程独立启动（数据面 / 控制面 / 下游各自独立启停）

在三个独立终端中分别启动：

```powershell
# 终端 1：下游 Mock MCP 舰队 (127.0.0.1:8002/mcp)
.venv\Scripts\python.exe -m mock_fleet.server

# 终端 2：独立无状态数据面网关 (127.0.0.1:8000/mcp)
.venv\Scripts\python.exe -m backend.gateway.app

# 终端 3：独立控制面（前端工作台 + /api/* + 后台下游发现 + LangGraph，默认 127.0.0.1:8005）
.venv\Scripts\python.exe -m backend.cli.dev
# （若仅需纯管理 API 不含 LangGraph，可运行：.venv\Scripts\python.exe -m backend.control.api.app）
```

> **前端 UI 热更新开发**：Docker Compose 模式下访问 Vite 默认代理到 `http://127.0.0.1:8000`（经 Nginx 路由至控制面）；本机非 Docker 独立启动控制面在 `:8005` 时，请设置 `VITE_BACKEND_TARGET=http://127.0.0.1:8005` 后运行 `cd frontend && npm run dev`（访问 <http://127.0.0.1:5173>）。

---

## 常用命令

### 运维与工具同步

```powershell
# 重新生成 Mock 工具夹具与评测集
.venv\Scripts\python.exe -m mock_fleet.generator

# 拉取指定下游服务并构建隔离影子快照 / 放行 / 回滚 / 快通道启停 / 监听变更
.venv\Scripts\python.exe -m backend.cli.sync --server mock_fleet
.venv\Scripts\python.exe -m backend.cli.sync --promote <index_version>
.venv\Scripts\python.exe -m backend.cli.sync --rollback
.venv\Scripts\python.exe -m backend.cli.sync --toggle files_write_text --disable
.venv\Scripts\python.exe -m backend.cli.sync --server mock_fleet --watch --poll-interval 60
```

### 检索评测

```powershell
# 阶段 1：真实 LLM 端到端在线评测并冻结入参快照
.venv\Scripts\python.exe -m backend.control.evaluation.retrieval --concurrency 4

# 阶段 2：复用快照快速回放调参（不消耗上层 LLM Token）
.venv\Scripts\python.exe -m backend.control.evaluation.retrieval --mode replay --concurrency 6
```

详见 [docs/evaluation_guide.md](docs/evaluation_guide.md)。

### 自动化测试

```powershell
# 校验 LangGraph 配置
.venv\Scripts\langgraph.exe validate

# 运行全部非 LLM 单元测试与集成测试
.venv\Scripts\pytest.exe -m "not llm" -q

# 运行控制面故障隔离专项测试（默认跳过实际 Compose 停服与发布）
.venv\Scripts\pytest.exe tests\test_fault_isolation.py -v

# 仅在独占开发环境执行：需完整 Compose 栈、当前版本真实全量基线及模型服务。
# 停控制面、冷重启网关；计时含描述修改、真实评测、发布和检索，无人工等待。
# 只回滚本次发布，保留评测、发布和回滚历史；上一版本指针将指向测试版本。
.venv\Scripts\pytest.exe tests\test_fault_isolation.py -k compose_nginx --run-compose-faults -vs

# 运行全部含真实 LLM 的治理、热更新与对话集成测试
.venv\Scripts\pytest.exe tests\test_hot_reload_gate.py tests\test_third_party_onboarding.py tests\test_web_api.py tests\test_agent_e2e.py -v
```

---

## 文档导航

- 总体架构设计：[docs/plan/MCP管理平台架构设计.md](docs/plan/MCP管理平台架构设计.md)
- 架构改动指导：[docs/plan/架构改动指导/README.md](docs/plan/架构改动指导/README.md)
- 核心子系统方案：[docs/subsystems/00_总览与联动关系.md](docs/subsystems/00_总览与联动关系.md)
- 分阶段落地记录：[docs/phase/](docs/phase/)
- 检索评测与回放指南：[docs/evaluation_guide.md](docs/evaluation_guide.md)
