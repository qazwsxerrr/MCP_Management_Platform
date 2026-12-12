# 阶段 3：前端「对话测试台」与双后端全链路联调验收

> **阶段定位**：前端对话测试台实现与全平台端到端联调验收方案（前端直连 **LangGraph Agent Server `:2024`** + **`web_api :8005`** 双后端）  
> **核心目标**：基于官方 `@langchain/langgraph-sdk` 落地多身份流式对话与原生审批交互，并与 `web_api` 身份可见性预览、PG `call_log` 三层缓存/分段耗时追踪解耦联动，最终在页面完成「导入新 MCP → 发布上线 → 对话台立刻可搜可调 → 回滚后立刻不可见」全链路闭环验收。

---

## 1. UI 参考图与界面规范

### 1.1 参考图

![对话测试台与调用追踪参考图](../plan/MCP%20platform%20sidebar%20and%20chat%20cleaned.png)

### 1.2 参考图 vs 实际落地差异（强制去噪与对齐阶段 1 双后端）

按参考图的左右双栏布局与清晰信息层次实现（不照搬死套），并严格落实以下精简与阶段 1 架构对齐要求：

| 项 | 参考图 / 旧设想 | 阶段 3 实际落地规范 |
|---|---|---|
| **移除租户字段** | 顶栏有 `租户 (tenant_id) t_demo`、左下角有 `t_demo` | **彻底移除租户字段**：顶栏仅保留 `用户 (user_id)`、`角色 (roles)`、`active_index_version` 与可见工具域/数 |
| **去掉刻意自我说明文案与无后端装饰控件** | 标题下副标题、底栏说明、右上角「设计参考 · 示例数据」、左上角「开发工作区」下拉、左下角 `suhex` 账号框、输入框附件曲别针与模型切换下拉框、以及 `available_domains` 字段名 | **全部移除装饰性假控件与宣传文案**，仅留真实交互控件、状态与数据；空召回字段统一使用现网的 `available_categories` |
| **审批卡片去掉旧 `action` 徽章** | 审批卡片右上角标 `write`、旧后端二次查 PG 补字段 | 阶段 1 已移除 `tool.action`，审批卡片直接渲染 LangGraph 原生中断载荷：标 **「等待人工审批」**，展示目标工具名、`server` / `category`（来自中断 `description`）与调用参数表 |
| **第③层结果缓存文案对齐** | `③ 结果 · write 禁用` | 阶段 1 结果缓存已与 `action` 解耦，改为按 `result_cache_hit`（命中 / 未命中 / 不可缓存）与 `invalidated_tags`（写后实体标签失效清单）如实展示 |
| **对话后端协议切换** | 原阶段 1 设想调 `web_api` `/api/chat/threads*`、`/messages`、`/approvals` | 这些手写路由已在阶段 1 彻底删除；**前端使用官方 `@langchain/langgraph-sdk` 直连 LangGraph Agent Server（`:2024`，图名 `mcp_agent`）**，`web_api :8005` 仅负责身份预览与 `traces/{trace_id}` 查询 |

---

## 2. 双后端交互架构与协议契约

```mermaid
sequenceDiagram
    autonumber
    participant UI as 前端对话测试台 (web_ui :5173)
    participant WEB as web_api (FastAPI :8005)
    participant LG as LangGraph Agent Server (:2024)
    participant GW as FastMCP 网关 (:8000)
    participant PG as PostgreSQL (call_log)

    UI->>WEB: POST /api/chat/identity/preview {user_id, roles}
    WEB-->>UI: active_index_version + visible_tools_count + categories

    UI->>LG: threads.create() (新对话时)
    LG-->>UI: thread_id

    Note over UI: 本轮前端生成独立 trace_id (tr_web_xxx)
    UI->>LG: runs.stream(thread_id, "mcp_agent", input, config.configurable={user_id, roles, trace_id, require_approval: true})
    LG->>GW: Bearer JWT + X-Trace-Id: search_tools / describe_tool / gateway://tools/approval
    GW--)PG: 写入 call_log (三层缓存命中 / 分段耗时 / diagnostics)
    LG-->>UI: 流式 messages / updates (打字回复 + 3 工具调用)

    alt 目标工具 require_approval == true
        LG-->>UI: 原生挂起 __interrupt__ (含 interrupt_id, args.tool_name, args.args, description)
        UI->>WEB: GET /api/chat/traces/{trace_id}
        WEB->>PG: 查询当前已落库的 search / describe 记录
        WEB-->>UI: 更新右侧调用追踪面板
        Note over UI: 用户点击「批准本次调用」或「拒绝」
        UI->>LG: runs.stream(thread_id, "mcp_agent", command={resume: {intr_id: {type, message?}}}, config={同 trace_id})
        LG->>GW: call_tool (若批准)
        GW--)PG: 写入 call 阶段 call_log
        LG-->>UI: 流式续跑至本轮最终回复
    end

    UI->>WEB: GET /api/chat/traces/{trace_id}
    WEB->>PG: 查询本轮完整 call_log
    WEB-->>UI: 刷新右侧完整调用链、三层缓存标签与分段耗时
```

### 2.1 对接 LangGraph Agent Server（`:2024`）精确契约

- **成熟 SDK 与代理**：安装并使用官方 `@langchain/langgraph-sdk`（React `useStream` Hook 来自 `@langchain/langgraph-sdk/react`）；`apiUrl` 指向 `${window.location.origin}/lg-api`（由阶段 2 在 `vite.config.ts` 代理至 `http://127.0.0.1:2024` 并重写去掉 `/lg-api` 前缀，避免跨域问题）。
- **图名（Assistant ID）**：`mcp_agent`（与根目录 [langgraph.json](../langgraph.json) 一致）。
- **每轮发消息与 `trace_id` 跨刷新绑定**（严格对齐 [agent/graph.py](../agent/graph.py#L163-L171)）：
  - 前端每轮生成独立 `trace_id`（如 `tr_web_a1b2c3d4e5`），**同时写两处**：
    1. 写入 `config.configurable.trace_id`（透传给网关 `X-Trace-Id` 与 PG `call_log`）；
    2. 写入本轮用户消息的 `additional_kwargs: { trace_id }`（随 LangGraph Checkpointer 一起持久化到线程历史中，避免刷新页面重进同一 `thread_id` 后丢失“哪轮对话对应哪个 `trace_id`”的映射关系）：
  ```ts
  stream.submit(
    {
      messages: [
        { type: "human", content: query, additional_kwargs: { trace_id: traceId } },
      ],
    },
    {
      config: {
        configurable: {
          user_id: userId,
          roles,
          trace_id: traceId,
          require_approval: true,
        },
      },
    },
  );
  ```
- **原生审批挂起与恢复契约**（对齐 `HumanInTheLoopMiddleware(interrupt_mode="per_call")`）：
  - 挂起后从 `useStream` 暴露的 `stream.interrupt` 或 `client.threads.getState(threadId)` 读取 `tasks[].interrupts[]`（**按数组遍历渲染**，兼容同一轮触发多个待审批调用的场景）：
    - `intr.id`：中断 ID
    - `intr.value.args.tool_name`：目标工具名（如 `files_write_text`、`files_delete`）
    - `intr.value.args.args`：业务入参对象
    - `intr.value.args.schema_version`：Schema 版本号
    - `intr.value.description`：网关生成的说明（含 `server=...` 与 `category=...`）
  - 人工操作提交恢复（**JS/TS SDK 直接传普通 JSON 对象 `command: { resume: ... }`，不是 Python 的 `Command(...)` 类；且必须携带同一 `trace_id`**，使 PG `call_log` 聚合在同一轮追踪中）：
    ```ts
    stream.submit(undefined, {
      command: {
        resume: {
          [intr.id]: approved
            ? { type: "approve" }
            : { type: "reject", message: rejectReason || "用户拒绝执行" },
        },
      },
      config: { configurable: { user_id: userId, roles, trace_id: traceId, require_approval: true } },
    });
    ```

### 2.2 对接 `web_api`（`:8005`）精确契约

- **`POST /api/chat/identity/preview`**：入参 `{ user_id, roles }`，返回 `active_index_version`、`registry_version`、`perm_version`、`visible_tools_count`、`visible_categories_count`、`categories: [{ category, tool_count }]`、`role_presets`（`common` / `analyst` / `admin`）。
- **`GET /api/chat/traces/{trace_id}`**：返回 `{ trace_id, count, steps }`，每个 `step` 包含 `stage`（`search` / `describe` / `call`）、`tool_name`、`server_name`、`status`、`error_message`、`latency_ms`、`cache_layers`（`meta_cache_hit` / `search_cache_hit` / `result_cache_hit` / `invalidated_tags`）、`timings_ms`（`embed_ms` / `dense_ms` / `bm25_ms` / `rerank_ms` / `total_ms`）、`request_payload`、`response_summary`、`diagnostics`。

---

## 3. 页面模块明细（`web_ui/src/pages/Chat/`）

### 3.1 顶部身份与版本切换栏
- 快捷预设按钮（`common` / `analyst` / `admin`，来自 `role_presets`），支持编辑 `user_id` 与多选 `roles`；
- 实时展示当前生效 `active_index_version` 与该身份实际可见的工具域数 / 工具总数（点击可展开查看每个域的可见工具数）；
- 「新对话」按钮：创建新 LangGraph `thread_id`，保留当前所选身份。

### 3.2 左侧多轮流式对话区
- 展示当前会话 `thread_id`（可复制）与多轮消息流，实时流式渲染模型文本与工具调用状态；
- 每轮对话绑定其独立 `trace_id`，点击历史某轮消息可切换右侧追踪面板查看对应 `trace_id` 的调用链；
- **原生人工审批确认卡片**：
  - 仅在目标工具显式配置 `require_approval = True` 时由 LangGraph Server 触发挂起；
  - 展示目标工具名、来源 `server` / `category` 与参数键值对表格；
  - 提供「批准本次调用」与「拒绝」（可选填拒绝理由）按钮，提交后实时续跑至本轮完成。

### 3.3 右侧「本轮调用追踪」面板
- 顶部显示当前查看轮次的 `trace_id`（可复制）及 3 个视图 Tab：**`调用链`** / **`事件日志`** / **`原始 JSON`**；
- **调用链步骤卡片**（合并 LangGraph 流工具消息与 `GET /api/chat/traces/{trace_id}`）：
  1. **`search_tools`**：展示入参 `(task, entity, action, category)`、召回分组与 Rerank 分数、`empty_recall` 与可展开的 `available_categories`（以及 `diagnostics` 丢弃原因折叠区）；
  2. **`describe_tool`**：展示 `schema_version`、必填字段、`constraints` 与可展开的精简/完整 Schema；
  3. **`call_tool`**：展示实际路由的下游 `server_name`、返回结果，以及若触发 `schema_version_mismatch` 的自动重载 Schema 并重试自愈全过程。
- **三层缓存命中条**：
  - ① 元数据缓存（`meta_cache_hit`：HIT / MISS）
  - ② 检索缓存（`search_cache_hit`：HIT / MISS）
  - ③ 结果缓存（`result_cache_hit`：HIT / MISS / 未开启缓存，及写操作触发的 `invalidated_tags` 失效标签明细）
- **本轮耗时与 Token 统计**：
  - 展示 `embed_ms`、`dense_ms`、`bm25_ms`、`rerank_ms`、`total_ms`（来自 `call_log`）；
  - 展示本轮模型输入/输出 Token（从 LangGraph 返回消息的 `usage_metadata` 聚合）。

---

## 4. 阶段 3 全链路端到端验收清单

### 4.1 完整本地 6 进程真实运行环境

```powershell
# 1. Mock MCP 舰队 (:8002)
.venv\Scripts\python.exe -m mock_fleet.mock_mcp_server

# 2. 第三方演示 MCP (:8003, 使用 phase/mock_tools_additional_20.json)
# （按阶段 2 验收方式启动）

# 3. 无状态 FastMCP 网关 (:8000)
.venv\Scripts\python.exe -m gateway.app

# 4. 治理与追踪后端 web_api (:8005)
.venv\Scripts\python.exe -m web_api.app

# 5. 对话运行时后端 LangGraph Agent Server (:2024)
.venv\Scripts\langgraph.exe dev --port 2024 --no-browser --allow-blocking

# 6. 前端工作台 web_ui (:5173)
cd web_ui && npm run dev
```

### 4.2 端到端闭环验收场景（全部在真实前端页面操作完成）

1. **发布即生效闭环**：在「MCP 导入治理」导入 `:8003` 新 MCP → 描述整理与冷启动测试题确认 → 发布前评测通过 → 点击「发布上线」→ 切换到「对话测试台」，确认顶栏 `active_index_version` 与可见工具数立刻更新，发起提问立刻可搜可调新工具。
2. **多身份 RBAC 隔离**：切换 `common` / `analyst` / `admin`，确认可见工具域与数量实时变化；`common` 身份请求管理员敏感操作时不被误弹无效审批框，严格按权限隔离。
3. **只读免批直通**：发起只读工具请求（如 `web_page_fetch`、`files_read_text`，`require_approval=False`），验证流式无中断完成，右侧完整展示三工具链、三层缓存命中与分段耗时。
4. **敏感工具审批（批准 + 拒绝双路径）**：同线程发起写/删请求（如 `files_write_text`、`files_delete`，`require_approval=True`），验证原生审批卡片挂起：
   - 点击「批准本次调用」→ 续跑同 `trace_id` 完成下游调用并落库 `call_log`；
   - 再次触发并点击「拒绝」→ 不调用下游网关，模型收到拒绝反馈并礼貌收尾。
5. **三层缓存与写后失效观测**：连续重复同一只读查询验证检索缓存/结果缓存命中，再执行关联写操作验证 `invalidated_tags` 展示。
6. **回滚即失效闭环**：切到「版本记录」点击「回滚版本」→ 切回「对话测试台」，确认 `active_index_version` 切回旧版，刚上线的新 MCP 工具立刻不可见、缓存无残留。
