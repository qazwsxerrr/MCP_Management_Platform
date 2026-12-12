import { apiRequest } from "./client";

export interface IdentityPreviewRequest {
  user_id: string;
  roles: string[];
}

export interface CategoryToolCount {
  category: string;
  tool_count: number;
}

export interface RolePreset {
  user_id: string;
  roles: string[];
}

export interface IdentityPreviewResponse {
  user_id: string;
  roles: string[];
  active_index_version: string;
  registry_version: string;
  perm_version: string;
  visible_tools_count: number;
  visible_categories_count: number;
  visible_tools_hash: string;
  categories: CategoryToolCount[];
  role_presets: Record<string, RolePreset>;
}

export interface TraceCacheLayers {
  meta_cache_hit: boolean | null;
  search_cache_hit: boolean | null;
  result_cache_hit: boolean | null;
  invalidated_tags: string[];
}

export interface TraceTimingsMs {
  embed_ms?: number;
  dense_ms?: number;
  bm25_ms?: number;
  rerank_ms?: number;
  total_ms?: number;
}

export interface SearchDiagnosticItem {
  tool_name: string;
  category: string;
  dense_rank: number | null;
  dense_score: number | null;
  bm25_rank: number | null;
  bm25_score: number | null;
  rrf_score: number | null;
  rerank_score: number | null;
  category_matched: boolean;
  adjusted_score: number | null;
  selected: boolean;
  drop_reason: string | null;
}

export interface TraceStep {
  call_log_id: number;
  trace_id: string;
  user_id: string;
  user_roles: string[];
  stage: "search" | "describe" | "call" | string;
  tool_name: string | null;
  server_name: string | null;
  status: string;
  error_message: string | null;
  latency_ms: number;
  created_at: string | null;
  cache_layers: TraceCacheLayers;
  timings_ms: TraceTimingsMs | null;
  request_payload: Record<string, unknown>;
  response_summary: Record<string, unknown>;
  diagnostics: SearchDiagnosticItem[] | null;
}

export interface TraceResponse {
  trace_id: string;
  count: number;
  steps: TraceStep[];
}

export const chatApi = {
  previewIdentity: (body: IdentityPreviewRequest) =>
    apiRequest<IdentityPreviewResponse>("/api/chat/identity/preview", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  getTrace: (traceId: string) =>
    apiRequest<TraceResponse>(
      `/api/chat/traces/${encodeURIComponent(traceId)}`,
    ),
};
