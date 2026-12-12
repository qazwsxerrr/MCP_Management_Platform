# 阶段 2：前端工作台 `web_ui/` —— MCP 导入治理台与运维页面

> **阶段定位**：前端治理与运维工作区实施方案（新增 `web_ui/`，直连阶段 1 的 `web_api` `127.0.0.1:8005`）  
> **核心目标**：搭建可视化治理前端，完整落地「MCP 导入治理」（新导入与修改重纳入 ①→⑤ 全流程、实时过程日志、逐工具 LLM 输入/输出与 Diff 审阅、冷启动测试题在线确认、发布前评测与驳回调优闭环）以及「服务与工具」「版本记录」「运行日志」页面；严禁在前端复制业务逻辑或构造假日志。

---

## 1. UI 参考图与界面规范

### 1.1 参考图

![MCP 导入治理与发布前评测参考图](../plan/MCP%20shadow%20evaluation%20gate.png)

### 1.2 参考图 vs 实际落地差异（强制去噪与对齐阶段 1）

按参考图的视觉层级、留白与信息密度实现（不死搬硬套），并严格落实以下精简与契约对齐要求：

| 项 | 参考图 / 旧设想 | 阶段 2 实际落地规范 |
|---|---|---|
| **单租户去噪** | 左下角显示 `t_demo`、日志写「权限与租户用例通过」 | **彻底移除租户 `t_demo`**：侧栏左下角、顶栏、表单、测试题展示与日志文案均不出现租户字段 |
| **工程黑话改人话** | `影子评测门禁`、`原子放行`、`导入版本 → 构建索引 → 准备评测集 → 影子评测 → 原子放行` | 统一直白命名：**「发布前评测」**、**「发布上线」**、**「回滚版本」**；5 步流程条固定为 **`拉取工具 → 描述整理 → 待发预入库 → 发布前评测 → 发布上线`** |
| **去掉刻意自我说明文案** | 展示型/吹嘘型副标题 | 不放置刻意宣传/解释改动的副标题，仅保留真实操作按钮、状态徽章与数据 |
| **审批字段对齐阶段 1** | 旧方案按 `action`（`read/write/delete`）筛选与展示 | **彻底移除 `action` 列与筛选器**，统一展示、筛选与快通道开关 **`require_approval`（是否需人工审批）**；离线 LLM 审阅输出不再包含 `action`；变更原因对应 `require_approval_changed` |
| **去掉无后端支撑的装饰控件** | 左上角「开发工作区」下拉、左下角 `suhex` 账号框、顶栏笔误 `候线` | **全部移除装饰性假控件**，不展示虚假工作区/账号切换，顶栏统一使用 `候选` |

### 1.3 左侧 5 栏导航框架

- 顶部平台名：`MCP 管理平台` + 当前系统健康/版本状态指示（对接 `GET /api/system/status`）
- 导航项：
  1. **MCP 导入治理**（阶段 2 核心主页面）
  2. **对话测试台**（阶段 2 仅预留导航入口，阶段 3 落地）
  3. **服务与工具**（阶段 2 落地）
  4. **版本记录**（阶段 2 落地）
  5. **运行日志**（阶段 2 落地）

---

## 2. 前端技术栈与目录规划

- **技术栈**：`React + Vite + TypeScript + Tailwind CSS`（开发端口 `:5173`，`web_api/app.py` 已放行 `localhost:5173` / `127.0.0.1:5173` CORS）；成熟包优先，选用 `shadcn/ui`（Radix 原语）+ `lucide-react` 图标、`@tanstack/react-query` 数据请求与缓存、浏览器原生 `EventSource`（支持 `Last-Event-ID`）、`diff`（描述 Diff 对比），不手写复杂基础组件。
- **目录结构**：

```text
d:\ai_code\MCP_Management_Platform\web_ui\
├── package.json
├── vite.config.ts               # 开发端口 5173，双代理 /api -> :8005、/lg-api -> :2024（去前缀）
├── tsconfig.json
├── index.html
└── src/
    ├── main.tsx
    ├── App.tsx                  # 左侧 5 栏主壳 + 路由
    ├── api/
    │   ├── client.ts            # web_api 统一请求与真实错误透传（error_type / message）
    │   ├── governance.ts        # 治理台、服务/工具、快照、评测集/基线、日志接口与类型定义
    │   └── sse.ts               # Job SSE 订阅封装（支持 Last-Event-ID 断线重放）
    ├── components/              # 共享展示组件（状态徽章、JSON/文本 Diff 视图、步骤条、抽屉）
    └── pages/
        ├── Governance/          # MCP 导入治理（步骤 ①~⑤ 主流程、LLM 审阅抽屉、测试题编辑器、发布前评测看板）
        ├── Tools/               # 服务与工具（服务注册表、工具多维筛选、详情抽屉、快通道启停）
        ├── Snapshots/           # 版本记录（快照列表、变更统计、一键回滚版本）
        ├── Logs/                # 运行日志（治理任务历史 + PG call_log 查询）
        └── Chat/                # 阶段 3 占位页
```

---

## 3. 页面功能与 `web_api` 契约明细

### 3.1 页面 1：MCP 导入治理（覆盖新导入与已有修改重纳入）

#### ① 服务选择 / 新服务注册区
- **接口**：`GET /api/servers`、`PUT /api/servers/{server_name}`
- **展示与操作**：
  - 展示已注册服务列表（`server_name`、`display_name`、`url`、`transport`、`source_type: first_party / third_party`、`is_enabled`）与全局版本指针（`active_index_version`、`registry_version`、`perm_version`）；
  - 弹窗/表单新增或编辑下游 MCP 服务（校验后写入 `config/mcp_servers.yaml` 并同步 PG）；
  - 同步参数配置：目标角色 `roles`（如 `common,admin`）、是否启用 `disable_missing`、是否强制重算 `force`、自定义评测集名 `eval_set_name`。

#### ② 步骤 ① 拉取工具与变更检查 + 实时日志
- **接口**：`POST /api/governance/sync`（`202` 返回 `job_id`，同服务并发返回 `409 Conflict`）→ `GET /api/jobs/{job_id}/events`（SSE，支持 `Last-Event-ID` 刷新/断线重放）→ `GET /api/jobs/{job_id}`
- **必显明细**：
  - 监听 `step_start`、`downstream_fetched`：展示下游 URL、`list_changed_supported` 能力探测结果、`remote_total` 与 `fetch_ms`；
  - 逐工具列表展示双 Hash 缓存命中与变更判定：
    - 跳过工具：标出 `skip_reason`（`unchanged_live_dual_hash` / `unchanged_isolated_staging` / `manual_disabled_preserved`，0 LLM / 0 Embedding）；
    - 变更工具：标出 `status_badge`（`added` / `updated` / `disabled_manual` / `disabled_missing`）、`schema_bumped`（`schema_version` 递增标识）与 `change_reasons`（含 `effective_description_changed`、`schema_version_bumped`、`category_changed`、`require_approval_changed` 等）。

#### ③ 步骤 ② 描述整理（逐工具 LLM 治理审阅抽屉 + 冷启动测试题在线编辑）
- **实时流事件**：监听 `tool_llm_start`（实时指示当前正在处理的工具与模式）与 `tool_processed`（边跑边渲染单工具审阅卡片）。
- **「LLM 治理审阅抽屉/卡片」必显字段（直接映射 `tool_details[]`）**：
  - **静态质检与模式**：命中缺陷标签 `quality_issues`（如 `non_chinese_description`、`contrastive_or_negative_clause`、`missing_param_description`、`possible_missing_enum`）与 `governance_mode`（重写 + 分类 / 保原描述仅分类 / 复用旧重写缓存 / 第一方协议直读）；
  - **大模型调用全过程 `llm_trace`**：主模型 vs 实际模型 `model_used`、是否显式切备模型 `used_fallback` 及真实 `fallback_reason`、单工具耗时 `latency_ms`；支持折叠展开查看完整 `input`（`system_prompt` + `user_prompt`）与完整结构化 `output`；
  - **描述 Diff 与约束**：对照展示 `raw_description`、`description`（LLM 纯正向重写）、`effective_description` 与剥离出的 `constraints` 列表；
  - **元数据与参数补丁**：展示核定 `category`、`require_approval` 审批标记、`applied_param_patches` 补齐的参数说明与枚举值；
  - **安全规范化确认 `security_normalization`**：剥离的网关保留字段 `stripped_reserved_fields`、`cache_scope=private`、`cacheable=false`、`isolated_registry_enabled=false`。
- **冷启动候选测试题在线编辑器**：
  - **接口**：`GET /api/eval/sets`、`GET /api/eval/sets/{name}`、`PUT /api/eval/sets/{name}`、`GET /api/eval/sets/{name}/download`
  - 汇总展示 LLM 自动生成的候选测试题（2~3 条/工具），支持按工具筛选、勾选保留/剔除、在线修改 `query` / `roles` / `expected_tools`、手工新增条目；
  - 一键保存至 `.cache/eval_sets/{name}.json`（与 CLI `--extra-eval` 100% 兼容）并支持导出下载 JSON。

#### ④ 步骤 ③ 待发预入库（隔离态确认）
- **实时流事件**：监听 `embedding_start`、`embedding_done`、`snapshot_staged`。
- **必显明细**：
  - 增量向量化条数 `synced_embedded`、向量复用条数 `reused_embeddings`、跳过条数 `unchanged_skipped`、`embedding_model` 与 `embed_ms`、新生成的待发版本号 `candidate_version`；
  - 显式展示 `isolation_check` 隔离确认：新工具在 `tool_registry` 处于 `is_enabled=FALSE`、线上 `active_index_version` 未变、线上检索缓存未受污染。

#### ⑤ 步骤 ④ 发布前评测（评测结果看板 + 驳回行内调优闭环）
- **接口**：
  - 基线：`GET /api/eval/baselines`、`POST /api/eval/baselines/refresh`（一键对当前线上版生成/刷新基线，走 Job + SSE）
  - 评测：`POST /api/governance/gate`（传 `candidate_version`、`baseline_path`、`extra_eval_set_name`、`min_cases_per_new_tool`、`max_mrr_drop`）→ `GET /api/jobs/{job_id}/events`
  - 调优：`POST /api/governance/override`（设置/清除单工具 `description_override` 重算单工具向量生成新待发版本）
- **右侧评测过程日志（SSE 实时渲染）**：
  - `gate_cold_start_check`（冷启动正例覆盖校验）
  - `eval_cache_check`（旁路入参缓存 `.cache/extra_search_inputs_cache.json` 命中条数与明细）
  - `eval_llm_capture_done`（新/改用例调用真实 LLM 采集 `search_tools` 入参的逐条明细，可点开查看 `capture_llm_trace`）
  - `eval_replay_start` / `eval_replay_progress`（合并全量工具在待发版本上跑回放测试的进度条，明确标注 `缓存 关闭 / use_cache=false`）
  - `gate_decision` / `job_complete` / `job_error`
- **主看板（对齐参考图布局，界面文案全部用直白命名）**：
  - **顶部结果横幅**：醒目 **`通过 (PASS)` / `未通过 (BLOCK)`** 徽章、具体原因列表与当前线上运行版本号；
  - **4 张核心指标卡**：`Recall@5`（基线 → 候选）、`MRR`（基线、候选、降幅与 ≤ 2% 门槛）、`权限泄漏`（必须为 `0`）、`冷启动覆盖`（已覆盖新增工具数 / 总新增工具数）；
  - **退化 / 未命中 / 全部用例 Tab 表**：
    - 展示用例、目标工具、排名变化（如 `1 → 4`）、原因；
    - 行内点击「编辑」直接展开 **「覆盖描述」** 输入框，点击「保存并重建」调用 `POST /api/governance/override` 仅重算该单工具向量生成新待发版本 `candidate_version`，顶部「重跑评测」/底部「保存调优并重新评测」一键复测；
  - **参考指标区（明确标注「仅参考、不阻断」）**：新工具自身 `Recall@5` / `MRR` 与未命中明细入口、域外拦截率 `out_of_scope_empty_rate`。

#### ⑥ 步骤 ⑤ 发布上线
- **接口**：`POST /api/governance/promote`（传 `target_version`、`keep_recent_versions`）
- **交互与回显**：发布前评测通过后开放「发布上线」按钮（未通过态置灰不可点）；发布后完整回显同步 `tool_registry` 条数、新启用工具清单 `newly_enabled_tools`、自动写入 `policy` 条数、`previous_version -> active_index_version` 切换及 `registry_version` / `perm_version` 递增。

---

### 3.2 运维页面（页面 2 ~ 页面 4）

1. **页面 2：服务与工具**
   - 对接 `GET /api/servers`、`PUT /api/servers/{server_name}`、`GET /api/tools`、`GET /api/tools/{tool_name}`、`POST /api/tools/{tool_name}/toggle`、`POST /api/tools/{tool_name}/approval`；
   - 支持按 `server_name`、`category`、`require_approval`（全部 / 需审批 / 免批）、`is_enabled`、关键词 `search` 与 `index_version`（线上表 vs 历史快照）组合筛选；
   - 工具详情抽屉展示：`effective_description`、`description`、`raw_description`、`description_override`、`schema_version`、`input_schema`、`constraints`、`roles`、`require_approval`、`cache_scope`/`cacheable`/`cache_ttl_sec`；
   - 行内与详情抽屉提供两个快通道开关：启停开关（`/api/tools/{tool_name}/toggle`）与人工审批开关（`/api/tools/{tool_name}/approval`，修改 `require_approval` 后立即生效，下一轮对话同步反映到网关 `gateway://tools/approval`）。
2. **页面 3：版本记录**
   - 对接 `GET /api/snapshots`、`POST /api/governance/rollback`；
   - 展示所有快照版本的时间、状态标签（`线上运行中` / `上一版本` / `候选快照`）、工具总数/启用数、新增/更新/禁用统计与涉及服务；
   - 提供「回滚版本」按钮（支持一键回滚到上一版本或指定历史快照）。
3. **页面 4：运行日志**
   - **治理任务 Tab**：对接 `GET /api/jobs`、`GET /api/jobs/{job_id}`，展示近期同步、发布前评测与基线刷新任务的耗时、状态与结果详情；
   - **网关调用日志 Tab**：对接 `GET /api/logs/calls`，支持按 `stage`（`search` / `describe` / `call`）、`tool_name`、`status`、`trace_id` 筛选查看 PG `call_log` 记录。

---

## 4. 阶段 2 真实端到端验收标准

1. **启动真实环境**：
   - Mock 舰队（`:8002`）+ 真实第三方演示 MCP（使用 [mock_tools_additional_20.json](./mock_tools_additional_20.json) 起 `:8003` 服务）+ 无状态网关（`:8000`）+ `web_api`（`:8005`）+ `web_ui`（`:5173`）。
2. **页面全流程实测通过**：
   - 注册 `:8003` 服务并落盘 `config/mcp_servers.yaml` 与 PG；
   - 跑通步骤 ①②③：确认 SSE 过程日志实时推送、页面刷新不丢事件、LLM 治理审阅抽屉完整展示质检标签/模型轨迹/输入输出/描述 Diff/安全规范化；
   - 在线修改、保存并导出冷启动测试题；
   - 跑通步骤 ④：确认旁路缓存命中与真实 LLM 入参采集明细、门禁看板 3 条硬门槛与参考指标区清晰分离；
   - 执行一次「覆盖描述」调优生成新待发版本并重跑评测；
   - 跑通步骤 ⑤「发布上线」，在「服务与工具」页验证新工具可见、可按 `require_approval` 筛选、快通道启停与人工审批开关即时生效；
   - 修改下游工具重新同步，验证未变更工具 0 LLM / 0 Embedding 跳过与 Schema 变更触发 `schema_version` 递增；
   - 在「版本记录」一键「回滚版本」恢复原线上版。
