import { apiRequest } from "./client";

// ==================== System & Servers ====================

export interface SystemStatus {
  status: "ok" | "degraded";
  active_index_version: string | null;
  prev_index_version: string | null;
  registry_version: string | null;
  perm_version: string | null;
  dependencies: {
    postgres: boolean;
    redis: boolean;
    gateway: boolean;
  };
  errors: Record<string, string>;
  models: {
    llm_model: string;
    fallback_llm_model: string | null;
    embedding_model: string;
    rerank_model: string;
  };
  snapshot_ready: boolean;
  snapshot_path: string;
  gateway_mcp_url: string;
}

export interface MCPServer {
  server_name: string;
  display_name: string;
  transport: "streamable-http" | "sse";
  url: string;
  is_enabled: boolean;
  timeout_sec: number;
  description: string;
}

export interface ServersResponse {
  count: number;
  active_index_version: string;
  registry_version: string;
  perm_version: string;
  servers: MCPServer[];
}

export interface ServerUpsertPayload {
  display_name: string;
  transport: "streamable-http" | "sse";
  url: string;
  is_enabled: boolean;
  timeout_sec: number;
  description: string;
}

// ==================== Tools ====================

export interface ToolSummary {
  tool_name: string;
  server_name: string;
  category: string;
  require_approval: boolean;
  description: string;
  description_override: string | null;
  effective_description: string;
  raw_description: string | null;
  schema_version: string;
  is_enabled: boolean;
  roles: string[];
  change_type: string | null;
  cache_scope: string;
  cacheable: boolean;
  cache_ttl_sec: number;
  updated_at: string | null;
}

export interface ToolDetail extends ToolSummary {
  index_version: string | null;
  raw_schema_hash: string | null;
  input_schema: Record<string, unknown>;
  schema_hash: string | null;
  examples: unknown[];
  constraints: string[];
  cache_entity_type: string | null;
  cache_entity_arg: string | null;
  embedding_model: string | null;
  content_hash: string | null;
}

export interface ToolsListResponse {
  index_version: string | null;
  count: number;
  tools: ToolSummary[];
}

export interface ToggleToolResponse {
  tool_name: string;
  is_enabled: boolean;
  active_index_version: string;
  registry_version: string;
}

export interface SetToolApprovalResponse {
  tool_name: string;
  require_approval: boolean;
  active_index_version: string;
  registry_version: string;
}

// ==================== Snapshots ====================

export interface SnapshotItem {
  index_version: string;
  created_at: string | null;
  total_tools: number;
  enabled_tools: number;
  added_count: number;
  updated_count: number;
  disabled_count: number;
  servers: string[];
  is_active: boolean;
  is_previous: boolean;
}

export interface SnapshotsResponse {
  active_index_version: string;
  prev_index_version: string | null;
  count: number;
  snapshots: SnapshotItem[];
}

// ==================== Eval Sets & Baselines ====================

export interface EvalCaseItem {
  id: string;
  kind: "positive" | "out_of_scope" | "permission" | "tenant";
  query: string;
  roles: string[];
  expected_tools: string[];
  forbidden_tools?: string[];
  expected_empty?: boolean;
}

export interface EvalSetMeta {
  name: string;
  path: string;
  server_name: string | null;
  candidate_version: string | null;
  case_count: number;
  updated_at: string;
}

export interface EvalSetDetail {
  name: string;
  path: string;
  server_name: string | null;
  candidate_version: string | null;
  note: string;
  generated_at?: string | null;
  cases: EvalCaseItem[];
}

export interface EvalSummaryMetrics {
  cases?: number;
  kinds?: Record<string, number>;
  recall_at_1?: number | null;
  recall_at_k?: number | null;
  mrr?: number | null;
  positive_empty_rate?: number | null;
  out_of_scope_empty_rate?: number | null;
  access_leaks?: number;
  total_avg_ms?: number | null;
  total_p95_ms?: number | null;
  [key: string]: unknown;
}

export interface BaselineItem {
  name: string;
  path: string;
  mode: string;
  index_version: string | null;
  updated_at: string;
  summary: EvalSummaryMetrics;
}

export interface BaselinesResponse {
  active_index_version: string;
  snapshot_ready: boolean;
  count: number;
  baselines: BaselineItem[];
}

// ==================== Governance Jobs & Results ====================

export type JobType = "sync" | "gate" | "baseline_refresh";
export type JobStatus = "running" | "completed" | "failed";

export interface JobSummary<TResult = Record<string, unknown>> {
  job_id: string;
  job_type: JobType;
  target: string;
  status: JobStatus;
  started_at: string;
  finished_at: string | null;
  error: { error_type: string; message: string } | null;
  events_count: number;
  events_url: string;
  result?: TResult | null;
}

export interface LlmTrace {
  primary_model: string;
  model_used: string;
  used_fallback: boolean;
  fallback_reason: string | null;
  latency_ms: number;
  input: {
    system_prompt?: string;
    user_prompt?: string;
    user_query?: string;
  };
  output: Record<string, unknown>;
}

export interface SyncToolDetail {
  tool_name: string;
  server_name: string;
  change_type: "added" | "updated" | "unchanged" | "disabled";
  status_badge: "added" | "updated" | "unchanged" | "disabled_manual" | "disabled_missing";
  change_reasons: string[];
  skip_reason?: string | null;
  embedding_action?: "embedded" | "reused" | "skipped";
  schema_version?: string;
  schema_bumped?: boolean;
  target_roles?: string[];
  governance_mode: string;
  quality_issues?: string[];
  llm_triggered?: boolean;
  llm_trace?: LlmTrace | null;
  raw_description?: string;
  description: string;
  description_override?: string | null;
  effective_description?: string;
  constraints?: string[];
  category: string;
  require_approval: boolean;
  applied_param_patches?: Record<string, { description?: string; enum?: string[] }>;
  security_normalization?: {
    stripped_reserved_fields: string[];
    cache_scope: string;
    cacheable: boolean;
    cache_ttl_sec: number;
    isolated_registry_enabled: boolean;
  };
  candidate_eval_cases?: EvalCaseItem[];
}

export interface IsolationCheck {
  candidate_version: string | null;
  active_index_version_unchanged: string;
  isolated_new_tools_count: number;
  isolated_new_tools_enabled_in_registry: boolean;
  live_registry_untouched: boolean;
  live_search_cache_untouched: boolean;
}

export interface SyncJobResult {
  server_name: string;
  list_changed_supported: boolean;
  active_index_version: string;
  candidate_version: string | null;
  remote_total: number;
  fetch_ms: number;
  rewritten_offline: number;
  classified_offline: number;
  synced_embedded: number;
  reused_embeddings: number;
  unchanged_skipped: number;
  embedding_model: string;
  embed_ms: number;
  added_tools: string[];
  updated_tools: string[];
  disabled_missing: number;
  disabled_missing_tools: string[];
  schema_bumped_tools: string[];
  generated_eval_cases: EvalCaseItem[];
  exported_eval_path: string | null;
  eval_set_name: string | null;
  isolation_check: IsolationCheck;
  tool_details: SyncToolDetail[];
}

export interface RegressedCase {
  id: string;
  kind: string;
  expected_tools: string[];
  baseline_rank: number | null;
  candidate_rank: number | null;
  baseline_recalled: string[];
  candidate_recalled: string[];
  leaked_tools: string[];
}

export interface EvalCaseResult {
  id: string;
  kind: string;
  query: string;
  trace_id: string;
  error: string | null;
  search_calls: Array<Record<string, unknown>>;
  recalled_tools: string[];
  called_tools: string[];
  expected_tools: string[];
  rank: number | null;
  hit: boolean;
  reciprocal_rank: number;
  empty_recall: boolean;
  leaked_tools: string[];
  total_ms: number;
}

export interface GateDecision {
  decision: "PASS" | "BLOCK";
  passed: boolean;
  reasons: string[];
  missing_cold_start_tools: Record<string, number>;
  new_tool_summary: {
    cases: number;
    recall_at_k: number | null;
    mrr: number | null;
    failed_cases: Array<{
      id: string;
      expected_tools: string[];
      recalled_tools: string[];
      search_calls: Array<Record<string, unknown>>;
    }>;
  };
  regressed_cases: RegressedCase[];
  deltas: {
    recall_at_k: number | null;
    mrr: number | null;
    access_leaks: number;
  };
}

export interface ExtraCaptureCase {
  id: string;
  query: string;
  search_args: Record<string, unknown>;
  source?: string;
  skipped_llm_search?: boolean;
  capture_llm_trace?: LlmTrace | null;
}

export interface GateJobResult {
  mode: string;
  index_version: string;
  shadow_mode?: boolean;
  snapshot_path?: string;
  baseline_path?: string | null;
  baseline_summary?: EvalSummaryMetrics | null;
  added_tools: string[];
  summary: EvalSummaryMetrics;
  results: EvalCaseResult[];
  extra_capture_summary?: {
    cache_path?: string;
    total_extra_cases?: number;
    in_main_snapshot_count?: number;
    cache_hit_count?: number;
    llm_captured_count?: number;
    cache_hit_cases?: ExtraCaptureCase[];
    llm_captured_cases?: ExtraCaptureCase[];
  };
  gate: GateDecision;
}

export interface OverrideResponse {
  base_version: string;
  candidate_version: string;
  tool_name: string;
  description_override: string | null;
  effective_description: string;
}

export interface PromoteResponse {
  previous_version: string | null;
  active_index_version: string;
  promoted_tools: number;
  newly_enabled_tools: string[];
  policies_upserted: number;
  registry_version: string;
  perm_version: string | null;
  pruned_old_versions: number;
}

export interface RollbackResponse {
  rolled_back_from: string | null;
  active_index_version: string;
  restored_tools: number;
  registry_version: string;
}

export interface CallLogItem {
  call_log_id: number;
  trace_id: string;
  user_id: string;
  user_roles: string[];
  stage: string;
  tool_name: string | null;
  server_name: string | null;
  status: string;
  error_message: string | null;
  latency_ms: number;
  created_at: string | null;
  cache_layers: {
    meta_cache_hit: boolean | null;
    search_cache_hit: boolean | null;
    result_cache_hit: boolean | null;
    invalidated_tags: string[];
  };
  timings_ms: Record<string, number> | null;
  request_payload: Record<string, unknown>;
  response_summary: Record<string, unknown>;
  diagnostics: unknown[] | null;
}

// ==================== API Functions ====================

export const governanceApi = {
  getSystemStatus: () => apiRequest<SystemStatus>("/api/system/status"),

  getServers: () => apiRequest<ServersResponse>("/api/servers"),
  upsertServer: (serverName: string, payload: ServerUpsertPayload) =>
    apiRequest<{ server: MCPServer }>(`/api/servers/${encodeURIComponent(serverName)}`, {
      method: "PUT",
      body: JSON.stringify(payload),
    }),
  deleteServer: (serverName: string) =>
    apiRequest<{ server_name: string; deleted: boolean }>(`/api/servers/${encodeURIComponent(serverName)}`, {
      method: "DELETE",
    }),

  listTools: (filters?: {
    server_name?: string;
    category?: string;
    require_approval?: boolean;
    is_enabled?: boolean;
    search?: string;
    index_version?: string;
  }) => apiRequest<ToolsListResponse>("/api/tools", { query: filters }),

  getToolDetail: (toolName: string, indexVersion?: string | null) =>
    apiRequest<ToolDetail>(`/api/tools/${encodeURIComponent(toolName)}`, {
      query: indexVersion ? { index_version: indexVersion } : undefined,
    }),

  toggleTool: (toolName: string, enabled: boolean) =>
    apiRequest<ToggleToolResponse>(`/api/tools/${encodeURIComponent(toolName)}/toggle`, {
      method: "POST",
      body: JSON.stringify({ enabled }),
    }),

  setToolApproval: (toolName: string, requireApproval: boolean) =>
    apiRequest<SetToolApprovalResponse>(`/api/tools/${encodeURIComponent(toolName)}/approval`, {
      method: "POST",
      body: JSON.stringify({ require_approval: requireApproval }),
    }),

  listSnapshots: () => apiRequest<SnapshotsResponse>("/api/snapshots"),
  deleteSnapshot: (indexVersion: string) =>
    apiRequest<{ index_version: string; deleted_rows: number; deleted: boolean }>(
      `/api/snapshots/${encodeURIComponent(indexVersion)}`,
      { method: "DELETE" },
    ),

  listEvalSets: () => apiRequest<{ count: number; sets: EvalSetMeta[] }>("/api/eval/sets"),
  getEvalSet: (name: string) => apiRequest<EvalSetDetail>(`/api/eval/sets/${encodeURIComponent(name)}`),
  saveEvalSet: (
    name: string,
    payload: {
      server_name?: string | null;
      candidate_version?: string | null;
      note?: string;
      cases: EvalCaseItem[];
    },
  ) =>
    apiRequest<{ name: string; path: string; case_count: number; saved: boolean }>(
      `/api/eval/sets/${encodeURIComponent(name)}`,
      {
        method: "PUT",
        body: JSON.stringify(payload),
      },
    ),
  deleteEvalSet: (name: string) =>
    apiRequest<{ name: string; deleted: boolean }>(`/api/eval/sets/${encodeURIComponent(name)}`, {
      method: "DELETE",
    }),
  getEvalSetDownloadUrl: (name: string) => `/api/eval/sets/${encodeURIComponent(name)}/download`,

  listBaselines: () => apiRequest<BaselinesResponse>("/api/eval/baselines"),
  refreshBaseline: (payload: { baseline_name?: string; limit?: number | null; concurrency?: number }) =>
    apiRequest<JobSummary>("/api/eval/baselines/refresh", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  startSync: (payload: {
    server_name: string;
    roles?: string[] | null;
    disable_missing?: boolean;
    force?: boolean;
    eval_set_name?: string | null;
  }) =>
    apiRequest<JobSummary>("/api/governance/sync", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  startGate: (payload: {
    candidate_version: string;
    baseline_path?: string | null;
    extra_eval_set_name?: string | null;
    extra_eval_path?: string | null;
    min_cases_per_new_tool?: number;
    max_mrr_drop?: number;
    limit?: number | null;
    concurrency?: number;
  }) =>
    apiRequest<JobSummary>("/api/governance/gate", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  applyOverride: (payload: {
    tool_name: string;
    description_override: string | null;
    base_version?: string | null;
  }) =>
    apiRequest<OverrideResponse>("/api/governance/override", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  promote: (payload: { target_version: string; keep_recent_versions?: number }) =>
    apiRequest<PromoteResponse>("/api/governance/promote", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  rollback: (payload: { target_version?: string | null }) =>
    apiRequest<RollbackResponse>("/api/governance/rollback", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  listJobs: (limit = 50) => apiRequest<{ count: number; jobs: JobSummary[] }>("/api/jobs", { query: { limit } }),
  getJob: <TResult = Record<string, unknown>>(jobId: string) =>
    apiRequest<JobSummary<TResult>>(`/api/jobs/${encodeURIComponent(jobId)}`),

  listCallLogs: (filters?: {
    stage?: string;
    tool_name?: string;
    status?: string;
    trace_id?: string;
    limit?: number;
  }) => apiRequest<{ count: number; logs: CallLogItem[] }>("/api/logs/calls", { query: filters }),
};
