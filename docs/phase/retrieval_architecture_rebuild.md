# MCP 工具检索架构重建方案（渐进式披露 + 混合召回 + 交叉重排 + 评测闭环）

> **阶段定位**：架构重构设计文档（对应现有 100 个 FastMCP Mock 工具验证环境）
> **核心目标**：以**渐进式披露（Progressive Disclosure）**为第一原则，在严格控制模型上下文膨胀与幻觉的前提下，重建高召回、高精排、可诊断、可量化的 MCP 工具检索子系统。

---

## 0. 重建背景与现状诊断

当前 [gateway/retriever.py](../gateway/retriever.py) 仅实现了最简化的**单路纯向量召回骨架**，存在以下核心短板：

1. **工具入参边界不清**：
   - `top_k` 暴露给了大模型，但模型缺乏全局上下文预算视角，容易乱填导致漏召回或上下文污染；
   - `action`（`read/write/delete/any`）既未做 SQL 硬过滤，也未做可控重排加权，仅作为英文标签拼进 Embedding 文本，信号极弱且易受模型误判干扰；
   - `category` 当前直接做 SQL 硬过滤（`t.domain = %s`），但模型在首次检索前无法获知合法 `domain` 列表（且接入多来源/第三方 MCP 后域会动态扩展）：拼写、单复数或中英文偏差（如 `file`/`db`/`"文件"`）会直接导致空召回，猜偏到相邻真实域（如查 `knowledge` 却传 `files`）更会截杀正确工具且不触发 `available_domains` 空召回兜底。
2. **召回能力过于单薄**：
   - 仅依赖单路 `pgvector` 余弦相似度，缺失关键词与工具名精确匹配信号（`.venv` 已安装 `rank-bm25`、`jieba`、`redis`，但尚未接入）；
   - 英文下划线/驼峰工具名与中文业务意图之间缺少分词切分与同义词对齐。
3. **精排与截断脆弱**：
   - 缺少 Cross-Encoder 交叉重排，对同实体不同操作或易混能力边界（如“搜网页 vs 搜知识库”、“读本地文件 vs 读知识库文档”、“邮件草稿 vs 发送邮件”）区分度不足；
   - 依赖单一绝对余弦阈值 `min_score = 0.60`，在不同 query 长度与语义分布下极易误杀或放水（当前 2.0.0 验证集 208 条用例基线实测 Recall@5 仅 `85.5%`，29 条漏召回中有 22 条被 `0.60` 误杀成空召回，同时 6 条域外负例有 2 条漏过）。
4. **缺少可观测与消融评测闭环**：
   - 没有结构化的**丢弃诊断（Drop Diagnostics）**，无法回答“目标工具是粗排没捞到，还是被重排/阈值误杀了”；
   - 现有 `scripts/evaluate_mock_retrieval.py` 仅跑单一线上配置且未覆盖 `category` 鲁棒性与多阶段消融对比，无法量化每次改动的 Recall@5 / MRR 收益。

---

## 1. 接口参数收口（入口治理）

对外暴露的 `search_tools`（[gateway/app.py](../gateway/app.py) 与 [agent/gateway_tools.py](../agent/gateway_tools.py)）参数收口如下：

| 参数 | 变更 | 理由与职责 |
|---|---|---|
| `task: str` | **保留** | 用户的业务任务意图描述（用于 Dense 语义召回、BM25 分词与 Reranker 交叉打分） |
| `entity: str` | **保留** | 操作核心实体（如“网页”、“本地文件”、“代码仓库”、“日历事件”），强约束模型补全实体上下文 |
| `action: str = "any"` | **保留（语义重构）** | **不再拼进 Embedding 文本**；改为重排后阶段的可控轻量加权（`+action_match_bonus`）与诊断字段，不硬过滤以防模型把 `write`/`delete` 猜混导致空召回 |
| `category: str \| None = None` | **保留（语义重构）** | **取消 SQL 硬过滤，改为「语义/词法线索 + 阈值过滤后的温和同域加权」**（`+category_match_bonus`）；工具描述明确标注仅作可选能力域提示而非硬过滤器，不将动态域列表写死进 Schema `enum`（保持 Prompt 前缀缓存稳定，兼容后续新增第三方域）；空召回时仍返回 `available_domains` 目录引导重试 |
| `top_k` | **移除对外暴露** | 收归网关内部策略配置 `GatewayPolicyConfig.default_top_k`（默认 5），不再让模型自行决定（内部 Python 方法可保留可选参数供单测/评测脚本使用） |

---

## 2. 检索架构选型依据（业界实践与组件取舍）

参考 Anthropic `tool_search_tool`、ScaleMCP（工具文档加权向量化）、MCP-Zero（分层语义路由）及企业级 MCP Gateway 的主流实践，结合**工具检索 ≠ 文档 RAG**的特性，各组件取舍如下：

| 组件 | 选型结论 | 工程理由 |
|---|---|---|
| **Dense 稠密向量召回** | **✅ 采用（`pgvector`）** | 走现有在线 `BAAI/bge-m3` API，解决中文口语意图到英文工具名的语义鸿沟；索引文本去除冗长参数说明稀释，聚焦工具名分词 + 域 + 核心描述 |
| **BM25 词法/稀疏召回** | **✅ 采用（`jieba` + `rank-bm25`）** | 解决精确工具名、缩写（`PR`/`CI`/`SQL`/`OCR`/`TTS`/`RSS`）、专有技术词匹配；百~千级工具规模下内存子集打分耗时 `< 1ms`，零 PG `zhparser` 插件依赖，且比 `ts_rank_cd` 更符合严格 BM25 |
| **BGE-Reranker 交叉重排** | **✅ 采用（在线 `/v1/rerank`）** | **渐进式披露的核心精排层**。直连配置的 `BAAI/bge-reranker-v2-m3` 端点（遵循红线：真实调用、出错即停、不做静默降级），将 `(query, tool_doc)` 联合注意力打分，精准区分相邻/易混工具 |
| **丢弃诊断（Drop Diagnostics）** | **✅ 采用** | 全程追踪粗排候选的 `dense_rank`、`bm25_rank`、`rrf_score`、`rerank_score`、`final_score` 及 `drop_reason`，写入日志与 `call_log`（不污染返回给大模型的上下文） |
| **MMR 最大边际相关性去重** | **⚠️ 高 $\lambda$ 轻度介入 + 可开关** | 工具检索中相邻工具往往是模型需要对比二选一或组合调用的目标（如 `web_search` 与 `knowledge_search`、`files_search` 与 `code_search`），低 $\lambda$ 会误杀正确工具。因此仅在 Rerank 过线后的候选池中以**高 $\lambda$（默认 `0.85`）**轻度抑制同质化，并做成配置开关支持 A/B 评测对比 |
| **Redis 检索缓存** | **✅ 采用（`mcp-redis`）** | 缓存热查询结果，Key 绑定租户、角色、归一化 query、过滤条件与索引版本，短 TTL（默认 60s） |

---

## 3. 混合检索流水线设计

```mermaid
flowchart LR
    IN["search_tools(task, entity, action, category?)"] --> CACHE["Redis 检索缓存<br/>key = tenant + roles + norm_q + cat + action + ver"]
    CACHE -->|Hit| OUT["返回精简 Schema (Top 5)"]
    CACHE -->|Miss| PREP["权限预过滤 + Query 归一化<br/>jieba + 驼峰/下划线切分 + 同义词扩展"]
    PREP --> D["Dense 召回<br/>pgvector (Top 20)"]
    PREP --> B["BM25 召回<br/>rank-bm25 (Top 20)"]
    D --> RRF["RRF 倒数排名融合<br/>合并去重 → Top 15"]
    B --> RRF
    RRF --> RERANK["BGE-Reranker 交叉重排<br/>online /v1/rerank"]
    RERANK --> FILTER["Rerank 阈值过滤 → action / category<br/>温和加权 + 可选轻度 MMR (λ=0.85)"]
    FILTER --> DIAG["丢弃诊断落日志<br/>+ 按 domain 分组精简 Schema / 空召回目录"]
    DIAG --> OUT
```

### Redis 检索缓存
- **缓存 Key**：`mcp:search:v1:{registry_version}:{sha256(tenant_id | sorted_roles | norm_task | norm_entity | action | category)}`
- **失效机制**：
  - TTL 默认 `60s`（可配）；
  - 工具同步/热更新或权限变更时递增 Redis 中的 `mcp:registry_version` 计数，实现毫秒级逻辑失效；
  - 严格直连 `mcp-redis`，连接失败按项目红线直接抛错，不静默降级。

### Query 归一化 + 权限预过滤 + 双路并行粗召回
1. **Query 归一化与分词**：
   - `dense_query`：以干净的自然语言 `f"{task} {entity}"` 为主体（不混入 `action:` 英文标签）；当传入 `category` 时仅作为温和主题线索并入语义检索（容忍中英文、单复数与近义词，不截断跨域召回）；
   - `lexical_tokens`：对 `task` + `entity`（以及可选 `category`）执行：
     - 英文按 `snake_case` 与 `camelCase` 切分并转小写；
     - 中文使用 `jieba.cut_for_search` 切词，过滤停用词与单字符标点；
     - 挂载轻量可配置同义词/中英映射表（`config/synonyms.yaml`，如 `日历/日程 ↔ calendar / event`、`知识库/文档 ↔ knowledge / document`、`代码库/拉取请求 ↔ code / pull_request`、`运维/日志 ↔ ops / logs`）做词元扩展。
2. **检索期权限预过滤（两路严格一致，仅保留安全边界）**：
   - 统一硬过滤约束仅包含：`s.is_enabled = TRUE`、`t.is_enabled = TRUE`、`t.roles && user_roles`、`(cardinality(t.tenant_ids) = 0 OR tenant_id = ANY(t.tenant_ids))`；
   - **移除 `t.domain = category` SQL 硬过滤**，确保粗召回池覆盖当前身份可见的全域高相关工具，避免模型盲填 `category` 时误杀跨域正确候选。
3. **双路粗召回（各取 Top 20）**：
   - **路 1（Dense 稠密召回）**：PostgreSQL `pgvector` + `SET LOCAL hnsw.iterative_scan = 'relaxed_order'`，返回 `tool_name`、`dense_score`、`embedding`（供后续可选 MMR 计算工具间相似度，避免二次查库）。
   - **路 2（BM25 稀疏召回）**：从内存缓存的工具语料快照中筛选当前身份可见工具子集（快照按 `registry_version` 自动刷新），使用 `rank_bm25.BM25Okapi` 在 `tool_name分词（高权重复写） + domain + description + param_names` 上打分，取 `score > 0` 的 Top 20。

### RRF 倒数排名融合
- 合并 Dense Top 20 与 BM25 Top 20，计算 RRF 分数：
  $$\text{RRF}(t) = \frac{w_{\text{dense}}}{k + \text{rank}_{\text{dense}}(t)} + \frac{w_{\text{bm25}}}{k + \text{rank}_{\text{bm25}}(t)}$$
  默认参数：$k = 60$，$w_{\text{dense}} = 1.0$，$w_{\text{bm25}} = 1.0$（均可通过 `mcp_servers.yaml` 调整）。
- 取 RRF 排名前 `rerank_candidates`（默认 **15**）个工具进入交叉重排；被 RRF 截断的候选记录 `drop_reason = "rrf_cutoff"`。

### BGE-Reranker 交叉重排 + 轻量加权 + 可选 MMR + 丢弃诊断
1. **Cross-Encoder 交叉重排**：
   - 新增独立模块 `gateway/reranker.py`，使用 `httpx.AsyncClient` 直连配置的在线 Rerank API（默认硅基流动 `https://api.siliconflow.cn/v1/rerank`，模型 `BAAI/bge-reranker-v2-m3`）；
   - 输入 `query = f"{task}（对象：{entity}）"`，文档列表为每个候选工具的精炼语义卡片：`"{tool_name} | 域:{domain} | 操作:{action} | {description} | 参数:{param_names}"`；
   - 获取每个候选的 `rerank_score`（范围 `[0, 1]`）。
2. **动态阈值过滤（先基于原始 `rerank_score` 过滤，替代脆弱的余弦 `0.60`）**：
   - **底线过滤**：剔除 `rerank_score < min_rerank_score`（默认 `0.25`，通过离线评测校准）的候选，标记 `drop_reason = "below_rerank_threshold"`；
   - **断崖过滤**：若存在多个候选，剔除 `< top1_rerank_score * relative_cutoff_ratio`（默认 `0.40`）的明显长尾噪音，标记 `drop_reason = "relative_drop_cutoff"`；
   - **关键约束**：阈值过滤必须基于**未加权的原始 `rerank_score`**，防止低相关或域外工具因 `category` / `action` 加权被强行抬过门槛。
3. **`action` 与 `category` 确定性温和加权（仅用于过线候选排序与 MMR）**：
   - **`action` 加权**：若请求传入 `read` / `write` / `delete` 且与 `tool.action` 一致，累加 `action_match_bonus`（初始值 `0.03`，可配置，经评测校准）；
   - **`category` 温和同域加权**：若 `normalized_category` 与 `tool.domain` 精确一致，累加 `category_match_bonus`（初始值 `0.03`，写入 `config/mcp_servers.yaml`，经评测网格校准）；
   - 合成排序分：`adjusted_score = min(1.0, rerank_score + action_bonus + category_bonus)`，仅用于排序与 MMR 选优；返回给调用方与监控指标的 `score` 保持原始相关性分值（诊断明细同时记录 `rerank_score`、`category_matched` 与 `adjusted_score`）；
   - **容错机制**：当语义差距明显时，Rerank 主分胜出，自动纠正 AI 猜偏（如查 `knowledge` 误传 `files` 时，返回结果仍同时包含 `knowledge` 与 `files` 组且高分目标排前，当轮直接调用无需重试）；当跨域易混工具语义接近或空召回后按 `available_domains` 精准重试时，`category_match_bonus` 作为可控平局打破器将目标域排前。
4. **可选轻度 MMR 去重（`enable_mmr: bool = True`, `mmr_lambda: float = 0.85`）**：
   - 仅在过线候选数大于 `default_top_k` 时执行；
   - 利用粗召回阶段已取回的工具 Dense 向量计算候选间余弦相似度：
     $$\text{MMR}(t) = \lambda \cdot \text{adjusted\_score}(t) - (1 - \lambda) \cdot \max_{s \in S} \text{sim}(e_t, e_s)$$
   - 依次贪心选出 `default_top_k`（默认 5）个工具；未被选中的过线候选标记 `drop_reason = "mmr_pruned"` 或 `"topk_cutoff"`。
5. **丢弃诊断结构（Drop Diagnostics）**：
   - 每个粗排候选生成一条结构化诊断记录：
     ```json
     {
       "tool_name": "code_search",
       "dense_rank": 2,
       "dense_score": 0.7421,
       "bm25_rank": 1,
       "bm25_score": 6.812,
       "rrf_score": 0.0325,
       "rerank_score": 0.9142,
       "action_matched": true,
       "category_matched": false,
       "adjusted_score": 0.9442,
       "selected": true,
       "drop_reason": null
     }
     ```
   - 诊断明细写入 `loguru` 调试日志与 `call_log.response_summary["diagnostics"]`，**不返回给大模型**，保证上下文极简。

### 渐进式披露输出
- 命中工具时：按 `domain` 分组返回 Top 5 工具的精简 Schema（沿用 `simplify_schema`），返回 `trace_id`、`empty_recall: false`、`total_matched`、`grouped_tools`；
- 空召回时：返回 `empty_recall: true` 与 `available_domains` 目录，引导模型调整 `category` 或描述重试。

---

## 4. 索引语料增强（借鉴 ScaleMCP）

同步优化 [scripts/seed_database.py](../scripts/seed_database.py) 与 [scripts/sync_mcp_server.py](../scripts/sync_mcp_server.py) 中的 `build_embedding_text`：
- 重点保留：`tool_name`（含下划线/驼峰分词）、`domain`、`description`、核心业务参数名列表（剔除网关注入字段与超长冗余参数描述，避免稀释主意图向量）；
- 不再把 `action: read` 强行硬塞入向量前缀，改由独立列 `t.action` 支撑重排加权与风控；
- 变更后通过 `--force` 重新生成 100 个 Mock 工具的向量入库。

---

## 5. 模拟用户召回评测与压测方案

基于现有 10 域 100 工具验证集（`data/mock_tools_eval.json` 的 208 条固定用例）并扩展多意图与 `category` 鲁棒性子集，升级/新增消融评测脚本，覆盖 7 类真实场景：

| 场景类别 | 用例示例 | 验证重点 |
|---|---|---|
| 1. 标准单意图查询 | “读取指定网页的正文内容” / “查询数据库表结构” | 基础 Recall@1 / Recall@5 |
| 2. 口语化/同义词表达 | “帮我看看明天下午有没有空开会” / “把这段录音转成文字” | Dense 语义召回 + 同义词扩展 |
| 3. 精确缩写/工具名碎片 | “查一下仓库最近的 PR diff 和 CI 工作流状态” / “对图片做 OCR” | BM25 词法精确召回 |
| 4. 易混能力与读写对抗对 | `web_search` vs `knowledge_search`、邮件草稿 vs 发送邮件、日程列表 vs 忙闲查询 | BGE-Reranker 交叉重排 + `action` 加权区分度 |
| 5. 多意图复合问题 | “先检索项目知识库方案，再把摘要写入本地 Markdown 文件” | 多工具召回覆盖率 + MMR 开关影响对比 |
| 6. 权限隔离与域外空召回 | 普通用户搜 `ops_service_restart` / 跨租户搜 `knowledge_private_search` / 搜域外“办理订单退款” | 检索期权限隔离 + 域外空召回 + `available_domains` 兜底 |
| 7. `category` 鲁棒性与混淆域纠偏 | 传正确域 / 拼错或中文域（`file`、`"文件"`）/ 误传相邻域（查 `knowledge` 传 `files`） | 去硬过滤防误杀 + `category_match_bonus` 校准（`0.00 / 0.02 / 0.03 / 0.05` 网格对比） |

### 输出指标与消融对比
脚本自动跑完 4 组主链路消融配置，并补充 `category` 4 组鲁棒性对照（不传 / 传正确域 / 传拼错或中文 / 传易混相邻域），输出 Markdown/终端对比表：
1. `Baseline`：纯 Dense 向量（旧版基线）
2. `Hybrid-RRF`：Dense + BM25 + RRF
3. `Hybrid-Rerank`：Dense + BM25 + RRF + BGE-Reranker + `action` / `category` 温和加权
4. `Hybrid-Rerank-MMR`：在上述基础上开启 MMR（$\lambda = 0.85$）

核心指标：**Recall@1、Recall@5、MRR、空召回误杀率、各阶段平均/P95 延迟（ms）、丢弃诊断明细（自动高亮未命中的 Bad Case 及丢弃原因）**。

---

## 6. 配置与代码改动清单（实施蓝图）

| 模块 / 文件 | 改动内容 |
|---|---|
| `config/settings.py` | 新增 `RERANK_API_KEY`、`RERANK_BASE_URL`、`RERANK_MODEL`（默认 `BAAI/bge-reranker-v2-m3`）、`RERANK_TIMEOUT_SEC` |
| `config/server_registry.py` & `config/mcp_servers.yaml` | 扩展 `GatewayPolicyConfig`：新增 `dense_top_k=20`、`bm25_top_k=20`、`rrf_k=60`、`rrf_top_n=15`、`min_rerank_score=0.25`、`relative_cutoff_ratio=0.40`、`action_match_bonus=0.03`、`category_match_bonus=0.03`、`enable_mmr=true`、`mmr_lambda=0.85`、`search_cache_ttl_sec=60` |
| `config/synonyms.yaml`（新建） | 轻量中英/业务同义词词表 |
| `gateway/reranker.py`（新建） | 封装在线 BGE-Reranker HTTP 客户端（真实调用、出错即停） |
| `gateway/retriever.py` | 重建 `ToolRetriever`：移除 `t.domain = category` 硬过滤，接入 Redis 缓存、BM25 内存快照索引、RRF 融合、Reranker、先阈值过滤再 `action`/`category` 温和加权、轻度 MMR 与丢弃诊断 |
| `gateway/app.py` & `gateway/service.py` & `agent/gateway_tools.py` | 对外移除 `top_k` 参数；更新 `category` 描述为“可选能力域/主题线索（仅辅助召回排序，不做硬过滤）”；`service.py` 注入 `redis_client` 与 `reranker_client`，并将 `diagnostics` 写入 `call_log` |
| `scripts/seed_database.py` & `scripts/sync_mcp_server.py` | 优化 `build_embedding_text`，同步后递增 Redis `registry_version` |
| `data/mock_tools_eval.json` & `scripts/evaluate_mock_retrieval.py`（扩展 / 新增消融入口） | 基于现有 208 条 10 域评测集，扩展 4 组主链路消融 + `category` 鲁棒性/加权网格对比评测 |
| `tests/test_gateway_mcp.py` | 适配 `top_k` 移除，新增混合召回、Reranker 精排、`category` 拼写偏差/错域纠偏、丢弃诊断与缓存命中测试 |

---

## 7. 实施前待确认项

1. **Rerank 端点配置**：确认 `.env` 中使用硅基流动的 `/v1/rerank`（复用现有 `EMBEDDING_API_KEY` 或单独配 `RERANK_API_KEY`）？
2. **`action` 与 `category` 入参**：确认按本方案保留两者的入参签名、取消 `category` SQL 硬过滤，均改为**阈值过滤后的确定性温和加权**，并通过评测集网格扫描校准 `action_match_bonus` / `category_match_bonus`？
3. **评测执行范围**：方案确认后，是否直接按第 6 节清单分步实现代码并基于 `data/mock_tools_eval.json` 跑通消融与 `category` 鲁棒性对比？
