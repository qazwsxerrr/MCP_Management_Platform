# 在线端到端评测与快照回放指南

本目录核心评测入口为 `scripts/evaluate_mock_retrieval.py`，采用**两阶段评测流程**：
1. **首次在线评测（`--mode online`，默认）**：真实调用上层 LLM（Agent）与网关完成端到端测试，并自动将真实 LLM 生成的 `search_tools` 入参冻结为快照；
2. **后续快速回放（`--mode replay`）**：复用冻结的真实 `search_tools` 入参快照，跳过上层 LLM，直接调用真实检索链路（Embedding + PG 向量 + BM25 + BGE-Reranker），用于快速调参回归。

---

## 一、前置准备（仅 `--mode online` 需要启动网关与 Mock 服务）

在项目根目录 `D:\ai_code\MCP_Management_Platform` 下分别启动两个终端：

```powershell
# 终端 1：启动 100 工具 Mock MCP 舰队（8002 端口）
.venv\Scripts\python.exe -m mock_fleet.mock_mcp_server
```

```powershell
# 终端 2：启动无状态 MCP 网关（8000 端口）
.venv\Scripts\python.exe -m gateway.app
```

> 若修改了网关代码或 `config/mcp_servers.yaml`，重启终端 2 即可生效。

---

## 二、阶段 1：首次真实 LLM 端到端评测（`--mode online`）

通过 `--concurrency` 设置并发数（`online` 默认 `2`，建议根据模型服务端并发限流设为 `4`~`8`）：

```powershell
# 全量 211 条，4 并发运行（自动保存快照至 .cache/search_inputs_snapshot.json）
.venv\Scripts\python.exe scripts\evaluate_mock_retrieval.py --concurrency 4
```

常用变体：

```powershell
# 指定快照路径保存（避免覆盖历史快照）
.venv\Scripts\python.exe scripts\evaluate_mock_retrieval.py --concurrency 4 --snapshot-path .cache\qwen38_v2_snapshot.json

# 小批量抽样快速验证（不覆盖默认快照）
.venv\Scripts\python.exe scripts\evaluate_mock_retrieval.py --limit 20 --concurrency 4 --no-save-snapshot

# 仅跑指定类型（positive / out_of_scope / permission / tenant）
.venv\Scripts\python.exe scripts\evaluate_mock_retrieval.py --kinds positive --concurrency 4
```

**输出产物**：
- 端到端评测报告：`.cache/llm_e2e_eval.json`（含 Recall@1/5、MRR、call_accuracy、TTFT、总耗时、Token、网关分段耗时）
- 冻结入参快照：`.cache/search_inputs_snapshot.json`（含每条 case 真实 LLM 生成的 `task`/`entity`/`action`/`category`）

---

## 三、阶段 2：复用快照快速回放与调参测试（`--mode replay`）

`replay` 模式直接读取冻结快照调用真实 `ToolRetriever`（不消耗上层 LLM Token，全量约 15~25 秒，无需重启网关）：

```powershell
# 按当前 config/mcp_servers.yaml 默认配置回放（默认并发 4，可调高至 6~8）
.venv\Scripts\python.exe scripts\evaluate_mock_retrieval.py --mode replay --concurrency 6
```

通过 `--policy-json` 临时覆盖 `GatewayPolicyConfig` 中的任意检索参数（PowerShell 中注意转义双引号）：

```powershell
# 测试收紧 rrf_top_n、调整 relative_cutoff_ratio 与校准 min_rerank_score（当前默认基线为 0.10）
.venv\Scripts\python.exe scripts\evaluate_mock_retrieval.py --mode replay --concurrency 6 --policy-json '{\"min_rerank_score\": 0.10, \"rrf_top_n\": 10, \"relative_cutoff_ratio\": 0.15}'

# 测试关闭加权（纯 BGE-Reranker 原始分）
.venv\Scripts\python.exe scripts\evaluate_mock_retrieval.py --mode replay --concurrency 6 --policy-json '{\"action_match_bonus\": 0.0, \"category_match_bonus\": 0.0}'

# 使用指定历史快照回放并单独输出报告
.venv\Scripts\python.exe scripts\evaluate_mock_retrieval.py --mode replay --snapshot-path .cache\new_prompt_search_inputs_snapshot.json --output .cache\replay_exp1.json
```

**输出产物**：
- 回放评测报告：`.cache/llm_replay_eval.json`（可通过 `--output` 自定义路径）

---

## 四、CLI 参数速查

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--mode` | `online` | `online`（真实 LLM 评测 + 保存快照）或 `replay`（复用快照回放检索） |
| `--concurrency` | `online: 2` / `replay: 4` | 并发请求数；提高并发可显著缩短总耗时（注意不要超过模型端点限流） |
| `--limit` | 全量 | 抽样条数（按权限/域外/正例比例抽样） |
| `--kinds` | 全部 | 逗号分隔过滤用例类型：`positive,out_of_scope,permission,tenant` |
| `--snapshot-path` | `.cache/search_inputs_snapshot.json` | `online` 保存路径 / `replay` 读取路径 |
| `--no-save-snapshot` | `False` | `online` 模式下不覆盖写入快照 |
| `--policy-json` | `None` | `[replay]` 临时覆盖检索策略参数的 JSON 字符串 |
| `--gateway-url` | 读取 `.env` 配置 | `[online]` 指定网关 Streamable HTTP 地址 |
| `--output` | `.cache/llm_e2e_eval.json` 或 `llm_replay_eval.json` | 自定义评测报告 JSON 输出路径 |

---

## 五、当前校准后的检索参数基线（`config/mcp_servers.yaml`）

基于 3.7 正向描述重写与抽象化 `search_tools` 提示词后的 211 条真实快照（`.cache/new_prompt_search_inputs_snapshot.json`）校准：
- `min_rerank_score: 0.10`（正例 P05 为 `0.5323`，域外最高干扰分为 `0.0375`；`0.04 ~ 0.15` 平台期稳定达成 Recall@5 `99.0%` + 域外拦截 `9/9`）
- `relative_cutoff_ratio: 0.15`、`action_match_bonus: 0.25`、`category_match_bonus: 0.25`
- 各阶段窗口：`dense_top_k: 20`、`bm25_top_k: 20`、`rrf_top_n: 10`、`default_top_k: 5`（100% RRF 粗排召回拐点，平均返回约 `2.42` 个工具）

---

## 六、相关脚本

- `scripts/generate_mock_tools.py`：生成 100 工具定义（含正向描述、边界 `constraints`、实体标签）与 211 条评测集（`data/mock_tools_data.json`、`data/mock_tools_eval.json`）
- `scripts/seed_database.py`：初始化 PostgreSQL 表结构与索引，按 `content_hash` 增量计算向量并同步策略
- `scripts/sync_mcp_server.py`：拉取下游 MCP `tools/list`（已启用 `CacheConfig(share_public=False)`），统一执行质检、离线描述重写/分类与安全默认门禁（`cache_scope='private'`、`cacheable=false`、影子隔离）后增量入库
