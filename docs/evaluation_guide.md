# 检索评测、首次基线采集与发布门禁指南

平台评测核心实现位于控制面 [backend/control/evaluation/retrieval.py](../backend/control/evaluation/retrieval.py) 与 [backend/control/evaluation/gate.py](../backend/control/evaluation/gate.py)，日常评测与基线生成统一通过 **Web 工作台「发布治理」页**（调用控制面 API 与后台 SSE 任务）发起，不再维护独立业务评测 CLI。

---

## 一、两种评测方式

1. **Online 在线评测（`run_evaluation()`）** 是原有的独立 Agent 端到端评测函数，工作台生成基线与发布门禁均不调用它。
2. **Replay 回放评测（`run_replay_evaluation()` / `run_release_gate()`）**：复用已保存的真实 `search_tools` 入参快照，关闭检索缓存（`use_cache=False`），直接对正式版本或候选快照调用真实 `ToolRetriever`（Embedding + PG 向量 + BM25 + Cross-Encoder Rerank），用于正式基线计算与候选发布门禁对比。

---

## 二、通过工作台生成正式基线

在 Web 工作台进入「发布治理」页点击 **「生成基线」**（对应控制面接口 `GET /api/eval/baselines` 与 `POST /api/eval/baselines/refresh`）：

1. 优先读取当前版本在 PostgreSQL 绑定的累计题集。首次建基线时读取默认题集 `mock_fleet/fixtures/mock_tools_eval.json`，按题目 ID 和问题文本匹配已有快照。
2. 仅对缺失入参且未命中缓存的题目调用 `capture_missing_search_inputs_via_llm()`。每题仅向真实模型提供系统提示、问题和 `search_tools` 定义，取首个工具调用的参数，不执行 Agent 循环。
3. 全量 Replay 完成后，将题集、入参和结果写入 `release_eval_run`，并绑定到 `published_index_version`。采集失败或必要入参缺失时终止，不覆盖已有基线。

---

## 三、候选版本发布前门禁

1. 下游同步或描述覆盖生成候选快照后，在「发布治理」页第 4 步点击 **「开始评测」**（`POST /api/governance/gate`）。
2. 后端合并当前正式基线的历史题集与本批新增冷启动题集；对缺失真实入参的新增题，自动调用真实 LLM 按 `search_tools` 工具定义补采并缓存至 `.cache/extra_search_inputs_cache.json`。
3. 门禁统一按全量 Replay 口径判定：
   - **Recall@5**：候选 ≥ 正式基线
   - **MRR**：基线 MRR − 候选 MRR ≤ `0.02`（绝对降幅）
   - **权限与租户零泄漏**：`access_leaks == 0` 且必须实际执行权限隔离用例
   - **冷启动覆盖**：每个新增启用工具至少包含 `2` 条实际参与评测的正例用例
4. 未通过门禁或使用抽样/临时调参的结果不可用于正式发布；后端发布接口会强制复核批次与合格评测记录。

---

## 四、当前校准后的检索参数基线（`config/mcp_servers.yaml`）

基于 3.7 正向描述重写与抽象化 `search_tools` 提示词后的 211 条真实快照校准：
- `min_rerank_score: 0.10`（正例 P05 为 `0.5323`，域外最高干扰分为 `0.0375`；`0.04 ~ 0.15` 平台期稳定达成 Recall@5 `99.0%` + 域外拦截 `9/9`）
- `relative_cutoff_ratio: 0.15`、`action_match_bonus: 0.25`、`category_match_bonus: 0.25`
- 各阶段窗口：`dense_top_k: 20`、`bm25_top_k: 20`、`rrf_top_n: 10`、`default_top_k: 5`

---

## 五、相关开发与初始化模块

- `mock_fleet/generator.py`：生成 100 工具定义与 211 条评测集（`mock_fleet/fixtures/mock_tools_data.json`、`mock_fleet/fixtures/mock_tools_eval.json`）
- `backend/cli/seed.py`：显式初始化 PostgreSQL 表结构、本地开发 JWT 密钥对、种子服务与默认角色策略（`--keys-only` 仅准备开发密钥）
- `backend/cli/dev.py`：本机 Windows 开发环境独立启动控制面（委托官方 `langgraph dev`）
- `backend/control/evaluation/retrieval.py` 与 `backend/control/evaluation/gate.py` 提供真实入参采集、基线回放和发布门禁。
