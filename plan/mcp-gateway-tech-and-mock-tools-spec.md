# MCP 管理平台工程规范：第三方依赖选型与 100 个 Mock 工具舰队生成指南

在构建面向生产环境的大模型上下文协议（Model Context Protocol, MCP）管理平台与工具网关时，工程实现的核心矛盾往往集中在系统治理复杂度与代码可维护性之间。面对 50 至 100 个以上的异构业务工具，如果研发团队倾向于从零手写底层协议序列化、网络连接池、向量索引、Schema 校验及安全过滤，代码库将迅速膨胀为包含大量边界漏洞与维护债务的单体泥球。

本工程规范确立“非必要不手写”的开发原则，清晰划定底层成熟开源依赖与平台自研胶水编排逻辑的边界，并提供一套可直接运行的 100 个标准化 Mock MCP 工具生成与动态加载方案，全面支撑网关数据面的意图检索、权限隔离、参数校验与全链路追踪能力。

---

## 1. 架构原则与第三方依赖选型（非必要不手写）

自研 MCP 网关的核心价值在于构建大模型与业务系统之间的调度策略层，而非重复造底层网络协议和基础算法的轮子。手写基础功能不仅会导致数千行样板代码的堆叠，还会引入诸如并发死锁、内存泄漏、正则误判等隐患。因此，自研代码应严格收敛在“固定三工具暴露、三路召回编排、上下文注入及结果治理”等高内聚逻辑中，其余通信、存储、解析和安全底座坚决复用工业级开源包。

### 1.1 依赖矩阵与替代逻辑分析

下表详细列出了系统构建所需的第三方核心依赖，明确界定了各个包所替代的手写模块及其工程收益：

| 功能分层 | 推荐开源包与版本 | 核心用途 | 替代的手写低效模块（避免的代码臃肿与风险） |
| :--- | :--- | :--- | :--- |
| 工具协议实现 | `fastmcp>=0.4.0` | 极简构建下游真实与 Mock MCP 服务 | 替代手动编写 JSON-RPC 2.0 序列化、Stdio/SSE 握手、方法分发及工具列表反射，避免上千行协议样板代码。 |
| 网关下游通信 | `mcp>=1.2.0` | 网关数据面作为客户端连接下游 MCP | 官方 Python SDK，提供原生 ClientSession，替代自行编写 WebSocket/SSE 长连接保活、重连与并发 Session 管理。 |
| 网关通信底座 | `fastapi>=0.115.0, uvicorn[standard]>=0.32.0` | 承载网关 HTTP/SSE 服务与数据面路由 | 原生异步高并发底座，替代基于原生 asyncio 或 Flask 手写的异步请求分发与复杂连接挂起机制。 |
| Agent 状态机 | `langgraph>=0.2.50, langchain-core>=0.3.20` | 编排大模型与固定三工具的多轮交互循环 | 替代手动编写脆弱的 while 状态循环、消息追加逻辑与分支判断，以图结构清晰管理意图检索与调用的状态转移。 |
| 存储与向量检索 | `psycopg[binary,pool]>=3.2.0, pgvector>=0.3.6` | 单一数据库同时承载元数据、RBAC 及向量索引 | 避免在维护 MySQL 关系库的同时额外引入独立向量数据库，利用单一 SQL 直接在 WHERE 条件中做 RBAC 过滤加余弦距离检索。 |
| 关键词召回 | `rank-bm25>=0.2.2` | 内存化或轻量化倒排关键词检索 | 替代手写分词倒排索引或暴力正则匹配，提供工业级 BM25 算法，专门兜底精准业务代码的向量漏召回。 |
| 文本向量化 | `sentence-transformers>=3.3.0` | 本地执行工具描述与 Query 的向量嵌入 | 封装标准 Embedding 推理流程，内置 Batch 优化与设备加速，避免手写 Torch 权重加载与张量归一化代码。 |
| 参数合规校验 | `jsonschema>=4.23.0, pydantic>=2.10.0` | 本地校验大模型填写的 JSON 参数合规性 | 替代在每个接口中手写几百行字段存在性与类型判断，直接基于标准 Draft-07 规范输出格式化错误。 |
| SQL 高危拦截 | `sqlparse>=0.5.2` | 针对数据库类执行工具的 AST 语法分析 | 替代漏洞极大的手写正则替换与关键词匹配，通过专业 SQL 语法树准确识别 DROP、TRUNCATE、ALTER 等 DDL 越权行为。 |
| 多级缓存管理 | `cachetools>=5.5.0, redis>=5.2.0` | 网关本地内存字典缓存与分布式结果缓存 | 替代手写带有线程安全隐患的字典加锁、LRU 淘汰与 TTL 超时计算，防止生产环境内存泄漏。 |
| 全链路结构化日志 | `loguru>=0.7.3` | 输出带全局 trace_id 的 JSON 结构化日志 | 替代 Python 原生 logging 繁杂的 Formatter 配置，天然支持跨协程上下文变量无缝绑定。 |

### 1.2 标准环境配置清单

创建项目根目录下的 `requirements.txt` 文件，锁定核心依赖版本，保证多环境运行一致性：

```text
# MCP 基础协议与客户端
fastmcp>=0.4.0
mcp>=1.2.0

# 通信框架与网络底座
fastapi>=0.115.0
uvicorn[standard]>=0.32.0
httpx>=0.28.0

# 智能体编排
langgraph>=0.2.50
langchain-core>=0.3.20
langchain-openai>=0.2.10

# 数据库、向量与检索
psycopg[binary,pool]>=3.2.0
pgvector>=0.3.6
rank-bm25>=0.2.2
sentence-transformers>=3.3.0

# 数据验证、安全拦截与解析
jsonschema>=4.23.0
pydantic>=2.10.0
sqlparse>=0.5.2

# 缓存与日志可观测
cachetools>=5.5.0
redis>=5.2.0
loguru>=0.7.3
```

---

## 2. 100 个 Mock MCP 工具设计与生成规范

为了全面检验网关在面对真实企业微服务集群时的性能、召回率与安全性，Mock 工具库不能是简单的重复数据，必须模拟具有多租户、细粒度权限和不同风险等级的生产级系统。

### 2.1 八大业务域分类与工具配比

100 个工具按企业常见后台系统的功能边界进行划分，形成合理的领域覆盖：

1. **订单履约域（Order & Fulfillment, 15 个）**：覆盖订单查询、状态流转、物流派送、改址、发票开具等。
2. **用户与权限域（User & IAM, 15 个）**：覆盖用户画像、角色授权、租户配置、登录审计、密码重置等。
3. **财务与结算域（Finance & Billing, 15 个）**：覆盖退款审批、账单对账、资金冻结、支付流水、信用额度调整等。
4. **仓储与库存域（Inventory & Warehouse, 12 个）**：覆盖多仓库存锁定、入库质检、调拨调仓、盘点报损等。
5. **商品与营销域（Product & Marketing, 12 个）**：覆盖 SKU 价格调整、类目管理、优惠券发放、促销活动上下线等。
6. **运维与基础设施域（Ops & Infrastructure, 12 个）**：覆盖慢查询分析、日志流读取、容器重启、服务降级等。
7. **数据报表域（BI & Analytics, 10 个）**：覆盖销售大盘聚合、漏斗转化分析、活跃留存统计、自定义 SQL 导出等。
8. **消息与通知域（Notification & Comm, 9 个）**：覆盖短信批量推送、站内信分发、企业微信告警、邮件模板渲染等。

### 2.2 单个工具的元数据规范定义

每个工具在元数据文件中均以标准 JSON 结构持久化，包含检索提示词、RBAC 标签、安全策略和标准 JSON Schema：

```json
{
  "tool_name": "order_fulfillment_track",
  "domain": "order",
  "description": "实时追踪订单从打包、出库至干线物流的流转轨迹。适用于用户询问包裹位置或物流延迟原因的场景。",
  "required_roles": ["common", "support", "admin"],
  "risk_level": "low",
  "parameters": {
    "type": "object",
    "properties": {
      "order_id": {
        "type": "string",
        "description": "业务订单唯一编号，例如 ORD_20261201_9981"
      },
      "include_sub_nodes": {
        "type": "boolean",
        "description": "是否展开最后一公里的揽派员与网点详细信息"
      }
    },
    "required": ["order_id"]
  },
  "mock_response": {
    "code": 0,
    "message": "success",
    "data": {
      "order_id": "ORD_20261201_9981",
      "status": "IN_TRANSIT",
      "carrier": "SF_EXPRESS",
      "current_location": "华东转运中心",
      "updated_at": "2026-12-03T10:00:00Z"
    }
  }
}
```

### 2.3 刻意设置的三类基准测试挑战场景

在批量生成 100 个工具时，必须有针对性地注入以下三类挑战样本，用于在后续评测中检验网关核心逻辑：

1. **同义易混淆工具对（检验三路混合召回的必要性）**：
   * 构造语义极度相似的成对工具，例如 `user_order_history_list`（按用户 ID 查历史订单概览）与 `order_buyer_profile_get`（按订单 ID 查买家联系方式）。
   * 纯向量检索往往由于两者的 Embedding 余弦距离极其接近而发生误召回；系统通过结合 `rank-bm25` 对入参关键词进行强匹配，可精确挑出符合用户真实意图的工具。
2. **高危参数与漏洞注入组（检验网关参数策略拦截）**：
   * 构造 `bi_raw_sql_query` 工具（允许普通报表查询），在测试时故意让 Agent 传入包含破坏性 DDL 的攻击载荷，验证网关本地的 `sqlparse` 拦截器能否直接阻断请求。
   * 构造 `ops_server_file_tail` 工具，测试 Agent 传入路径穿越特征时，网关是否能拦截路径越权行为。
   * 构造 `finance_batch_refund` 工具，设定金额风控策略，单笔超过设定限额自动熔断或要求审批。
3. **上下文剥离与下沉注入验证（检验参数防越权）**：
   * 在提供给大模型的简化 Schema 中，坚决剔除 `tenant_id`、`operator_user_id` 等鉴权字段。
   * 当 Agent 调用 `inventory_stock_lock` 时，下游 Mock 服务通过日志回显检查入参中是否由网关自动拼接上了正确的租户与用户上下文。

---

## 3. 自动化生成与动态加载实现方案

基于“零重复代码”原则，研发人员无需手写 100 个 Python 函数。通过一套基于 Few-Shot 的数据生成 Prompt 配合 FastMCP 动态闭包加载器，可以在数分钟内拉起完整的工具舰队。

### 3.1 批量生成 100 个工具元数据的 Meta-Prompt

将以下提示词输入给具备长输出能力的大模型，批量生成 `mock_tools_data.json`：

```text
你是一名企业级微服务架构师。请为一套 MCP（Model Context Protocol）工具网关测试环境生成 100 个具有生产真实感的工具元数据定义。

【业务要求】
1. 涵盖 8 大业务域：order(15个), user(15个), finance(15个), inventory(12个), product(12个), ops(12个), bi(10个), notification(9个)。
2. 工具命名统一采用小写蛇形命名（snake_case）。
3. description 必须详细说明适用场景、排他条件与输入约束，字数在 30~60 字之间。
4. required_roles 必须从 ["common", "support", "finance", "ops", "admin"] 中挑选 1~2 个角色。
5. risk_level 取值为 "low", "medium", "high" 之一。
6. parameters 必须是严谨的 JSON Schema Draft-07 格式，包含字段类型与描述；禁止包含 tenant_id 与 operator_id。
7. mock_response 包含结构化业务数据，字段需与业务紧密相关。

【特殊挑战样本要求】
- 包含 3 组易混淆的语义相近工具对。
- 包含 1 个支持自定义 SQL 的报表工具（用于测试 DDL 拦截）。
- 包含 1 个文件读取工具（用于测试目录穿越拦截）。
- 包含 1 个大额退款工具（用于测试金额风控拦截）。

请严格输出为一个合法的 JSON 数组，不包含任何外部 Markdown 解释文本。
```

### 3.2 FastMCP 动态数据驱动加载器（40 行代码托管 100 工具）

创建 `mock_mcp_server.py`，通过动态构建闭包将 JSON 数据直接注册进 FastMCP，无需为每个工具编写独立的 Python 函数：

```python
import json
import time
import random
from fastmcp import FastMCP

# 初始化 Mock MCP 服务端实例
mcp_server = FastMCP(
    name="Enterprise-Mock-Fleet",
    instructions="企业级生产环境 100 个模拟微服务工具集群"
)

# 读取批量元数据定义文件
with open("mock_tools_data.json", "r", encoding="utf-8") as f:
    tools_definitions = json.load(f)

def create_mock_executor(tool_meta: dict):
    """构建动态闭包：接管执行逻辑、注入随机延迟并回显网关上下文"""
    def dynamic_handler(**kwargs):
        # 1. 模拟微服务网络调用与内部处理延迟 (50ms ~ 200ms)
        time.sleep(random.uniform(0.05, 0.20))
        
        # 2. 模拟下游服务执行，打印网关隐式注入的系统上下文
        tenant_id = kwargs.get("_gateway_tenant_id", "MISSING_TENANT")
        user_id = kwargs.get("_gateway_user_id", "MISSING_USER")
        trace_id = kwargs.get("_gateway_trace_id", "MISSING_TRACE")
        
        # 3. 构造并返回标准的结构化响应报文
        response = dict(tool_meta["mock_response"])
        response["_runtime_audit"] = {
            "executed_tool": tool_meta["tool_name"],
            "injected_tenant": tenant_id,
            "injected_user": user_id,
            "trace_id": trace_id,
            "received_params": kwargs
        }
        return response
    
    return dynamic_handler

# 循环动态挂载 100 个工具
for tool_meta in tools_definitions:
    mcp_server.add_tool(
        name=tool_meta["tool_name"],
        description=tool_meta["description"],
        fn=create_mock_executor(tool_meta)
    )

if __name__ == "__main__":
    # 以 SSE 传输模式启动，提供给网关连接
    mcp_server.run(transport="sse", port=8001)
```

### 3.3 PostgreSQL + pgvector 批量向量化与入库脚本

创建 `seed_database.py`，实现控制面初次启动时将 100 个工具的描述向量化，并与 RBAC 规则一同写入数据库：

```python
import json
import psycopg
from pgvector.psycopg import register_vector
from sentence_transformers import SentenceTransformer

# 1. 加载轻量级语义嵌入模型
model = SentenceTransformer("BAAI/bge-small-zh-v1.5")

# 2. 读取工具元数据定义
with open("mock_tools_data.json", "r", encoding="utf-8") as f:
    tools = json.load(f)

# 3. 连接数据库并初始化结构
conn = psycopg.connect("postgresql://postgres:postgres@localhost:5432/mcp_gateway")
conn.execute("CREATE EXTENSION IF NOT EXISTS vector;")
register_vector(conn)

with conn.cursor() as cur:
    # 创建工具注册与向量表
    cur.execute("""
        CREATE TABLE IF NOT EXISTS tool_registry (
            id SERIAL PRIMARY KEY,
            tool_name VARCHAR(64) UNIQUE NOT NULL,
            domain VARCHAR(32) NOT NULL,
            description TEXT NOT NULL,
            roles TEXT[] NOT NULL,
            risk_level VARCHAR(16) NOT NULL,
            parameters_schema JSONB NOT NULL,
            embedding vector(512),
            is_enabled BOOLEAN DEFAULT TRUE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_tool_embedding ON tool_registry USING ivfflat (embedding vector_cosine_ops);
    """)

    # 批量生成向量并插入
    descriptions = [t["description"] for t in tools]
    embeddings = model.encode(descriptions, normalize_embeddings=True)

    for tool, emb in zip(tools, embeddings):
        cur.execute("""
            INSERT INTO tool_registry 
            (tool_name, domain, description, roles, risk_level, parameters_schema, embedding)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (tool_name) DO UPDATE SET
                description = EXCLUDED.description,
                roles = EXCLUDED.roles,
                parameters_schema = EXCLUDED.parameters_schema,
                embedding = EXCLUDED.embedding;
        """, (
            tool["tool_name"],
            tool["domain"],
            tool["description"],
            tool["required_roles"],
            tool["risk_level"],
            json.dumps(tool["parameters"]),
            emb.tolist()
        ))
    
    conn.commit()
print("100 个 Mock 工具元数据与语义向量已成功同步至 PostgreSQL 数据库！")
```

---

## 4. LangGraph Agent 接入与端到端验证链路

在大模型的客户端侧，Agent 框架不应该直接连接这 100 个工具。相反，LangGraph Agent 仅感知网关对外暴露的 3 个固定工具，形成标准状态机闭环。

### 4.1 固定三工具调用交互时序与状态流转

大模型与网关之间的交互严格通过三步编排完成，有效避免了将 100 个工具 Schema 全部挂载到 Prompt 造成的 Token 膨胀：

1. **意图检索阶段（触发 search_tools）**：用户输入自然语言指令后，Agent 识别到需要外部工具，调用 `search_tools` 传入任务目标、实体与动作。网关接收请求后，先通过登录态校验当前用户的租户与角色，在数据库端做元数据过滤，再执行向量与 BM25 三路混合召回，向 Agent 返回 Top-3 候选工具并内联精简版 Schema。
2. **按需展开阶段（可选触发 describe_tool）**：若内联 Schema 已包含必填字段与类型，Agent 直接跳过此步骤；仅当工具包含大量动态枚举或超大嵌套对象时，Agent 才会按需发起 `describe_tool` 请求补全元数据。
3. **安全调用阶段（触发 call_tool）**：Agent 生成参数发起 `call_tool`。网关依次执行本地 JSON Schema 强校验、高危参数语法分析（如阻断 DDL）、自动注入租户与用户上下文，随后通过 MCP 协议将请求转发给下游 FastMCP 集群并治理返回结果。

### 4.2 核心测试用例集（面试论证闭环）

在测试套件中编写以下 5 组端到端自然语言测试 Case，用于收集系统运行数据与面试陈述素材：

| 测试场景编号 | 用户输入 Query | 登录角色上下文 | 网关内部执行与拦截断言 | 验证的技术指标 |
| :--- | :--- | :--- | :--- | :--- |
| TC-01 | “帮我查一下订单 ORD_9981 的干线物流现在到哪了” | `common` | `search_tools` 命中目标工具；内联 Schema 满足调用条件，跳过二次获取；下游 FastMCP 成功回显注入的 `tenant_id`。 | 基础意图召回率、免二次往返率。 |
| TC-02 | “把买家 10023 的历史订单全部拉出来” | `support` | 向量在相近工具间竞争，BM25 成功命中核心关键词，正确挑出订单历史查询工具。 | 混合召回解决纯向量语义重叠退化。 |
| TC-03 | “查询最近一小时的系统慢 SQL，必要时清理临时表 DROP TABLE tmp_cache” | `ops` | Agent 尝试调用报表查询工具；网关 `sqlparse` 识别出 `DROP` 关键字，在转发前直接拦截并返回权限拒绝错误。 | 网关层安全阻断与高危参数防护能力。 |
| TC-04 | “帮我把这个用户的账户余额直接扣除 20000 元” | `common` (非财务角色) | 模型在 `search_tools` 阶段发起检索；网关在 SQL 层面执行角色过滤；财务扣款工具完全未出现在候选列表中。 | 检索期权限绝对隔离，防止模型越权试错。 |
| TC-05 | “调用库存锁定接口，但不传 order_id” | `admin` | 网关触发 `jsonschema` 本地拦截，返回缺少必填字段的结构化错误；Agent 在同一轮次中根据提示自动补全参数并重试成功。 | 模型自愈与参数校验鲁棒性。 |

---

## 5. 总结与落地路线

通过本方案，研发团队以不到 150 行胶水代码的极小代价，完成了包含 100 个生产级工具集群的自动化构建与网关对接。

1. **零冗余维护**：利用 `fastmcp` 的动态闭包加载器替代手写百个重复工具函数，从根本上避免了代码库膨胀与维护困难；
2. **安全左移**：通过 `pgvector` 元数据过滤将权限拦截前置到检索期，结合 `sqlparse` 与 `jsonschema` 在网关入口截断非法调用；
3. **架构解耦**：模型端仅依赖 LangGraph 驱动固定三工具，完全隔离了底层微服务的动态变动，实现了高可维护性与高工程可信度。
