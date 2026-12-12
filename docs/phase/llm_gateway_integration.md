# LLM 网关接入方案（`ai-litellm` 集成与双网关解耦）

> **阶段定位**：架构规划文档（对接本机 `ai-litellm` `127.0.0.1:4000`）  
> **核心目标**：以“**开源底座 + 极薄业务适配**”为原则，将当前代码直连上游模型的调用统一收口到 `ai-litellm`，补齐热切换、熔断冷却、可用性/Token/成本落库与全链路 `trace_id` 闭环。

---

## 1. 现状诊断（缺口对账）

当前项目自建了 `8000` 端口 **MCP 工具网关**，但模型层仍由 `.env` 与 [agent/graph.py](../agent/graph.py) 直连远端端点，与生产级 LLM 网关的差距如下：

| 能力项 | 当前状态 | 现状说明 | 接入 `ai-litellm` 后的解法 |
| :--- | :---: | :--- | :--- |
| **统一接入与协议兼容** | 🟡 部分 | 代码直连多端点，国产模型非标参数易报 400 | 统一指向 `http://127.0.0.1:4000/v1`，启用 `drop_params: true` 与协议桥接 |
| **故障切换与熔断冷却** | 🟡 缺熔断 | `graph.py` 仅单跳 `ModelFallbackMiddleware`，无冷却 | 下沉至 LiteLLM `router_settings`（Redis 集群级 `allowed_fails` + `cooldown_time` + `fallbacks`） |
| **模型热切换** | ❌ 缺失 | `get_settings()` `@lru_cache` 写死配置，需重启 | 开启 `database_url` + `store_model_in_db: true`，Admin UI / API 动态热改 |
| **模型可用性与审计落库** | ❌ 缺失 | PG `call_log` 只记 MCP 工具，LLM 异常仅打文本日志 | LiteLLM `SpendLogs` 自动落库（模型、状态、错误、Token、耗时、费用） |
| **TTFT 与全链路 Trace** | 🟡 未串联 | `graph.py` 已采 `ttft_ms`/`tokens`，未透传给 LLM | `trace_id` 同时透传至 `ai-litellm` 与 MCP 网关，串联模型层与工具层 |
| **密钥托管与安全审核** | ❌ 缺失 | 上游明文 Key 留在 `.env`，缺敏感词拦截 | 上游 Key 收归 LiteLLM，业务仅持 Virtual Key；按需挂 Guardrails 审核 |

---

## 2. 双网关总体架构与流程图

### 2.1 双网关分层架构图

```mermaid
flowchart TB
    Agent["Agent 编排层 (agent/graph.py) · 生成 trace_id / 采集端到端 TTFT"]

    subgraph LLM_GW["LLM 网关 (ai-litellm :4000) —— 请求自上而下穿透"]
        direction TB
        L1["1. 接入层 · 统一协议 (OpenAI 兼容 / drop_params / 流式 SSE / 协议桥接)"]
        L2["2. 控制层 · 调度与容错 (mcp-chat 路由 / 限流配额 / 重试 / Redis 熔断冷却 / Fallback)"]
        L3["3. 治理层 · 成本与安全 (Virtual Key 预算 / Guardrails 敏感词 / 密钥托管)"]
        L1 --> L2 --> L3
    end

    subgraph Support["旁路支撑面 (不阻塞主链路)"]
        direction TB
        S1["链路与审计 (ai-postgres: litellm 库 SpendLogs)"]
        S2["指标与看板 (Prometheus /metrics + Admin UI)"]
        S3["配置热更新 (store_model_in_db 动态路由与 Key 轮换)"]
    end

    subgraph MCP_GW["MCP 工具网关 (本项目 :8000)"]
        direction TB
        M1["对外 3 工具 (search_tools / describe_tool / call_tool)"]
        M2["租户权限过滤 · Schema 校验 · Redis 检索缓存 · call_log"]
        M1 --> M2
    end

    subgraph Upstreams["下游模型底座"]
        direction LR
        U1["主模型: Qwen3.8-27B"]
        U2["备用模型: DeepSeek-V3 / Qwen2.5"]
        U3["检索模型: bge-m3 / bge-reranker"]
    end

    Agent -->|"1. Chat 请求 (X-Trace-Id + metadata.trace_id)"| L1
    Agent -->|"2. 工具调用 (X-Trace-Id / X-Tenant-Id / X-User-Roles)"| M1
    M2 -->|"3. Embedding / Rerank (X-Trace-Id)"| L1
    L3 --> U1
    L3 --> U2
    L3 --> U3
    LLM_GW -.->|"异步旁路写入/热加载"| Support
```

### 2.2 单次请求与故障降级时序图

```mermaid
sequenceDiagram
    autonumber
    participant A as Agent (graph.py)
    participant LG as LLM 网关 (ai-litellm :4000)
    participant M1 as 主模型 (Qwen3.8-27B)
    participant M2 as 备用模型 (DeepSeek-V3)
    participant MG as MCP 网关 (:8000)
    participant DB as 旁路落库 (SpendLogs / call_log)

    A->>A: 生成 trace_id，启动 TTFT 计时
    A->>LG: POST /v1/chat/completions (model=mcp-chat, metadata.trace_id)
    LG->>LG: Virtual Key 鉴权 + 限流 + Guardrails + drop_params
    LG->>M1: 转发主模型请求
    alt 主模型正常
        M1-->>LG: 流式 SSE / Tool Calls
        LG-->>A: 返回响应 (记录首个 chunk 即 ttft_ms)
    else 主模型超时或 429/5xx
        M1--xLG: 返回异常
        LG->>LG: 触发 Redis 失败计数与熔断冷却 (cooldown_time=300s)
        LG->>M2: 自动 Fallback 切至备用池 (mcp-chat-fallback)
        M2-->>LG: 流式 SSE / Tool Calls
        LG-->>A: 业务无感返回响应
    end
    LG--)DB: 异步写入 SpendLogs (trace_id, model, tokens, latency, status)

    opt 模型触发工具调用
        A->>MG: search_tools / describe_tool / call_tool (X-Trace-Id)
        MG->>LG: Embedding / Rerank (model=rag-embed / rag-rerank)
        LG-->>MG: 向量与精排分数
        MG--)DB: 写入 call_log (trace_id, stage, diagnostics, latency_ms)
        MG-->>A: 返回工具结果
    end
```

---

## 3. 架构边界与关键取舍

1. **双网关正交解耦，不把 LLM 封装成 MCP 工具**
   - 早期纪要曾提过“把大模型封装为 MCP 实现主备切换”；引入 `ai-litellm` 后应明确分工：**LLM 网关管模型流量、熔断降级与计费，MCP 网关管工具发现、权限与执行**，避免破坏原生 SSE 流式和 Tool Call 语义。
2. **禁止客户端与网关双重重试放大**
   - 主备切换、重试与冷却统一收敛到 `ai-litellm` 控制层；`agent/graph.py` 取消重复的 `FALLBACK_*` 双层配置，防止主模型异常时“客户端重试 × 网关重试”叠加导致延迟翻倍。
3. **LLM 层默认不开全局语义缓存**
   - Agent 多轮 Tool Call 带动态上下文，全局语义缓存极易误命中；缓存严格收敛在 MCP 网关侧的 **检索缓存（已实现）** 与 **白名单只读工具结果缓存**。

---

## 4. 分期改造清单（先讨论确认，再动代码）

### P0｜流量收口与熔断降级（核心必做）
- **`ai-litellm` 侧**（`D:\ai_code\ai-infra\litellm\config.yaml`）：
  - 新增本项目专属逻辑池 `mcp-chat`（`Qwen3.8-27B`）与 `mcp-chat-fallback`（`DeepSeek-V3` 等），配置 `fallbacks: [{"mcp-chat": ["mcp-chat-fallback"]}]`，复用已有的 `drop_params: true` 与 Redis 熔断冷却（`allowed_fails: 3`, `cooldown_time: 300`）。
  - Embedding / Rerank 复用 `rag-embed` / `rag-rerank`（或建 `mcp-embed` / `mcp-rerank` 独立别名）。
- **本项目侧**：
  - `.env` 将 `OPENAI_BASE_URL`、`EMBEDDING_BASE_URL`、`RERANK_BASE_URL` 统一指向 `http://127.0.0.1:4000/v1`，模型名改为逻辑名，移除上游明文 Key。
  - 精简 [agent/graph.py](../agent/graph.py) 重复的客户端 Fallback 逻辑，避免与 LiteLLM 叠床架屋。

### P1｜热切换、可用性落库与全链路 Trace 串联
- **`ai-litellm` 侧**：
  - 在 `ai-postgres` 新建独立库 `litellm`（与 `mcp_gateway` 隔离），开启 `database_url` 与 `store_model_in_db: true` → 自动解锁 **Admin UI 模型热切换**、**Virtual Key 预算限流** 与 **`SpendLogs` 可用性/Token/费用持久化**。
- **本项目侧**：
  - [agent/graph.py](../agent/graph.py)：`ChatOpenAI` 调用透传 `extra_body={"metadata": {"trace_id": effective_trace_id, "tags": [f"tenant:{tenant_id}"]}}`、`user=user_id` 及 Header `X-Trace-Id`。
  - [config/database.py](../config/database.py) / [gateway/reranker.py](../gateway/reranker.py)：Embedding 与 Rerank 请求接入 LiteLLM 并按需透传 `X-Trace-Id`。
  - [agent/cli.py](../agent/cli.py)：在终端输出已采集的 `metrics`（`ttft_ms`、`total_ms`、`tokens`、`models`）。

### P2｜治理增强（按需扩展）
- 在 `ai-litellm` 挂接轻量 `guardrails`（`pre_call` 敏感词 / 提示注入拦截与审计日志），对应早期安全需求；
- 结合 `Prometheus /metrics`（已在 `config.yaml` 开启）接入看板，监控模型可用率、TTFT 分位与 Token 成本。
