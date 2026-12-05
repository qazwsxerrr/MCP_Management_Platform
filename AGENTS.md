# MCP 管理平台 Agent 开发准则 (AGENTS.md)

> **当前阶段**：开发与架构验证阶段，尚未上线生产；下游使用 100 个 FastMCP Mock 工具舰队验证架构。禁止臆想生产存量包袱。

---

## 核心红线

1. **真实调用，出错即停**：LLM / Embedding、PostgreSQL、Redis 及下游 MCP 调用失败必须直接抛出真实异常并终止，严禁在 `except` 中吞错返回假数据或假装成功。
2. **禁止隐式降级**：
   - 数据库必须直连 `ai-postgres`（`mcp_gateway` 库），严禁连不上时静默降级为本地 JSON 或 SQLite；
   - 缓存插件必须直连 `mcp-redis`，模型必须真实调用配置的 OpenAI 兼容端点（支持 `ai-litellm`）；
   - 配置文件中严禁设置 `*_MOCK_FALLBACK`、`fallback_to_json` 类隐式降级开关。显式主备模型切换必须记录真实异常日志。
3. **Mock 边界清晰**：仅允许独立的 `mock_fleet/`（运行在 `8002` 端口的 FastMCP 服务）作为被测下游；网关必须通过官方 `mcp` SDK 真实调用 `8002` 服务，严禁在网关/DB/缓存/Agent 层出现假路径或直接读 JSON 冒充调用。
4. **先讨论后动代码**：用户在提问、探讨或要求制定方案时，**严禁擅自修改或新建代码文件**；仅在收到明确执行指令后才动手改动。
5. **严禁擅自 Git 操作**：未经用户明确指令，禁止执行 `git commit` 或 `git push`。
6. **查证优先与协议保真**：涉及新版本 SDK（`fastmcp`、`mcp`、`langgraph`）或参数报错，先查证官方文档或本地真实签名，禁止凭记忆臆断或私自降级旧协议。
7. **交付透明对账**：执行方案后必须如实列出「已真实落地文件/测试」与「未创建或延后项」，范围缩减须提前说明，严禁虚报全量完成。
8. **非必要不手写（成熟模块优先）**：非必要情况下，凡存在成熟、可适用的开源包或官方 SDK 模块（如 `fastmcp.Client`、`openai.AsyncOpenAI` / `langchain_openai.OpenAIEmbeddings`、`Runnable.with_fallbacks`、`pydantic-settings`、`jsonschema`、`sqlparse`、`rank-bm25`、`cachetools`、`loguru` 等），**严禁手写重复实现**。原因：① 手写不稳定易出 Bug；② 代码臃肿杂乱；③ 阅读审查不直观。自研代码应严格收敛在高内聚的业务胶水与架构编排逻辑上，编写前先核查 `.venv` 已有依赖与原生能力。

---

## 本地环境速查 (Windows 11)

- **项目路径**：`d:\ai_code\MCP_Management_Platform`
- **Python**：`.venv\Scripts\python.exe` / `.venv\Scripts\pytest.exe`（Python 3.12）
- **共享与本地容器**：
  - `ai-postgres`：`127.0.0.1:5432`（PG 16 + pgvector，库 `mcp_gateway`）
  - `ai-litellm`：`127.0.0.1:4000`（统一模型网关，OpenAI 兼容）
  - `mcp-redis`：`127.0.0.1:6379`（纯缓存 LRU）
- **端口约定**：网关 `8000`，Mock MCP 舰队 `8002`（`8001` 已被 `rag-backend` 占用）。
- **代理说明**：本机 `127.0.0.1:2080` 代理并非全局生效；若 Agent 执行命令的子 Shell 继承了 `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY=http://127.0.0.1:2080`，会导致国内模型/Embedding 端点（如 `api.siliconflow.cn`）TLS 连接失败。**不要在业务代码中写死 `trust_env=False`**，仅在 Agent 自身执行测试/脚本命令时按需避免走该代理即可。
