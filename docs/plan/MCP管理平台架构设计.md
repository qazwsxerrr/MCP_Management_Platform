# MCP 管理平台架构设计

> 面向场景：工具规模 50+（持续增长）、以自研 MCP 为主、多租户
> 核心思路：网关对外只暴露 3 个固定工具，把「N 个工具的选择问题」变成「1 次检索 + 1 次调用」

---

## 0. 设计目标与约束

| 维度 | 内容 |
|---|---|
| 要解决的问题 | 工具数量增长后，上下文被工具定义挤占、模型选择准确率下降 |
| 必须支持 | 工具描述热更新、启用开关、权限管理、调用时长统计与优化闭环 |
| 规模假设 | 起步 50 个工具，规划容量 500+ |
| 工具来源 | 以自研为主（可控制描述与 schema 质量），后续接入第三方 |
| 部署形态 | 多租户，租户间工具可见性不同 |
| 缓存要求 | 三层分开管：元数据缓存走协议 `ttlMs`，检索缓存自定义，结果缓存默认关闭 |
| 关键约束 | 网关无状态可水平扩展；单次调用额外开销 ≤ 1 次模型往返 |

**三条不可妥协的原则**

1. 权限在**检索期**过滤，不是调用期拦截 —— 否则模型会反复试错，浪费轮次。
2. 工具描述**从代码单向同步**，平台只做覆盖 —— 否则描述必然与实现漂移。
3. 每次调用的链路可追踪 —— 三个工具共用一条 trace，否则无法定位是检索错了还是调用错了。

---

## 1. 架构总览

### 1.1 数据面：一次调用经过哪些组件

```mermaid
flowchart LR
    classDef model fill:#ede9fe,stroke:#7c3aed,color:#4c1d95
    classDef gw fill:#dbeafe,stroke:#2563eb,color:#1e3a8a
    classDef svc fill:#dcfce7,stroke:#16a34a,color:#14532d
    classDef store fill:#f1f5f9,stroke:#64748b,color:#334155
    classDef cache fill:#fce7f3,stroke:#db2777,color:#831843

    M["模型 / Agent<br/>只看到 3 个工具"]:::model
    T1["① search_tools<br/>意图召回"]:::gw
    T2["② describe_tool<br/>按需展开"]:::gw
    T3["③ call_tool<br/>校验后路由"]:::gw
    RC["检索缓存"]:::cache
    CC["结果缓存<br/>仅 cacheable 工具"]:::cache
    IDX[("向量索引<br/>已按租户过滤")]:::store
    META[("工具元数据")]:::store
    PIPE["校验 → 策略<br/>注入 → 路由"]:::gw
    S1["自研 MCP 舰队<br/>订单 · 库存 · 用户 · 支付"]:::svc
    S2["第三方 MCP<br/>适配 + 描述重写"]:::svc
    LOG[("调用日志 / 指标")]:::store

    M --> T1
    M --> T2
    M --> T3
    T1 --> RC --> IDX
    T2 --> META
    T3 --> CC --> PIPE
    PIPE --> S1
    PIPE --> S2
    S1 --> LOG
    S2 --> LOG
    PIPE -.写.-> LOG
```

> 高频工具可以有白名单旁路直连 MCP 服务，不进检索流程；50 个工具的规模下这条旁路可选，工具上到 200+ 再开。

### 1.2 控制面：配置如何到达网关

```mermaid
flowchart TB
    classDef ctrl fill:#fef3c7,stroke:#d97706,color:#78350f
    classDef store fill:#f1f5f9,stroke:#64748b,color:#334155
    classDef gw fill:#dbeafe,stroke:#2563eb,color:#1e3a8a
    classDef svc fill:#dcfce7,stroke:#16a34a,color:#14532d

    S1["自研 MCP 服务"]:::svc
    S2["第三方 MCP 服务"]:::svc
    SYNC["下游同步<br/>list_changed 通知<br/>+ 定时轮询 tools/list<br/>+ 内容 hash 比对"]

    C1["注册与健康治理"]:::ctrl
    C2["描述管理 · 版本 · 评测"]:::ctrl
    C3["开关 · 租户可见性 · 权限策略"]:::ctrl

    D1[("工具元数据<br/>含 schemaVersion")]:::store
    D2[("向量索引")]:::store
    D3[("配置中心")]:::store

    GW["网关本地缓存<br/>控制面故障时继续服务"]:::gw

    S1 -.tools/list.-> SYNC
    S2 -.tools/list.-> SYNC
    SYNC --> C1
    C1 --> D1
    C2 --> D1
    C2 --> D2
    C3 --> D3
    D1 --> GW
    D2 --> GW
    D3 --> GW
```

**关键点**：配置是**推送 + 定期全量拉取**双通道，网关本地缓存。管理平台挂掉时，数据面必须能用最后一版配置继续跑，不能每次调用都回查控制面。

**下游同步不能只靠通知**：`list_changed` 只告诉你有变化，不给 diff、不带版本号、也不保证送达。必须用「通知触发 + 定时轮询 `tools/list` + 内容 hash 比对」三件套兜底，hash 不变就跳过重建，避免每次轮询都全量重算 embedding。

### 1.3 数据面 vs 控制面

| | 数据面（网关） | 控制面（管理平台） |
|---|---|---|
| 职责 | 检索、校验、路由、调用、结果治理 | 注册、配描述、配权限、发版本、看指标 |
| 延迟要求 | P99 < 200ms（不含下游） | 无实时要求 |
| 可用性 | 多活、无状态 | 单点可接受，操作可串行 |
| 故障影响 | 全部工具不可用 | 新配置不生效，存量调用不受影响 |

**关键隔离点**：控制面挂掉时，数据面必须能用最后一版配置继续跑。所以配置是**推送到网关本地 + 定期全量拉取兜底**，不能每次调用都查管理平台。

---

## 2. 对外暴露的三个工具

### 2.1 接口定义

| 工具 | 入参 | 出参 | 设计要点 |
|---|---|---|---|
| `search_tools` | `task`（要做什么）<br/>`entity`（操作对象）<br/>`action`（read/write/delete）<br/>`category?`（业务域，可选） | 按业务域分组的 `[{name, description, schema_精简, score}]`，top-3 ~ top-5 | **必须内联精简 schema**，否则模型只能再问一次 |
| `describe_tool` | `tool_name`<br/>`sections`（enums / schema / examples / constraints） | 指定 section 内容 | 只用于**动态枚举值**和超大 schema 的按需展开，不是必经步骤 |
| `call_tool` | `tool_name`<br/>`args` | 工具结果（治理后） | 内部完成校验、策略、上下文注入、路由、结果治理 |

**为什么不拆成「取参数」独立工具**：模型拿不到参数定义时会跳过这一步直接猜，或在两次往返中丢上下文。正确做法是 search 时给足 80% 的信息，describe 只补那 20% 的动态部分。

**schema 精简规则**（需在平台侧维护一份规则）

- 保留：必填字段、类型、一行说明、枚举（≤ 10 个值时内联）
- 删除：`tenant_id` / `user_id` / `trace_id` / `page` / `page_size` 等由网关注入的字段
- 截断：单字段说明超过 80 字符的截到 80，完整版留给 `describe_tool`

### 2.2 一次调用的完整时序

```mermaid
sequenceDiagram
    autonumber
    participant M as 模型
    participant G as MCP 网关
    participant R as 召回与重排
    participant P as 权限策略
    participant S as MCP 服务
    participant O as 日志与指标

    M->>G: search_tools(task, entity, action)
    opt 检索缓存命中
        G-->>M: 直接返回缓存的 top-k
    end
    G->>P: 解析租户 + 用户身份
    P-->>G: 可见工具子集
    G->>R: 混合召回（限定可见子集）
    R-->>G: top-10
    G->>G: 重排 → top-3，按业务域分组
    G-->>M: 工具名 + 描述 + 精简 schema
    Note over M: 模型判断信息是否足够
    opt 需要动态枚举或完整 schema
        M->>G: describe_tool(name, sections)
        G-->>M: 枚举值 / 完整定义 / 示例
    end
    M->>G: call_tool(name, args)
    opt 结果缓存命中（仅 cacheable 工具）
        G-->>M: 直接返回，并计入命中率
    end
    G->>G: JSON Schema 校验
    alt 校验失败
        G-->>M: 结构化错误 + 期望格式（供模型自愈）
    end
    G->>P: 参数级策略检查
    alt 命中高危规则
        P-->>G: 拦截 / 转人工审批
        G-->>M: 拒绝原因与替代方案
    end
    G->>G: 注入 tenant / user / trace
    G->>S: tools/call
    S-->>G: 原始结果
    G->>G: 结果治理（截断 / 转存 / 隔离标记）
    G-->>M: 治理后的结果
    G->>O: 全链路 trace 与指标落库
```

**要点**：`trace_id` 在 `search_tools` 时生成并贯穿三次工具调用，这样才能回答「这个工具是检索出来的，还是模型幻觉出来的」。

---

## 3. 核心子系统

### 3.1 检索子系统

```mermaid
flowchart LR
    classDef n fill:#dbeafe,stroke:#2563eb,color:#1e3a8a
    classDef warn fill:#fee2e2,stroke:#dc2626,color:#7f1d1d

    Q["task / entity / action"]:::n --> RW["query 归一<br/>同义词 · 中英对齐<br/>业务域词表"]:::n
    RW --> V["向量召回<br/>pgvector + tenant filter"]:::n
    RW --> B["关键词召回<br/>BM25 · 工具名精确"]:::n
    V --> F["合并去重"]:::n
    B --> F
    F --> RR["重排<br/>top-10 → top-3"]:::n
    RR --> GRP["按业务域分组返回"]:::n
    GRP --> EM{"空召回?"}
    EM -->|是| CAT["返回业务域目录<br/>让模型缩小范围"]:::warn
    EM -->|否| OK["返回工具列表"]:::n
```

| 设计点 | 选择 | 理由 |
|---|---|---|
| 召回策略 | 向量 + BM25 + 工具名精确，三路加权 | 工具名（`order_cancel`）是极强的信号，纯向量会漏 |
| 中英对齐 | 建业务域词表 + 同义词表 | 模型生成的描述是中文，工具名和参数名是英文 |
| 空召回 | 返回业务域目录，不返回空数组 | 空数组会让模型放弃；目录能让它换个问法 |
| 分词 | 工具名按下划线/驼峰切分后入索引 | `order_cancel` → `order` `cancel`，显著提升关键词召回 |
| 索引更新 | 异步重建 + 版本号 + 原子切换 | 描述热更新后不能立即覆盖线上索引 |

### 3.2 权限子系统：两层模型

**必须把这两层物理隔开**，混在一起会变成维护不动的权限大矩阵。

```mermaid
flowchart TB
    subgraph A["第一层 · 工具可见性（平台控制，检索期生效）"]
        A1["租户 → 可见工具集"]
        A2["角色 / 用户 → 额外授权"]
        A3["启用开关 → 全局下线"]
    end
    subgraph B["第二层 · 数据权限（下沉到 MCP 服务）"]
        B1["网关透传身份上下文"]
        B2["下游按行级策略过滤"]
        B3["高危操作 → 人工审批"]
    end
    A1 --> A2 --> A3
    A3 -->|可见工具集| B1
    B1 --> B2 --> B3
```

| 层 | 管什么 | 谁来判断 | 失败表现 |
|---|---|---|---|
| 工具可见性 | 能不能看到 / 能不能调这个工具 | 网关 | 检索结果里根本不出现 |
| 参数策略 | 参数取值合不合规（禁 DDL、限目录、限金额） | 网关 | 调用前拦截，返回可读原因 |
| 数据权限 | 能操作哪些数据行 | 下游 MCP | 返回空结果或权限错误 |

**参数级策略示例**

```yaml
- tool: db_sql_execute
  deny: ["DROP ", "TRUNCATE ", "ALTER "]
- tool: file_read
  require_prefix: "/data/tenant/${tenant_id}/"
- tool: payment_refund
  max_amount: 5000
  over_limit: require_approval
```

### 3.3 工具面治理（上线前必须做）

这是整个方案里**收益最高、最容易被跳过**的一步。50 个自研接口按 1:1 包装，会得到 150 个语义重叠的工具，之后无论怎么优化检索都救不回来。

```mermaid
flowchart LR
    subgraph BAD["写法 A · 接口 1:1 包装（反例）"]
        B1["GET /order/{id}"] --> BT1["getOrderById"]
        B2["GET /order/list"] --> BT2["listOrders"]
        B3["POST /order/cancel"] --> BT3["cancelOrder"]
        B4["POST /order/refund"] --> BT4["refundOrder"]
        BT1 --> BW["4 个工具描述都含「订单」<br/>向量空间挤成一簇"]
        BT2 --> BW
        BT3 --> BW
        BT4 --> BW
    end

    subgraph GOOD["写法 B · 意图级聚合（推荐）"]
        G1["order_query<br/>by: id / no / user / status"]
        G2["order_change<br/>action: cancel / refund / close"]
        G1 --> GW["2 个工具，边界清晰"]
        G2 --> GW
    end
```

**规范要点**

1. **意图级聚合**：同一对象的读 / 写收敛成 2-3 个工具，动作用参数区分。
2. **上下文下沉**：`tenant_id` / `user_id` / 分页 / `trace_id` 由网关注入，schema 里不出现。
3. **命名固定** `域_对象_动作`：`stock_query`、`order_cancel`、`user_bind`。
4. **枚举内联**：自研才能做到，枚举值能大幅降低模型填错参数的概率。
5. **禁止跨域工具**：一个工具只服务一个业务域，否则检索时归属不明。

### 3.4 热更新管道

```mermaid
flowchart TB
    classDef src fill:#f1f5f9,stroke:#64748b,color:#334155
    classDef ctrl fill:#fef3c7,stroke:#d97706,color:#78350f
    classDef ok fill:#dcfce7,stroke:#16a34a,color:#14532d
    classDef no fill:#fee2e2,stroke:#dc2626,color:#7f1d1d

    CODE["代码内注解<br/>描述基线"]:::src --> META
    OPS["平台侧 override<br/>面向模型的调优"]:::src --> META
    SYNC["下游同步<br/>通知 + 轮询 + hash"]:::src --> META
    META[("工具元数据<br/>schemaVersion")]:::ctrl --> VER["版本化 v1 → v2"]:::ctrl
    VER --> IDX["影子索引重建<br/>不影响线上"]:::ctrl
    IDX --> EVAL{"评测集回归<br/>Recall@5 对比"}:::ctrl
    EVAL -->|通过| SW["原子切换 + 多实例广播<br/>→ 灰度租户 → 全量生效"]:::ok
    EVAL -->|不通过| RJ["驳回，保留旧版"]:::no
    SW --> MODEL["模型侧零感知<br/>3 个工具定义不变"]:::ok
```

| 变更类型 | 生效方式 | 生效延迟目标 |
|---|---|---|
| 启用 / 禁用 | 立即广播，网关本地缓存失效 | < 5s |
| 描述修改 | 重建向量 → 评测 → 原子切换 | < 2min |
| schema 修改 | 同上，并 bump `schemaVersion` | < 2min |
| 权限变更 | 立即广播 | < 5s |

**一致性处理**：调用时携带 `schemaVersion`，若模型使用的旧 schema 与当前版本不符，返回结构化错误（含新 schema 摘要），让模型自己修正，不要返回晦涩的校验失败。

**协议提供的能力边界**

| 维度 | 协议提供 | 需要自己补 |
|---|---|---|
| 变更信号 | `notifications/tools/list_changed`（server → client） | —— |
| 能力声明 | `capabilities.tools.listChanged` | 校验下游是否真的实现 |
| 粒度 | 列表级，只说「变了」 | 字段级 diff、变更内容 |
| 版本 | 无 | 自维护 `schemaVersion` |
| 送达 | 尽力而为，不保证 | 定时轮询 + hash 比对兜底 |
| 模型侧通知 | 需要 client 自己处理 | **本架构不需要**（见下） |

**这个架构的额外优势**：模型侧看到的始终是固定 3 个工具，定义不随业务工具描述变化。传统做法（直连 N 个工具）每次改描述都要发 `list_changed` → 模型侧工具列表变 → **prompt 前缀缓存全部失效**，成本和延迟一起涨。折叠成 3 个工具后，改描述只是网关内部换一份索引，模型侧零感知。

所以在本架构里，热更新**不是协议问题，是数据处理问题**：改元数据 → 重建 embedding → 评测 → 原子切索引。反过来也解释了为什么不做会话级工具挂载——一旦挂载，工具列表就在模型侧动态变化，等于把 `list_changed` 和缓存失效问题又请回来了。

### 3.5 缓存设计：三层，别混在一起

**关键事实**：规范里可缓存的结果只有 `server/discover`、`tools/list`、`prompts/list`、`resources/list`、`resources/templates/list`、`resources/read` —— **`tools/call` 不在其中**。工具调用结果协议层面就不支持缓存，因为调用有副作用。所以结果缓存必须自己实现，也是三层里风险最高的。

```mermaid
flowchart TB
    classDef l1 fill:#fef3c7,stroke:#d97706,color:#78350f
    classDef l2 fill:#dbeafe,stroke:#2563eb,color:#1e3a8a
    classDef l3 fill:#fce7f3,stroke:#db2777,color:#831843

    S1["① 元数据缓存 · 协议支持<br/>tools/list · prompts/list · resources/read"]:::l1
    S1 --> M1["下游返回 ttlMs + cacheScope"]:::l1
    M1 --> M2["网关本地缓存"]:::l1
    M2 --> M3{"收到 list_changed?"}:::l1
    M3 -->|是| M4["立即失效"]:::l1
    M3 -->|否| M5["按 ttlMs 过期"]:::l1

    M5 --> S2["② 检索缓存 · 自定义<br/>query → top-k"]:::l2
    S2 --> R1["key = tenant<br/>+ 可见工具集 hash<br/>+ 归一化 query"]:::l2
    R1 --> R2["命中直接返回，跳过召回与重排"]:::l2

    R2 --> S3["③ 结果缓存 · 自定义，默认关闭<br/>tools/call 协议不支持缓存"]:::l3
    S3 --> C1["仅 cacheable:true 的工具"]:::l3
    C1 --> C2["key = tenant + user + tool<br/>+ version + 归一化参数"]:::l3
    C2 --> C3["写操作按实体标签失效"]:::l3
```

| 层 | 协议支持 | 默认策略 | 主要风险 |
|---|---|---|---|
| 元数据（`tools/list` 等） | ✅ `ttlMs` + `cacheScope` | 开启 | `cacheScope` 误用导致跨租户串数据 |
| 检索结果 | ❌ | 开启，TTL 设短 | 权限变更后未失效，泄漏工具可见性 |
| 工具调用结果 | ❌ | **关闭**，按工具白名单 | 数据不一致、权限穿透 |

`ttlMs` 语义等同 HTTP 的 `max-age`：`0` 立即过期，缺失按 `0` 处理，负数忽略。

**多租户下的两个雷**

1. **`cacheScope: public` 会串租户**。它表示这份缓存可跨用户共享。如果下游 server 把带租户差异的 `tools/list` 标成 `public`，网关一缓存就越界了。接入时必须审计：自研可控，第三方的强制校验，不合规就降为 `private`。
2. **结果缓存 key 少一个维度就是泄漏**：`hash(tenant_id + user_id + tool_name + tool_version + 归一化参数)`，五个都不能省。

**结果缓存要做就做对四件事**

1. 默认关闭，在工具元数据里显式声明 `cacheable: true`；
2. key 含全部权限维度（租户、用户、工具版本、归一化参数）；
3. 写操作按**实体标签**失效（如 `order:12345`），否则用户改完数据看不到变化，比不加缓存更伤体验；
4. 命中率进指标，否则不知道到底省了多少。

> **两个容易混的概念**：大结果转对象存储属于**上下文治理**，不是缓存。两者失效策略完全不同，不要共用一套存储。

### 3.6 可观测性与指标

**只统计调用时长不够** —— 时长只能说明「慢」，说不出「该改哪里」。真正驱动优化的是检索侧指标。

| 类别 | 指标 | 用途 |
|---|---|---|
| 检索侧 | 召回命中率（召回的工具最终是否被调用） | 描述质量的核心指标 |
| 检索侧 | 空召回率、低分召回率 | 判断是否需要补同义词或调权重 |
| 检索侧 | 检索后未调用率 | 描述有误导性 |
| 检索侧 | MRR（正确工具排第几） | 衡量排序质量 |
| 检索侧 | 平均往返次数 | 直接对应延迟与成本 |
| 调用侧 | P50 / P95 / P99 时长 | 基础容量与体验 |
| 调用侧 | 失败率、下游超时率 | 依赖健康度 |
| 调用侧 | **参数校验失败率** | 直接暴露 schema 描述不清 |
| 缓存侧 | 元数据缓存命中率、被动失效次数 | 判断 `ttlMs` 是否合理 |
| 缓存侧 | 检索 / 结果缓存命中率 | 判断某个工具是否值得开缓存 |
| 治理侧 | 索引新鲜度（描述变更 → 可检索） | 热更新是否真的生效 |
| 治理侧 | 每租户可见工具数分布 | 发现权限配置错误 |

**优化闭环**：描述版本 → 影子流量 → 评测集对比 → 灰度 → 全量。`search_tools` 生成的 `trace_id` 是把这些指标串起来的唯一线索。

### 3.7 第三方工具接入：描述重写管道

第三方 MCP 的 `tools/list` 描述质量不可控——动辄几百字、中英混杂、只说「这个接口做什么」不说「什么时候该用」、枚举缺失、参数说明为空。**直接拿原文 embed 会污染整个索引**，把召回质量一起拉下去。

```mermaid
flowchart LR
    classDef src fill:#f1f5f9,stroke:#64748b,color:#334155
    classDef proc fill:#dbeafe,stroke:#2563eb,color:#1e3a8a
    classDef chk fill:#fef3c7,stroke:#d97706,color:#78350f
    classDef warn fill:#fee2e2,stroke:#dc2626,color:#7f1d1d
    classDef ok fill:#dcfce7,stroke:#16a34a,color:#14532d

    IN["第三方 tools/list<br/>原始描述"]:::src --> QC{"描述质量检查"}:::chk
    QC -->|超长 / 无结构 / 缺枚举| RW["模型重写<br/>面向模型的说法"]:::proc
    QC -->|合格| NORM["schema 规范化<br/>裁剪 · 扁平化 · 补枚举"]:::proc
    RW --> NORM
    NORM --> SEC{"cacheScope 审计"}:::chk
    SEC -->|public 且含租户差异| FIX["强制降为 private"]:::warn
    SEC -->|通过| EMB["重新 embed"]:::proc
    FIX --> EMB
    EMB --> REG["注册入平台<br/>source = third_party"]:::ok
```

**要点**

1. **重写是离线任务**，不能每次拉 `tools/list` 都跑一遍模型。重写结果做版本管理，原始描述一并保留，方便排查「模型为什么选错」。
2. **重写只做表达转换，不做能力扩张**。重写后要做能力一致性抽查，防止描述承诺了它做不到的事。
3. **能力边界必须写进描述**：第三方工具往往有隐含限制（配额、地域、权限范围），不显式写出来模型就会滥用。
4. **`cacheScope` 审计是硬门禁**，不合格直接降级，不进入索引。

### 3.8 检索质量评测集

没有评测集的描述调优就是盲改——改完不知道变好还是变坏。这是「热更新描述」能否形成闭环的前提。

```mermaid
flowchart LR
    classDef src fill:#f1f5f9,stroke:#64748b,color:#334155
    classDef proc fill:#dbeafe,stroke:#2563eb,color:#1e3a8a
    classDef chk fill:#fef3c7,stroke:#d97706,color:#78350f
    classDef warn fill:#fee2e2,stroke:#dc2626,color:#7f1d1d
    classDef ok fill:#dcfce7,stroke:#16a34a,color:#14532d

    SEED["种子集<br/>人工编写"]:::src --> SET
    TRAFFIC["真实流量回放<br/>trace 采样"]:::src --> SET
    ADV["对抗集<br/>易混工具对"]:::src --> SET
    SET["评测集<br/>三元组 + 期望工具"]:::proc --> RUN["批量跑 search_tools"]:::proc
    RUN --> METRIC["Recall@5 · MRR<br/>空召回率"]:::chk
    METRIC --> GATE{"对比基线"}:::chk
    GATE -->|不退化| PASS["允许发布"]:::ok
    GATE -->|退化| BLOCK["阻断，回描述调优"]:::warn
```

| 项 | 建议 |
|---|---|
| 覆盖度 | 每个工具至少 2 条 query，50 个工具起步 100-200 条 |
| 对抗集 | 专门覆盖「语义相邻但用途不同」的工具对，这是最常错的地方 |
| 通过门槛 | Recall@5 不低于基线，MRR 退化不超过 2% |
| 流量回放 | 从 `call_log` 采样真实 query 定期回放，防止指标虚高 |
| 冷启动 | 新工具接入必须补 2-3 条用例才能进索引 |

---

## 4. 多租户设计

### 4.1 配置三级继承

```mermaid
flowchart TB
    P["平台默认<br/>启用状态 · 描述基线 · 策略模板"]
    T["租户覆盖<br/>可见性 · 启用开关 · 参数策略"]
    U["用户 / 角色覆盖<br/>额外授权 · 配额"]
    E["生效配置（运行时合并）"]
    P --> T --> U --> E
```

**一条简化建议**：描述不做租户级覆盖。租户间称呼差异（「客户」vs「会员」）用同义词表解决，不要为每个租户存一份描述 —— 否则 embedding 数量翻倍，收益却接近零。

### 4.2 隔离策略

| 资源 | 隔离方式 | 说明 |
|---|---|---|
| 工具元数据 | 共享表 + `tenant_id` | 工具定义本身是平台资产 |
| 向量索引 | 单集合 + metadata filter | 几千到几万向量，pgvector 足够；非必要不引入独立向量库 |
| 配置 | 三级继承，运行时合并 | 覆盖项存差量，不存全量 |
| 凭据 | 按租户独立托管 | 第三方 token 绝不共用 |
| 缓存 | key 前缀按租户隔离 | 元数据缓存可共享，结果缓存必须租户+用户双隔离 |
| 调用日志 | 按租户分区，保留期可配 | 合规与成本平衡 |

---

## 5. 关键数据模型

| 表 | 关键字段 | 说明 |
|---|---|---|
| `mcp_server` | id, name, transport, endpoint, protocol_version, health, credential_ref | 服务注册与健康 |
| `tool` | id, server_id, name, category, description_base, schema, cacheable, cache_ttl, status | 工具元数据（代码同步而来） |
| `tool_override` | tool_id, scope_type, scope_id, description, enabled | 平台侧覆盖（租户 / 用户） |
| `tool_version` | tool_id, version, description, schema, eval_score, status | 版本与评测记录 |
| `tool_embedding` | tool_id, version, model, vector | 向量索引 |
| `policy` | subject_type, subject_id, tool_name, effect, param_rules | 可见性 + 参数策略 |
| `call_log` | trace_id, tenant, user, tool, args_hash, latency, status, error_code | 调用明细（异步落库） |
| `metric_rollup` | 维度组合 + P50/P95/P99、失败率、召回命中率 | 预聚合，供看板 |

> 大结果不落库：超阈值的结果转对象存储，`call_log` 里只存引用。
>
> 缓存的字段归属要分清：`ttlMs` / `cacheScope` 由下游 MCP 返回，网关只做透传与合规校验；`cacheable` / `cache_ttl` 是平台侧配置。

---

## 6. 关键设计决策

| 决策点 | 选择 | 理由 | 代价 |
|---|---|---|---|
| 三工具拆分 | search 内联精简 schema，describe 只补动态信息 | 避免多一次往返，防止模型跳过取参步骤 | 需维护 schema 精简规则 |
| 会话级工具挂载 | **不做** | 50-500 工具规模收益小；动态改工具列表会破坏 prompt 前缀缓存 | 每次多一次检索（检索本身很便宜） |
| 召回策略 | 混合（向量 + BM25 + 工具名） | 工具名是强信号，纯向量会漏 | 需调权重、建词表 |
| 权限模型 | 两层分离（可见性 / 数据权限） | 避免权限矩阵爆炸 | 下游 MCP 需配合身份透传 |
| 描述来源 | 代码单向同步 + 平台覆盖 | 防止描述与实现漂移 | 需 CI 集成 |
| 向量库 | pgvector | 规模小，少一个运维组件 | 上量到万级以上再考虑迁移 |
| 空召回处理 | 返回业务域目录 | 空数组会让模型放弃 | 需维护业务域分类 |
| 网关状态 | 无状态 + 配置本地缓存 | 水平扩展 | 多实例广播一致性需处理 |
| 元数据缓存 | 协议 `ttlMs` + 变更通知失效 + 轮询兜底 | 协议原生支持，成本最低 | 需审计第三方 `cacheScope` |
| 检索缓存 | 开启，TTL 短 | 高频重复 query 收益明显 | 权限变更后需主动失效 |
| 结果缓存 | **默认关闭**，按工具白名单开启 | 写操作与非幂等工具缓存会脏读 | 需按实体标签维护失效，key 要含权限维度 |

---

## 7. 分期落地

### 第一期：跑通（50 个工具，1-2 个租户）

- 工具面治理：意图级聚合、命名规范、上下文下沉
- 业务域分类 + 关键词为主的混合检索（向量作为次要信号）
- 三个工具（按本文定义）
- 元数据缓存（协议 `ttlMs`）+ 检索缓存
- 调用链路 trace + 基础指标
- 目标：**验证模型能否选对工具**，而不是追求检索算法先进

### 第二期：上量（150+ 工具，租户铺开）

- 向量召回权重提升 + 重排上线
- 租户可见性过滤（检索期）
- 描述版本化 + 评测集 + A/B
- 热更新管道完整化（影子索引、灰度）
- 结果缓存白名单 + 实体标签失效
- 目标：**检索质量可量化、描述可实验**

### 第三期：生态（接入第三方）

- 第三方工具适配层与描述重写（不可控描述统一改写后再 embed）
- schema 规范化管道（裁剪超长说明、扁平化深嵌套）
- `cacheScope` 审计门禁（`public` 一律降为 `private`）
- 高危工具审批流
- 目标：**在不牺牲检索质量的前提下扩容**

---

## 8. 已知风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| 接口 1:1 包装导致工具膨胀 | 检索准确率崩塌 | 上线前强制工具面评审 |
| 动态工具列表破坏 prompt 缓存 | 成本与延迟反弹 | 本期不做挂载 |
| 下游 MCP 不接受身份透传 | 数据权限失效 | 自研侧统一 SDK 强制接收上下文 |
| 描述质量差 → 召回不准 | 模型反复检索 | 评测集 + 描述 A/B 前置到第二期 |
| 第三方返回内容含提示注入 | 安全事件 | 结果隔离标记，不与会话指令混层 |
| 长耗时工具阻塞 | 模型超时放弃 | 超时阈值 + 异步任务化（任务 ID + 轮询） |
| 结果缓存穿越权限 | 跨租户数据泄漏 | 默认关闭 + key 含 tenant/user，只对白名单工具开 |
| 第三方 `cacheScope: public` | 元数据缓存串租户 | 接入时强制审计，不合规降级为 `private` |
| 描述热更新后索引未切换 | 模型按旧描述选工具 | 索引带版本号，`schemaVersion` 不匹配返回可自愈错误 |
| 评测集与真实流量脱节 | 指标虚高，线上仍出错 | 定期用 `call_log` 采样回放，补充对抗集 |

---

## 附：三个工具的一句话定义

```
search_tools(task, entity, action, category?) 
  → 我要做 X，有哪些工具能干？给我名字、描述和够用的参数

describe_tool(tool_name, sections)
  → 这个工具我还有哪几个值不清楚（主要是枚举）

call_tool(tool_name, args)
  → 就用这个，参数给你，帮我调
```
