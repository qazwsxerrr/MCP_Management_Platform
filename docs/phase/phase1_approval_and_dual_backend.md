# 阶段 1：MCP 工具审批模型收敛、可观测扩展与双后端架构拆分

> **阶段定位**：后端治理控制面与对话运行时重构方案（覆盖前序单租户可观测扩展、薄 FastAPI 适配层 `web_api/` 与双后端拆分）  
> **核心目标**：严格对齐 [MCP管理平台架构设计.md](../plan/MCP管理平台架构设计.md) 与 [AGENTS.md](../AGENTS.md)（非必要不手写、成熟模块优先、不保留兼容代码），将审批模型收口为工具显式 `require_approval`（默认 `FALSE`）+ 网关权威 MCP Resource `gateway://tools/approval`，并将对话运行时独立交由官方 **LangGraph Agent Server（`:2024`）** 托管，`web_api`（`:8005`）仅保留治理台与追踪查询。

---

## 1. 目标系统架构与核心收敛决策

```mermaid
flowchart LR
    FE["前端工作台 web_ui (Vite :5173)"]
    LG["LangGraph Agent Server (:2024)\n线程 · Checkpointer · 流式 · HITL 中断恢复"]
    WEB["web_api (FastAPI :8005)\n治理台 · 身份预览 · call_log 追踪"]
    GW["FastMCP 无状态网关 (:8000)\n3 固定工具 + gateway://tools/approval"]
    MF["Mock MCP 舰队 (:8002)\n100 工具 (无 action / 无假 annotations)"]
    PG[("PostgreSQL + pgvector\ntool_registry.require_approval · call_log")]
    RD[("Redis\n三层缓存 · 版本号 · Pub/Sub")]

    FE -->|"对话 / 流式 / 审批 resume\n(@langchain/langgraph-sdk)"| LG
    FE -->|"导入 / 评测 / 发布 / 身份预览 / traces"| WEB
    LG -->|"Bearer JWT: 3 工具 + approval resource"| GW
    WEB -->|"控制面写入 / call_log 查询"| PG
    WEB -->|"版本与缓存控制"| RD
    GW --> PG
    GW --> RD
    GW -->|"带外 _meta 路由转发"| MF
```

### 1.1 审批模型收敛（彻底移除 `tool.action`、翻上下文与猜测）

1. **数据库与配置收口**：
   - `tool_registry` / `tool_index_snapshot` 删除 `action` 列，改为显式布尔列 `require_approval BOOLEAN NOT NULL DEFAULT FALSE`。
   - 删除 `extract_protocol_read_only_hint` 及下游自报 `annotations` 推断审批逻辑，不再靠下游自报去猜或推默认审批。
   - **仅对显式配置了审批的工具拦截**：当前 100 个 Mock 工具中，**28 个写/删类工具**（含 `files_write_text`、`files_delete`、`ops_service_restart` 等）显式设 `require_approval = True`；其余 72 个工具与所有首次同步的新工具（第一方/第三方）一律默认 `False`；已有工具重同步保留平台当前配置。
2. **网关单一权威源**：
   - 网关暴露已鉴权 MCP Resource `gateway://tools/approval`（走 `JWTVerifier` + `PolicyEngine`，不增加 LLM 工具数）；
   - Agent 侧 `HumanInTheLoopMiddleware(interrupt_mode="per_call")` 直接按目标 `tool_name` 查表判定：

| 场景 | `require_approval` 值 | 运行时行为 |
|---|---|---|
| Mock 28 个写/删类工具（如 `files_write_text`、`files_delete`、`ops_service_restart` 等） | 显式 `True` | LangGraph Server 原生挂起中断，`approve` 后执行、`reject` 跳过 |
| Mock 其余 72 个非写/删工具 | `False` | 直接调用网关执行，无弹窗 |
| 首次同步进来的新工具（第一方 / 第三方） | 默认 `False` | 第三方本身已有 `is_enabled=False` + 隔离态；上线按需在平台显式开启审批 |
| 已有工具重同步 | 保留平台库当前值 | 下游同步不覆盖平台审批配置 |
| 未配置 / 无权 / 不存在的工具名 | 未命中 → `False` | 不弹窗打扰人，发到网关第一步由 `PolicyEngine` 直接拒掉（`forbidden / not_found`） |

3. **检索签名与结果缓存对齐设计文档**：
   - `search_tools` 保持原设计文档 §2.1 签名 `search_tools(task, entity, action, category?)`，入参 `action` 仅作重排查询语义提示，不再匹配工具元数据，也不参与缓存或审批；
   - 第③层结果缓存（§3.5）彻底与 `action` 解耦，仅认 `cacheable` 白名单 + 显式实体标签失效。

### 1.2 双后端架构拆分（剥离 FastAPI 手写对话运行时）

- **治理与追踪后端 `web_api`（FastAPI, `127.0.0.1:8005`）**：
  - 仅保留单租户（固定默认 `t_demo`，不暴露租户切换）控制面治理接口、身份可见性预览（`POST /api/chat/identity/preview`）与 `call_log` 三层缓存/分段耗时查询（`GET /api/chat/traces/{trace_id}`）；
  - 彻底删除 `web_api` 中 `/api/chat/threads*`、`/messages`、`/approvals` 路由以及 `ChatThreadStore`、`PendingApprovalState`、`_load_tool_actions`、`_enrich_interrupts`。
- **对话运行时后端 LangGraph Agent Server（`langgraph dev`, `127.0.0.1:2024`）**：
  - 通过 [langgraph.json](../langgraph.json) 托管 [agent/graph.py](../agent/graph.py) 的 `make_graph(config)` 异步工厂（图名 `mcp_agent`）；
  - 原生接管线程管理、Checkpointer 持久化、SSE 流式输出与审批挂起恢复（`Command(resume=...)`），彻底删除 `stream_agent_turn`、`pause_on_interrupt` 与 `_find_tool_action`。

---

## 2. 阶段 1 改动范围与现网契约清单

### 2.1 无兼容代码清理与核心模块变更

- **审批默认 `FALSE` 与移除 `readOnlyHint` 推断**：
  - [scripts/seed_database.py](../scripts/seed_database.py)：`tool_registry` / `tool_index_snapshot` 删 `action` 列、建 `require_approval BOOLEAN NOT NULL DEFAULT FALSE`（含现库 `ALTER COLUMN ... SET DEFAULT FALSE`）。
  - [mock_fleet/mock_mcp_server.py](../mock_fleet/mock_mcp_server.py)：移除 `ToolAnnotations` 下发与旧自定义 `meta["action"]`。
  - [gateway/onboarding.py](../gateway/onboarding.py)：删除 `extract_protocol_read_only_hint` 与离线 LLM 猜 `action`；`normalize_third_party_tool` 默认 `"require_approval": False`（保持 `cache_scope="private"`、`cacheable=False`、`is_enabled=False`、`roles=["admin"]`）；保留 `trace_out`（完整主/备模型、切换异常、耗时、输入/输出）与规范化 Diff 字段。
  - [gateway/hot_reload.py](../gateway/hot_reload.py)：移除 `extract_protocol_read_only_hint` 与 `or "write"`；新工具默认 `require_approval=False`，已有工具保留库内值；保留 `on_event` 实时回调、`tool_details`、`isolation_check`。
  - [agent/graph.py](../agent/graph.py)：重写为标准 `@asynccontextmanager async def make_graph(config)`；读取 `gateway://tools/approval`，`requires_human_approval` 仅在目标工具显式 `require_approval == True` 时返回 `True`；保留轻量 `run_agent_turn` 供 CLI/离线评测本地使用。
- **网关、检索、缓存与数据配置**：
  - [scripts/generate_mock_tools.py](../scripts/generate_mock_tools.py) / [data/mock_tools_data.json](../data/mock_tools_data.json) / [data/mock_tools_eval.json](../data/mock_tools_eval.json)：28 个写/删工具显式 `require_approval=True`，其余 72 个为 `False`。
  - [gateway/cache.py](../gateway/cache.py)（`is_cacheable` + `invalidate_entity`）、[gateway/retriever.py](../gateway/retriever.py)（移除工具表 `action` 与 `action_match_bonus`）、[gateway/service.py](../gateway/service.py)（`handle_list_approval_metadata`）、[gateway/app.py](../gateway/app.py)（暴露 `gateway://tools/approval`）。
  - [config/server_registry.py](../config/server_registry.py)（`upsert_server_in_yaml_and_db`）、[config/settings.py](../config/settings.py)（`web_api_host` / `web_api_port`）、[config/mcp_servers.yaml](../config/mcp_servers.yaml)、[scripts/evaluate_mock_retrieval.py](../scripts/evaluate_mock_retrieval.py)（`on_event` 回调、`extra_capture_summary`、`baseline_summary`）、[langgraph.json](../langgraph.json)、[requirements.txt](../requirements.txt)（含 `langgraph-cli[inmem]==0.5.1`）。
- **薄 FastAPI 控制面与追踪后端（`web_api/`）**：
  - [web_api/app.py](../web_api/app.py)、[web_api/schemas.py](../web_api/schemas.py)、[web_api/jobs.py](../web_api/jobs.py)、[web_api/routes_governance.py](../web_api/routes_governance.py)、[web_api/routes_chat.py](../web_api/routes_chat.py)。

### 2.2 现网对外接口总览（供阶段 2、3 直接对接）

| 归属后端 | 路径 / 接口 | 用途 |
|---|---|---|
| `web_api :8005` | `GET /api/system/status` | 版本指针、PG/Redis/Gateway 健康态、当前模型配置、快照就绪态 |
| `web_api :8005` | `GET /api/servers`、`PUT /api/servers/{server_name}` | 下游 MCP 服务清单与表单新增/编辑（写 YAML 并同步 PG） |
| `web_api :8005` | `GET /api/tools`、`GET /api/tools/{tool_name}`、`POST /api/tools/{tool_name}/toggle`、`POST /api/tools/{tool_name}/approval` | 工具筛选（支持 `require_approval`）、详情查询、快通道启停与人工审批开关 |
| `web_api :8005` | `GET /api/snapshots` | 历史与待发快照列表（含 `is_active` / `is_previous` 与变更统计） |
| `web_api :8005` | `GET/PUT /api/eval/sets[/{name}]`、`GET /api/eval/sets/{name}/download` | 冷启动评测集读写与 `--extra-eval` 导出 |
| `web_api :8005` | `GET /api/eval/baselines`、`POST /api/eval/baselines/refresh` | 评测基线清单与一键生成/刷新（Job + SSE） |
| `web_api :8005` | `POST /api/governance/{sync,gate,override,promote,rollback}` | 治理步骤 ①~⑤ 与覆盖描述调优、回滚版本 |
| `web_api :8005` | `GET /api/jobs`、`GET /api/jobs/{job_id}`、`GET /api/jobs/{job_id}/events` | 异步治理任务列表、详情与支持 `Last-Event-ID` 重放的 SSE 流 |
| `web_api :8005` | `GET /api/logs/calls` | PG `call_log` 条件分页查询 |
| `web_api :8005` | `POST /api/chat/identity/preview`、`GET /api/chat/traces/{trace_id}` | 单租户身份可见性预览与按 `trace_id` 查三层缓存/分段耗时 |
| `LangGraph :2024` | `mcp_agent`（`@langchain/langgraph-sdk`） | 线程创建/状态查询、流式对话、原生 HITL 审批挂起与 `Command(resume=...)` |

---

## 3. 工作区落地对账（阶段 1 已闭环）

- **已全部完成并验收通过**：
  - 全部核心代码（含 `POST /api/tools/{tool_name}/approval` 审批快通道开关）与测试套件更新已落盘；
  - 已修复 `web_api/routes_governance.py` 的 `ctx.settings.gateway_mcp_url` 读取、`agent/graph.py` `make_graph` 非执行态节点拓扑（确保 `threads.get_state` 保留中断）以及 `gateway/retriever.py` 空召回防重复重试提示；
  - 静态旧符号扫描 0 残留、种子库已重新入库（`DEFAULT FALSE` + 28 写/删工具 `require_approval=True`、72 只读 `False`）；
  - 全量测试套件（非 LLM + 全部 8 个真实 LLM / 双后端 `langgraph dev + web_api` E2E）已全部通过，可直接进入阶段 2。

---

## 4. 验证命令与本地运行拓扑

### 4.1 自动化验证（清理本地代理环境变量避免国内端点 TLS 失败）

```powershell
# 1. 静态旧符号扫描（应返回空）
Select-String -Path (Get-ChildItem -Recurse -Include *.py,*.yaml | Where-Object { $_.FullName -notmatch '\\\.venv\\|\\\.cache\\|\\mock_generalization_changes\\' }) -Pattern '_find_tool_action|tool_actions|_load_tool_actions|_enrich_interrupts|extract_protocol_tool_hints|extract_protocol_read_only_hint|action_match_bonus|is_cacheable_read|invalidate_for_mutation|require_approval_for_mutations|build_mutation_approval_middleware|stream_agent_turn|pause_on_interrupt|ChatThreadStore|PendingApprovalState'

# 2. 重新入库种子表
$env:HTTP_PROXY=''; $env:HTTPS_PROXY=''; $env:ALL_PROXY=''; .venv\Scripts\python.exe scripts\seed_database.py

# 3. 非 LLM 全量单测与集成测试
$env:HTTP_PROXY=''; $env:HTTPS_PROXY=''; $env:ALL_PROXY=''; .venv\Scripts\pytest.exe -m "not llm" -q

# 4. 真实双后端（langgraph dev + web_api + gateway）与 LLM 端到端测试
$env:HTTP_PROXY=''; $env:HTTPS_PROXY=''; $env:ALL_PROXY=''; .venv\Scripts\pytest.exe tests\test_web_api.py tests\test_agent_e2e.py tests\test_third_party_onboarding.py -q
```

### 4.2 后端本地 4 进程启动方式

```powershell
.venv\Scripts\python.exe -m mock_fleet.mock_mcp_server                              # :8002 Mock MCP 舰队
.venv\Scripts\python.exe -m gateway.app                                             # :8000 无状态 MCP 网关
.venv\Scripts\python.exe -m web_api.app                                             # :8005 治理与追踪后端
.venv\Scripts\langgraph.exe dev --port 2024 --no-browser --allow-blocking           # :2024 LangGraph Agent Server
```
