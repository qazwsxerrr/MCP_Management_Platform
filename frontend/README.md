# MCP 管理平台前端（`web_ui`）

基于 React 19 + TypeScript + Vite + Tailwind CSS v4 的工作台前端，包含「MCP 导入治理」「对话测试台」「服务与工具」「版本记录」「运行日志」五个模块。

## 1. 环境要求

- **Node.js**：`>= 20`（含 `npm`）
- **后端依赖服务**（联调时需在项目根目录启动）：
  - 容器依赖：`ai-postgres`（`:5432`）、`mcp-redis`（`:6379`）、`ai-litellm`（`:4000`）
  - 下游 Mock MCP 舰队（`:8002`）
  - 无状态 FastMCP 网关（`:8000`）
  - 治理与追踪后端 `web_api`（`:8005`）
  - 对话运行时 LangGraph Agent Server（`:2024`，图名 `mcp_agent`）

## 2. 安装与启动前端

```powershell
cd d:\ai_code\MCP_Management_Platform\web_ui

# 安装依赖
npm install

# 启动开发服务器（http://127.0.0.1:5173）
npm run dev
```

启动后访问：
- 导入治理台：`http://127.0.0.1:5173/governance`
- 对话测试台：`http://127.0.0.1:5173/chat`
- 服务与工具：`http://127.0.0.1:5173/tools`
- 版本记录：`http://127.0.0.1:5173/snapshots`
- 运行日志：`http://127.0.0.1:5173/logs`

## 3. 完整后端联调启动命令（PowerShell）

在项目根目录 `d:\ai_code\MCP_Management_Platform` 分别打开终端启动（先设置 `PYTHONUTF8=1` 避免 Windows 下 GBK 解码 `.env` 报错，并清空代理变量避免国内模型/Embedding 端点 TLS 失败）：

```powershell
# 1. Mock MCP 舰队 (:8002，默认加载 100 个基础工具)
$env:PYTHONUTF8='1'; $env:HTTP_PROXY=''; $env:HTTPS_PROXY=''; $env:ALL_PROXY=''; .venv\Scripts\python.exe -m mock_fleet.mock_mcp_server

# 可选：在 :8002 上额外挂载 20 个附加测试工具（100 + 20 = 120 工具；需先停掉旧 8002 进程）
$env:PYTHONUTF8='1'; $env:HTTP_PROXY=''; $env:HTTPS_PROXY=''; $env:ALL_PROXY=''; .venv\Scripts\python.exe -m mock_fleet.mock_mcp_server --extra-data phase/mock_tools_additional_20.json

# 可选：单独用 :8003 启动一份独立测试 MCP（用于测「注册并拉取」接入新地址）
$env:PYTHONUTF8='1'; $env:HTTP_PROXY=''; $env:HTTPS_PROXY=''; $env:ALL_PROXY=''; .venv\Scripts\python.exe -m mock_fleet.mock_mcp_server --data phase/mock_tools_additional_20.json --port 8003

# 2. 无状态 FastMCP 网关 (:8000)
$env:PYTHONUTF8='1'; $env:HTTP_PROXY=''; $env:HTTPS_PROXY=''; $env:ALL_PROXY=''; .venv\Scripts\python.exe -m gateway.app

# 3. 治理与追踪后端 web_api (:8005)
$env:PYTHONUTF8='1'; $env:HTTP_PROXY=''; $env:HTTPS_PROXY=''; $env:ALL_PROXY=''; .venv\Scripts\python.exe -m web_api.app

# 4. 对话运行时 LangGraph Agent Server (:2024)
$env:PYTHONUTF8='1'; $env:HTTP_PROXY=''; $env:HTTPS_PROXY=''; $env:ALL_PROXY=''; .venv\Scripts\langgraph.exe dev --port 2024 --no-browser --allow-blocking
```

> 若仅查看治理台/工具/日志页面，可不启动 `:2024`；使用「对话测试台」必须同时启动 `:8005` 与 `:2024`。

## 4. Vite 代理约定（`vite.config.ts`）

开发态无需配置跨域，Vite 自动转发双后端：

| 前端路径前缀 | 转发目标 | 职责 |
|---|---|---|
| `/api/*` | `http://127.0.0.1:8005` | 治理控制面、工具/快照/日志查询、身份预览与 `call_log` 追踪 |
| `/lg-api/*`（去前缀重写） | `http://127.0.0.1:2024` | `@langchain/langgraph-sdk` 线程管理、流式对话与原生审批中断恢复 |

## 5. 常用脚本

```powershell
# TypeScript 类型检查
npm run typecheck

# 生产构建（输出至 dist/）
npm run build

# 本地预览生产包（http://127.0.0.1:4173）
npm run preview
```

## 6. 常见问题

- **顶栏提示「后端连接异常」或「依赖异常」**：检查 `:8005`（`web_api`）、`:8000`（网关）及 Docker 容器（`ai-postgres` / `mcp-redis`）是否已启动。
- **对话测试台发送无响应或连接失败**：确认 `:2024`（`langgraph dev --port 2024 --no-browser --allow-blocking`）已就绪，且启动终端已清空 `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY`。
- **Windows 启动 `langgraph dev` 报 `UnicodeDecodeError: 'gbk' codec`**：启动前务必设置 `$env:PYTHONUTF8='1'`。
- **端口 `5173` 被占用**：`vite.config.ts` 配置了 `strictPort: true`，请先释放 `5173` 端口再运行 `npm run dev`。
