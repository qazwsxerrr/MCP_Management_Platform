import { useEffect, useMemo, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  ArrowUpRight,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  ExternalLink,
  Loader2,
  Lock,
  RefreshCw,
  Rocket,
  SlidersHorizontal,
  XCircle,
} from "lucide-react";
import { toast } from "sonner";
import {
  governanceApi,
  type BaselineItem,
  type EvalCaseResult,
  type EvalDiagnosticItem,
  type GateJobResult,
  type LlmTrace,
  type ReleaseBatchDetail,
  type SnapshotItem,
} from "@/api/governance";
import type { JobSseEvent } from "@/api/sse";
import { formatApiError } from "@/api/client";
import { cn, formatMs, formatNum, formatPct, formatSnapshotLabel, formatTime } from "@/lib/utils";
import { ErrorAlert } from "@/components/ErrorAlert";
import { JsonBlock } from "@/components/JsonBlock";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input, NativeSelect, Textarea } from "@/components/ui/input";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";

interface GateDashboardProps {
  release?: ReleaseBatchDetail | null;
  activeIndexVersion: string | null;
  candidateVersion: string;
  onCandidateVersionChange: (ver: string) => void;
  snapshots: SnapshotItem[];
  activeBaseline: BaselineItem | null;
  minCasesPerNewTool: number;
  onMinCasesChange: (val: number) => void;
  maxMrrDrop: number;
  onMaxMrrDropChange: (val: number) => void;
  evalLimit: string;
  onEvalLimitChange: (val: string) => void;
  gateRunning: boolean;
  gateEvents: JobSseEvent[];
  gateResult: GateJobResult | null;
  gateError: string | null;
  onRunGate: () => void;
  onGoPromote: () => void;
}

interface UnifiedCaseRow {
  id: string;
  query: string;
  kind: string;
  targetTool: string;
  expectedTools: string[];
  baselineRank: number | null;
  candidateRank: number | null;
  reason: string;
  isRegressed: boolean;
  isMissed: boolean;
  searchCalls: Array<Record<string, unknown>>;
  skippedLlmSearch: boolean;
  recalledTools: string[];
  baselineRecalled: string[];
  diagnostics: EvalDiagnosticItem[];
}

const CASE_KIND_LABELS: Record<string, string> = {
  positive: "正例",
  out_of_scope: "域外反例",
  permission: "权限负例",
  tenant: "租户负例",
};

const DROP_REASON_LABELS: Record<string, string> = {
  below_min_rerank_score: "低于重排最低阈值",
  below_relative_ratio: "低于相对比例阈值",
  mmr_dropped: "MMR 去重淘汰",
  truncated_top_k: "Top-K 截断",
  rrf_truncated: "RRF 粗排截断",
};

export function GateDashboard({
  release,
  activeIndexVersion,
  candidateVersion,
  onCandidateVersionChange,
  snapshots,
  activeBaseline,
  minCasesPerNewTool,
  onMinCasesChange,
  maxMrrDrop,
  onMaxMrrDropChange,
  evalLimit,
  onEvalLimitChange,
  gateRunning,
  gateEvents,
  gateResult,
  gateError,
  onRunGate,
  onGoPromote,
}: GateDashboardProps) {
  const qc = useQueryClient();
  const [caseTab, setCaseTab] = useState<"regressed" | "missed" | "all">("regressed");
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [expandedRowId, setExpandedRowId] = useState<string | null>(null);
  const [overrideToolName, setOverrideToolName] = useState<string>("");
  const [overrideText, setOverrideText] = useState<string>("");
  const [loadingToolDesc, setLoadingToolDesc] = useState(false);
  const [traceModal, setTraceModal] = useState<{ caseId: string; query?: string; trace: LlmTrace } | null>(null);
  const [showFullReport, setShowFullReport] = useState(false);

  const gate = gateResult?.gate ?? null;
  const summary = gateResult?.summary ?? null;
  const baseSummary = gateResult?.baseline_summary ?? null;

  const replayProgress = useMemo(() => {
    let completed = 0;
    let total = 0;
    for (const ev of gateEvents) {
      if (ev.event === "eval_replay_start") {
        total = Number(ev.payload.total_cases ?? 0) || total;
      } else if (ev.event === "eval_replay_progress") {
        completed = Math.max(completed, Number(ev.payload.completed ?? 0));
        total = Math.max(total, Number(ev.payload.total ?? 0));
      }
    }
    if (total === 0 && gateResult?.results?.length) {
      total = gateResult.results.length;
      completed = gateResult.results.length;
    }
    const pct = total > 0 ? Math.min(100, Math.round((completed / total) * 100)) : 0;
    return { completed, total, pct };
  }, [gateEvents, gateResult]);

  const displayLogEvents = useMemo(() => {
    const out: JobSseEvent[] = [];
    let lastProgress: JobSseEvent | null = null;
    for (const ev of gateEvents) {
      if (ev.event === "eval_replay_progress") {
        lastProgress = ev;
        continue;
      }
      if (lastProgress) {
        out.push(lastProgress);
        lastProgress = null;
      }
      out.push(ev);
    }
    if (lastProgress) out.push(lastProgress);
    return out;
  }, [gateEvents]);

  const { regressedRows, missedRows, allRows } = useMemo(() => {
    const results = gateResult?.results ?? [];
    const resultsById = new Map<string, EvalCaseResult>();
    for (const r of results) resultsById.set(r.id, r);

    const regressedIds = new Set<string>();
    const regRows: UnifiedCaseRow[] = (gate?.regressed_cases ?? []).map((rc) => {
      regressedIds.add(rc.id);
      const full = resultsById.get(rc.id);
      let reason = "排名退化";
      if (rc.leaked_tools.length > 0) reason = `权限泄漏`;
      else if (rc.kind === "out_of_scope") reason = `域外误召回`;
      else if (rc.candidate_rank === null) reason = "未命中";
      else reason = "相近工具竞争";

      return {
        id: rc.id,
        query: full?.query || rc.id,
        kind: rc.kind,
        targetTool: rc.expected_tools[0] || rc.candidate_recalled[0] || "",
        expectedTools: rc.expected_tools,
        baselineRank: rc.baseline_rank,
        candidateRank: rc.candidate_rank,
        reason,
        isRegressed: true,
        isMissed: rc.kind === "positive" && rc.candidate_rank === null,
        searchCalls: full?.search_calls ?? [],
        skippedLlmSearch: Boolean(full?.skipped_llm_search),
        recalledTools: full?.recalled_tools ?? rc.candidate_recalled ?? [],
        baselineRecalled: rc.baseline_recalled ?? [],
        diagnostics: full?.diagnostics ?? [],
      };
    });

    const all: UnifiedCaseRow[] = results.map((r) => {
      const regMatch = regRows.find((x) => x.id === r.id);
      const isMissed =
        (r.kind === "positive" && !r.hit) ||
        (r.kind === "out_of_scope" && !r.empty_recall) ||
        r.leaked_tools.length > 0;
      let reason = "通过";
      if (r.leaked_tools.length > 0) reason = `泄漏: ${r.leaked_tools.join(", ")}`;
      else if (r.kind === "positive" && !r.hit) {
        reason = r.skipped_llm_search
          ? "未调 search_tools"
          : r.recalled_tools.length > 0
            ? `召回 ${r.recalled_tools[0]}`
            : "空召回";
      } else if (r.kind === "out_of_scope" && !r.empty_recall) {
        reason = `误召回 ${r.recalled_tools[0] ?? ""}`;
      } else if (regMatch) {
        reason = regMatch.reason;
      } else if (r.kind === "out_of_scope") {
        reason = "拦截正常";
      } else if (r.rank) {
        reason = `第 ${r.rank} 位`;
      }

      return {
        id: r.id,
        query: r.query,
        kind: r.kind,
        targetTool: r.expected_tools[0] || r.recalled_tools[0] || "",
        expectedTools: r.expected_tools,
        baselineRank: regMatch?.baselineRank ?? null,
        candidateRank: r.rank,
        reason,
        isRegressed: regressedIds.has(r.id),
        isMissed,
        searchCalls: r.search_calls ?? [],
        skippedLlmSearch: Boolean(r.skipped_llm_search),
        recalledTools: r.recalled_tools ?? [],
        baselineRecalled: regMatch?.baselineRecalled ?? [],
        diagnostics: r.diagnostics ?? [],
      };
    });

    return {
      regressedRows: regRows,
      missedRows: all.filter((r) => r.isMissed),
      allRows: all,
    };
  }, [gateResult, gate]);

  useEffect(() => {
    if (!gateResult) return;
    if (regressedRows.length > 0) setCaseTab("regressed");
    else if (missedRows.length > 0) setCaseTab("missed");
    else setCaseTab("all");
  }, [gateResult, regressedRows.length, missedRows.length]);

  const openInlineOverride = async (row: UnifiedCaseRow) => {
    if (expandedRowId === row.id) {
      setExpandedRowId(null);
      return;
    }
    const target = row.targetTool;
    setExpandedRowId(row.id);
    setOverrideToolName(target);
    setOverrideText("");
    if (!target) return;

    setLoadingToolDesc(true);
    try {
      const detail = await governanceApi.getToolDetail(target, candidateVersion || undefined);
      setOverrideText(detail.description_override || detail.effective_description || detail.description || "");
    } catch (err) {
      toast.error(`加载工具描述失败：${formatApiError(err)}`);
    } finally {
      setLoadingToolDesc(false);
    }
  };

  const overrideMutation = useMutation({
    mutationFn: async (clearOverride: boolean) => {
      if (!overrideToolName.trim()) throw new Error("缺少目标工具名");
      return governanceApi.applyOverride({
        tool_name: overrideToolName.trim(),
        description_override: clearOverride ? null : overrideText.trim(),
        base_version: candidateVersion || null,
        release_id: release?.release_id ?? null,
      });
    },
    onSuccess: (res) => {
      toast.success(`已生成新候选 ${res.candidate_version}（旧候选评测资格已失效，需重新评测）`);
      onCandidateVersionChange(res.candidate_version);
      qc.invalidateQueries({ queryKey: ["snapshots"] });
      qc.invalidateQueries({ queryKey: ["releases"] });
      if (release?.release_id) qc.invalidateQueries({ queryKey: ["release", release.release_id] });
      setExpandedRowId(null);
    },
    onError: (err) => {
      toast.error(formatApiError(err));
    },
  });

  const addedToolsCount = gateResult?.added_tools?.length ?? 0;
  const missingColdCount = Object.keys(gate?.missing_cold_start_tools ?? {}).length;
  const coveredCount = Math.max(0, addedToolsCount - missingColdCount);
  const canPromote = release ? Boolean(release.can_promote && !gateRunning) : false;
  const hasNewerOverriddenCandidate = Boolean(
    gateResult && candidateVersion && gateResult.index_version !== candidateVersion,
  );
  const isDebugRun = gateResult?.run_kind === "debug_sample" || gateResult?.is_release_eligible === false;

  const recallDelta = gate?.deltas?.recall_at_k;
  const recallThreshold = gate?.deltas?.recall_at_k_threshold ?? null;
  const mrrDelta = gate?.deltas?.mrr;
  const mrrAbsDrop =
    gate?.deltas?.mrr_abs_drop ??
    (mrrDelta !== null && mrrDelta !== undefined ? Number((-mrrDelta).toFixed(4)) : null);
  const effMaxMrrDrop = gate?.deltas?.max_mrr_drop ?? maxMrrDrop;
  const recallOk =
    recallThreshold !== null && summary?.recall_at_k !== null && summary?.recall_at_k !== undefined
      ? summary.recall_at_k + 1e-9 >= recallThreshold
      : recallDelta === null || recallDelta === undefined || recallDelta >= 0;
  const mrrOk = mrrAbsDrop === null || mrrAbsDrop <= effMaxMrrDrop + 1e-9;
  const leaks = gate?.deltas?.access_leaks ?? summary?.access_leaks ?? 0;
  const accessVerified = summary?.access_zero_leak_verified ?? leaks === 0;
  const leaksOk = leaks === 0 && accessVerified;
  const coldStartOk = missingColdCount === 0;
  const effBaseSummary = baseSummary ?? activeBaseline?.summary ?? null;
  const basePos = effBaseSummary?.executed_positive_cases ?? effBaseSummary?.positive_cases ?? effBaseSummary?.kinds?.positive ?? null;
  const candPos = summary?.executed_positive_cases ?? summary?.positive_cases ?? summary?.kinds?.positive ?? null;

  const activeRows =
    caseTab === "regressed" ? regressedRows : caseTab === "missed" ? missedRows : allRows;

  return (
    <div className="space-y-6">
      {/* 精简的单行参数控制条（对齐参考图顶行） */}
      <div className="space-y-2.5">
        <div className="flex flex-wrap items-center justify-between gap-3 text-xs">
          <div className="flex flex-wrap items-center gap-3 text-[#6A665E]">
            <span>
              正式基线{" "}
              <strong className="font-mono font-medium text-[#1F1E1C]">
                {activeBaseline?.has_baseline
                  ? `${activeBaseline.index_version} (${formatPct(activeBaseline.summary?.recall_at_k)} / ${basePos ?? "—"}正例)`
                  : "缺失（需先生成正式基线）"}
              </strong>
            </span>

            <span className="text-[#E0DBD0]">|</span>

            <div className="flex items-center gap-1.5">
              <span>候选</span>
              {release ? (
                <code className="rounded bg-[#FCF4EF] px-2 py-1 font-mono text-xs font-medium text-[#9E4420]">
                  {candidateVersion || "无"}
                </code>
              ) : (
                <NativeSelect
                  value={candidateVersion}
                  onChange={(e) => onCandidateVersionChange(e.target.value)}
                  className="h-8 min-w-52 border-[#E8CFC2] bg-[#FCF4EF] font-mono text-xs font-medium text-[#9E4420]"
                >
                  <option value="">选择候选版本</option>
                  {snapshots.filter((s) => !s.is_active).map((s) => (
                    <option key={s.index_version} value={s.index_version}>
                      {formatSnapshotLabel(s)}
                    </option>
                  ))}
                </NativeSelect>
              )}
            </div>

            <span className="text-[#E0DBD0]">|</span>

            <span>
              本批新增题{" "}
              <strong className="font-medium text-[#1F1E1C]">
                {release ? `${release.eval_cases_count} 题` : "0 题"}
              </strong>
            </span>

            <span className="text-[#E0DBD0]">|</span>
            <span className="text-[#57524A]">缓存 关闭</span>
          </div>

          <button
            type="button"
            onClick={() => setShowAdvanced((v) => !v)}
            className="inline-flex items-center gap-1 text-xs text-[#6A665E] hover:text-[#1F1E1C] cursor-pointer"
          >
            <SlidersHorizontal className="h-3.5 w-3.5" />
            门槛参数
          </button>
        </div>

        {showAdvanced && (
          <div className="flex flex-wrap items-center gap-4 rounded-lg bg-[#F8F6F2] px-4 py-2.5 text-xs text-[#57524A]">
            <label className="flex items-center gap-1.5">
              <span>冷启动最少正例</span>
              <Input
                type="number"
                min={0}
                max={10}
                value={minCasesPerNewTool}
                onChange={(e) => onMinCasesChange(Number(e.target.value) || 0)}
                className="h-7 w-14 text-center font-mono text-xs"
              />
            </label>
            <label className="flex items-center gap-1.5">
              <span>MRR 最大降幅</span>
              <Input
                type="number"
                step={0.005}
                min={0}
                max={1}
                value={maxMrrDrop}
                onChange={(e) => onMaxMrrDropChange(Number(e.target.value) || 0)}
                className="h-7 w-16 text-center font-mono text-xs"
              />
            </label>
            <label className="flex items-center gap-1.5">
              <span>基础集抽样上限</span>
              <Input
                type="number"
                min={1}
                placeholder="全量"
                value={evalLimit}
                onChange={(e) => onEvalLimitChange(e.target.value)}
                className="h-7 w-16 text-center font-mono text-xs"
              />
            </label>
          </div>
        )}
      </div>

      {gateError && <ErrorAlert error={gateError} title="发布前评测失败" />}

      {/* 顶部结果横幅 */}
      {gate && gateResult && (
        <div
          className={cn(
            "flex flex-wrap items-center justify-between gap-3 rounded-xl px-4 py-3 text-sm",
            gate.passed
              ? "bg-[#EDF7F0] text-[#145A32]"
              : "bg-[#FBF0EE] text-[#9E2A21]",
          )}
        >
          <div className="flex flex-wrap items-center gap-2.5">
            {gate.passed ? (
              <CheckCircle2 className="h-4.5 w-4.5 shrink-0 text-[#1E7A4C]" />
            ) : (
              <XCircle className="h-4.5 w-4.5 shrink-0 text-[#B9382C]" />
            )}
            <span className="font-semibold">
              候选 <code className="font-mono">{gateResult.index_version}</code>{" "}
              {gate.passed ? "已通过" : "已阻断"}
            </span>
            {gate.reasons.length > 0 && (
              <>
                <span className="opacity-35">|</span>
                <span className="text-xs">{gate.reasons.join("；")}</span>
              </>
            )}
          </div>
          <div className="flex items-center gap-1.5 text-xs text-[#4D4942]">
            <span className="h-1.5 w-1.5 rounded-full bg-[#229659]" />
            <span>线上 {activeIndexVersion ?? "—"} 运行中</span>
          </div>
        </div>
      )}

      {/* 4 列核心指标条（无重边框，细竖线分隔） */}
      <div className="grid grid-cols-2 gap-y-5 border-b border-[#EFECE5] pb-6 lg:grid-cols-4 lg:divide-x lg:divide-[#EFECE5]">
        <div className="pr-5">
          <div className="text-xs text-[#6A665E]">Recall@5</div>
          <div className="mt-1.5 flex items-baseline gap-2">
            <span className="text-3xl font-semibold tracking-tight text-[#1F1E1C]">
              {formatPct(summary?.recall_at_k)}
            </span>
            {gate && (
              <Badge variant={recallOk ? "success" : "danger"}>
                {recallOk ? "✓ 通过" : `${(recallDelta! * 100).toFixed(1)}%`}
              </Badge>
            )}
          </div>
          <div className="mt-1 text-xs text-[#8A8479]">
            基线 {formatPct(effBaseSummary?.recall_at_k)} ({basePos ?? "—"}正例/{effBaseSummary?.cases ?? "—"}题) → 候选 {formatPct(summary?.recall_at_k)} ({candPos ?? "—"}正例/{summary?.cases ?? "—"}题)
            {recallThreshold !== null ? ` · 门槛 ≥ ${formatPct(recallThreshold)}` : ""}
          </div>
        </div>

        <div className="lg:px-6">
          <div className="text-xs text-[#6A665E]">MRR</div>
          <div className="mt-1.5 flex items-baseline gap-2">
            <span className="text-3xl font-semibold tracking-tight text-[#1F1E1C]">
              {formatNum(summary?.mrr, 3)}
            </span>
            {gate && mrrAbsDrop !== null && (
              <Badge variant={mrrOk ? "success" : "danger"}>
                {mrrAbsDrop > 0 ? `降 ${mrrAbsDrop.toFixed(4)}` : `升 ${Math.abs(mrrAbsDrop).toFixed(4)}`}
              </Badge>
            )}
          </div>
          <div className="mt-1 text-xs text-[#8A8479]">
            基线 {formatNum(effBaseSummary?.mrr, 3)} · 绝对降幅门槛 ≤ {effMaxMrrDrop.toFixed(3)}
          </div>
        </div>

        <div className="pr-5 lg:px-6">
          <div className="text-xs text-[#6A665E]">权限泄漏</div>
          <div className="mt-1.5 flex items-baseline gap-2">
            <span className="text-3xl font-semibold tracking-tight text-[#1F1E1C]">
              {gateResult ? leaks : "—"}
            </span>
            {gate && (
              <Badge variant={leaksOk ? "success" : "danger"}>
                {leaksOk ? "✓ 零泄漏" : "未通过"}
              </Badge>
            )}
          </div>
          <div className="mt-1 text-xs text-[#8A8479]">
            实执权限用例 {summary?.permission_cases_executed ?? "—"} 条
          </div>
        </div>

        <div className="lg:pl-6">
          <div className="text-xs text-[#6A665E]">冷启动覆盖</div>
          <div className="mt-1.5 flex items-baseline gap-2">
            <span className="text-3xl font-semibold tracking-tight text-[#1F1E1C]">
              {gateResult ? `${coveredCount} / ${addedToolsCount}` : "—"}
            </span>
            {gate && (
              <Badge variant={coldStartOk ? "success" : "danger"}>
                {coldStartOk ? "✓" : `缺 ${missingColdCount}`}
              </Badge>
            )}
          </div>
          <div className="mt-1 text-xs text-[#8A8479]">新增工具</div>
        </div>
      </div>

      {/* 主体左右双栏：左侧用例表 / 右侧评测日志 */}
      <div className="grid grid-cols-1 gap-8 lg:grid-cols-12">
        <div className="lg:col-span-8">
          <div className="mb-3 flex items-baseline gap-2">
            <h3 className="text-base font-semibold text-[#1F1E1C]">
              {caseTab === "regressed"
                ? "退化用例"
                : caseTab === "missed"
                  ? "未命中用例"
                  : "全部用例"}
            </h3>
            <span className="text-sm text-[#8A8479]">{activeRows.length}</span>
          </div>

          <Tabs value={caseTab} onValueChange={(v) => setCaseTab(v as "regressed" | "missed" | "all")}>
            <TabsList>
              <TabsTrigger value="regressed">退化 {regressedRows.length}</TabsTrigger>
              <TabsTrigger value="missed">未命中 {missedRows.length}</TabsTrigger>
              <TabsTrigger value="all">全部 {allRows.length}</TabsTrigger>
            </TabsList>

            <TabsContent value={caseTab} className="mt-2">
              <div className="overflow-x-auto">
                <table className="w-full border-collapse text-left text-xs">
                  <thead>
                    <tr className="border-b border-[#EFECE5] text-[#8A8479]">
                      <th className="py-2.5 pr-3 font-medium">用例</th>
                      <th className="py-2.5 pr-3 font-medium">目标工具</th>
                      <th className="w-24 py-2.5 pr-3 font-medium">排名</th>
                      <th className="py-2.5 pr-3 font-medium">原因</th>
                      <th className="w-14 py-2.5 text-right font-medium">操作</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-[#F2EFE8]">
                    {activeRows.length === 0 ? (
                      <tr>
                        <td colSpan={5} className="py-10 text-center text-[#969086]">
                          {gateRunning
                            ? "评测运行中..."
                            : gateResult
                              ? "当前分类无记录"
                              : "点击右上角「开始评测」开始评测"}
                        </td>
                      </tr>
                    ) : (
                      activeRows.map((row) => (
                        <CaseRow
                          key={row.id}
                          row={row}
                          isExpanded={expandedRowId === row.id}
                          overrideToolName={overrideToolName}
                          setOverrideToolName={setOverrideToolName}
                          overrideText={overrideText}
                          setOverrideText={setOverrideText}
                          loadingToolDesc={loadingToolDesc}
                          savingOverride={overrideMutation.isPending}
                          onToggleExpand={() => openInlineOverride(row)}
                          onSaveOverride={() => overrideMutation.mutate(false)}
                          onClearOverride={() => overrideMutation.mutate(true)}
                          onCancelExpand={() => setExpandedRowId(null)}
                        />
                      ))
                    )}
                  </tbody>
                </table>
              </div>
            </TabsContent>
          </Tabs>
        </div>

        {/* 右侧评测日志 */}
        <div className="border-l-0 lg:border-l lg:border-[#EFECE5] lg:pl-7 lg:col-span-4">
          <div className="flex items-center justify-between">
            <h3 className="text-base font-semibold text-[#1F1E1C]">评测日志</h3>
            <span className="font-mono text-xs text-[#6A665E]">
              {replayProgress.completed} / {replayProgress.total}
            </span>
          </div>

          <div className="mt-3 flex items-center gap-2.5">
            <div className="h-2 flex-1 overflow-hidden rounded-full bg-[#EFECE5]">
              <div
                className="h-full rounded-full bg-[#68A357] transition-all duration-300"
                style={{ width: `${replayProgress.pct}%` }}
              />
            </div>
            <span className="w-9 text-right font-mono text-xs text-[#57524A]">
              {replayProgress.pct}%
            </span>
          </div>

          <div className="mt-4 max-h-[380px] space-y-2.5 overflow-y-auto pr-1 text-xs">
            {displayLogEvents.length === 0 ? (
              <div className="py-8 text-[#969086]">暂无评测日志</div>
            ) : (
              displayLogEvents.map((ev) => {
                const isError =
                  ev.event === "job_error" ||
                  (ev.event === "gate_decision" && ev.payload.passed === false) ||
                  (ev.event === "gate_cold_start_check" && ev.payload.passed === false);
                const captureTrace = ev.payload.capture_llm_trace as LlmTrace | undefined;

                return (
                  <div key={ev.seq} className="flex items-start gap-2 leading-relaxed">
                    <span className="shrink-0 font-mono text-[11px] text-[#9A948A]">
                      {formatTime(ev.timestamp)}
                    </span>
                    {isError ? (
                      <XCircle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[#B9382C]" />
                    ) : ev.event === "eval_replay_progress" && gateRunning ? (
                      <Loader2 className="mt-0.5 h-3.5 w-3.5 shrink-0 animate-spin text-[#B4532A]" />
                    ) : (
                      <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[#529B58]" />
                    )}
                    <div className="min-w-0 flex-1">
                      <div className={cn(isError ? "font-medium text-[#B9382C]" : "text-[#2F2C27]")}>
                        {ev.message || ev.event}
                      </div>
                      {ev.event === "eval_llm_capture_done" && captureTrace && (
                        <button
                          type="button"
                          onClick={() =>
                            setTraceModal({
                              caseId: String(ev.payload.case_id ?? ""),
                              query: String(ev.payload.query ?? ""),
                              trace: captureTrace,
                            })
                          }
                          className="mt-0.5 text-[11px] text-[#B4532A] hover:underline cursor-pointer"
                        >
                          查看采集详情 ({formatMs(captureTrace.latency_ms)})
                        </button>
                      )}
                    </div>
                  </div>
                );
              })
            )}
          </div>
        </div>
      </div>

      {/* 参考指标条（对齐参考图底行，简洁无冗余标签） */}
      <div className="flex flex-wrap items-center justify-between gap-4 border-t border-b border-[#EFECE5] py-4">
        <div className="flex flex-wrap items-center gap-8">
          <span className="text-sm font-medium text-[#1F1E1C]">参考指标</span>
          <div>
            <div className="text-[11px] text-[#8A8479]">新工具 Recall@5</div>
            <div className="font-mono text-base font-semibold text-[#1F1E1C]">
              {formatPct(gate?.new_tool_summary?.recall_at_k)}
            </div>
          </div>
          <div className="h-6 w-px bg-[#EFECE5]" />
          <div>
            <div className="text-[11px] text-[#8A8479]">新工具 MRR</div>
            <div className="font-mono text-base font-semibold text-[#1F1E1C]">
              {formatNum(gate?.new_tool_summary?.mrr, 3)}
            </div>
          </div>
          <div className="h-6 w-px bg-[#EFECE5]" />
          <div>
            <div className="text-[11px] text-[#8A8479]">域外拦截率</div>
            <div className="font-mono text-base font-semibold text-[#1F1E1C]">
              {formatPct(summary?.out_of_scope_empty_rate)}
            </div>
          </div>
        </div>

        <button
          type="button"
          onClick={() => setCaseTab("missed")}
          className="inline-flex items-center gap-1 text-xs font-medium text-[#B4532A] hover:underline cursor-pointer"
        >
          查看未命中用例
          <ArrowUpRight className="h-3.5 w-3.5" />
        </button>
      </div>

      {isDebugRun && gateResult && (
        <div className="rounded-lg border border-[#F1DBB7] bg-[#FEF6EA] px-4 py-2.5 text-xs text-[#94540F]">
          当前展示的评测记录为调试/非全量或未获得发布资格 ({gateResult.run_kind})，不可替代正式全量评测放行。
          {(gateResult.ineligible_reasons ?? []).length > 0 && ` 原因：${gateResult.ineligible_reasons!.join("；")}`}
        </div>
      )}

      {release && !release.can_promote && release.block_reasons.length > 0 && (
        <div className="rounded-lg bg-[#FBF0EE] px-4 py-2.5 text-xs text-[#9E2A21]">
          后端发布资格复核未通过：{release.block_reasons.join("；")}
        </div>
      )}

      {release && release.eval_runs.length > 1 && (
        <div className="rounded-xl border border-[#ECE8E1] bg-white p-3.5 text-xs">
          <div className="mb-2 font-medium text-[#57524A]">本批次历次评测 ({release.eval_runs.length})</div>
          <div className="space-y-1.5">
            {release.eval_runs.slice(0, 5).map((r) => (
              <div key={r.eval_run_id} className="flex flex-wrap items-center justify-between gap-2 font-mono text-[11px] text-[#57524A]">
                <span>{r.eval_run_id} · {r.index_version} ({r.run_kind})</span>
                <div className="flex items-center gap-2">
                  <span>R@5={formatPct(r.summary?.recall_at_k)} MRR={formatNum(r.summary?.mrr, 3)}</span>
                  <Badge variant={r.is_release_eligible ? "success" : r.gate?.decision === "PASS" ? "warning" : "danger"}>
                    {r.is_release_eligible ? "可发布 PASS" : r.gate?.decision ?? "—"}
                  </Badge>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}

      {/* 底部操作条 */}
      <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
        <div className="flex flex-wrap items-center gap-3 text-xs text-[#57524A]">
          <span className="inline-flex items-center gap-1.5">
            <span className="h-1.5 w-1.5 rounded-full bg-[#229659]" />
            线上版本 <code className="font-mono">{activeIndexVersion ?? "—"}</code>
          </span>
          {hasNewerOverriddenCandidate && (
            <Badge variant="warning" className="font-mono">
              待复测 {candidateVersion}
            </Badge>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-3">
          {gateResult && (
            <button
              type="button"
              onClick={() => setShowFullReport(true)}
              className="inline-flex items-center gap-1 text-xs font-medium text-[#B4532A] hover:underline cursor-pointer"
            >
              完整报告
              <ExternalLink className="h-3.5 w-3.5" />
            </button>
          )}
          <Button
            type="button"
            disabled={!candidateVersion || gateRunning}
            onClick={onRunGate}
          >
            <RefreshCw className={cn("h-3.5 w-3.5", gateRunning && "animate-spin")} />
            {hasNewerOverriddenCandidate ? "保存调优并重新评测" : "重新评测"}
          </Button>
          <Button
            type="button"
            variant={canPromote ? "accent" : "secondary"}
            disabled={!canPromote}
            onClick={onGoPromote}
          >
            {canPromote ? <Rocket className="h-3.5 w-3.5" /> : <Lock className="h-3.5 w-3.5" />}
            发布上线
          </Button>
        </div>
      </div>

      {/* LLM 采集轨迹弹窗 */}
      <Dialog open={Boolean(traceModal)} onOpenChange={(o) => !o && setTraceModal(null)}>
        <DialogContent className="max-w-2xl">
          {traceModal && (
            <>
              <DialogHeader>
                <DialogTitle className="font-mono text-sm">{traceModal.caseId}</DialogTitle>
                <DialogDescription>{traceModal.query}</DialogDescription>
              </DialogHeader>
              <div className="mt-4 space-y-3 text-xs">
                <div className="flex flex-wrap items-center gap-3 text-[#57524A]">
                  <span>模型：<code className="font-mono">{traceModal.trace.model_used}</code></span>
                  <span>耗时：{formatMs(traceModal.trace.latency_ms)}</span>
                </div>
                <JsonBlock
                  data={{ input: traceModal.trace.input, output: traceModal.trace.output }}
                  maxHeightClass="max-h-96"
                />
              </div>
            </>
          )}
        </DialogContent>
      </Dialog>

      {/* 完整报告弹窗 */}
      <Dialog open={showFullReport} onOpenChange={setShowFullReport}>
        <DialogContent className="max-w-4xl">
          <DialogHeader>
            <DialogTitle>完整评测报告</DialogTitle>
            <DialogDescription className="font-mono">
              {gateResult?.index_version} · {gate?.decision}
            </DialogDescription>
          </DialogHeader>
          <div className="mt-3">
            <JsonBlock data={gateResult} maxHeightClass="max-h-[65vh]" />
          </div>
        </DialogContent>
      </Dialog>
    </div>
  );
}

interface CaseRowProps {
  row: UnifiedCaseRow;
  isExpanded: boolean;
  overrideToolName: string;
  setOverrideToolName: (v: string) => void;
  overrideText: string;
  setOverrideText: (v: string) => void;
  loadingToolDesc: boolean;
  savingOverride: boolean;
  onToggleExpand: () => void;
  onSaveOverride: () => void;
  onClearOverride: () => void;
  onCancelExpand: () => void;
}

function CaseRow({
  row,
  isExpanded,
  overrideToolName,
  setOverrideToolName,
  overrideText,
  setOverrideText,
  loadingToolDesc,
  savingOverride,
  onToggleExpand,
  onSaveOverride,
  onClearOverride,
  onCancelExpand,
}: CaseRowProps) {
  const rankDisplay =
    row.baselineRank !== null
      ? `${row.baselineRank} → ${row.candidateRank ?? "—"}`
      : row.candidateRank !== null
        ? `${row.candidateRank}`
        : "—";

  return (
    <>
      <tr className={cn("hover:bg-[#FAF8F4]", isExpanded && "bg-[#FAF8F4]")}>
        <td className="py-3 pr-3">
          <div className="flex items-start gap-1.5">
            <button
              type="button"
              onClick={onToggleExpand}
              className="mt-0.5 text-[#9A948A] hover:text-[#1F1E1C] cursor-pointer"
            >
              {isExpanded ? (
                <ChevronDown className="h-3.5 w-3.5" />
              ) : (
                <ChevronRight className="h-3.5 w-3.5" />
              )}
            </button>
            <span className="text-[#1F1E1C]">{row.query}</span>
          </div>
        </td>
        <td className="py-3 pr-3">
          {row.kind === "out_of_scope" ? (
            <Badge variant="neutral" className="text-[10px]">域外反例（期望空）</Badge>
          ) : row.targetTool ? (
            <code className="rounded bg-[#F5F2EC] px-1.5 py-0.5 font-mono text-[11px] text-[#3E3B36]">
              {row.targetTool}
            </code>
          ) : (
            <span className="text-[#969086]">—</span>
          )}
        </td>
        <td className="py-3 pr-3 font-mono">
          <span
            className={cn(
              row.isRegressed || row.isMissed
                ? "font-medium text-[#B9382C]"
                : "text-[#4D4942]",
            )}
          >
            {rankDisplay}
          </span>
        </td>
        <td className="py-3 pr-3 text-[#6A665E]">{row.reason}</td>
        <td className="py-3 text-right">
          {row.targetTool && (
            <button
              type="button"
              onClick={onToggleExpand}
              className="font-medium text-[#B4532A] hover:underline cursor-pointer"
            >
              {isExpanded ? "收起" : "编辑"}
            </button>
          )}
        </td>
      </tr>

      {isExpanded && (
        <tr>
          <td colSpan={5} className="bg-[#FAF8F4] px-6 py-4">
            <div className="space-y-2.5">
              <div className="space-y-1 rounded-md border border-[#EAE6DF] bg-white px-3 py-2 font-mono text-[11px] text-[#4D4942]">
                <div>
                  <span className="text-[#1F1E1C]">{row.id}</span> · {CASE_KIND_LABELS[row.kind] ?? row.kind}
                  {row.skippedLlmSearch ? (
                    <span className="ml-2 text-[#B9382C]">LLM 未触发 search_tools</span>
                  ) : row.searchCalls[0] ? (
                    <span className="ml-2">
                      task=&quot;{String(row.searchCalls[0].task ?? "")}&quot; entity=&quot;{String(row.searchCalls[0].entity ?? "")}&quot; action={String(row.searchCalls[0].action ?? "any")}
                      {row.searchCalls[0].category ? ` category=${String(row.searchCalls[0].category)}` : ""}
                    </span>
                  ) : null}
                </div>
                <div>
                  召回：{row.recalledTools.length > 0 ? row.recalledTools.map((t, i) => `${i + 1}.${t}`).join("  ") : "空召回"}
                  {row.baselineRecalled.length > 0 && ` | 基线：${row.baselineRecalled.map((t, i) => `${i + 1}.${t}`).join(" ")}`}
                </div>
                {row.diagnostics.length > 0 && (
                  <div className="text-[#6A665E]">
                    诊断：
                    {row.diagnostics.map((d) => {
                      const status = d.selected ? "命中" : (d.drop_reason && DROP_REASON_LABELS[d.drop_reason]) || d.drop_reason || "淘汰";
                      return `${d.tool_name}(D:${d.dense_rank ?? "-"} B:${d.bm25_rank ?? "-"} R:${d.rerank_score ?? "-"} ${status})`;
                    }).join("；")}
                    {row.expectedTools
                      .filter((exp) => !row.diagnostics.some((d) => d.tool_name === exp))
                      .map((exp) => `；${exp}(未进粗排)`)
                      .join("")}
                  </div>
                )}
              </div>

              <div className="flex items-center gap-3">
                <span className="w-14 shrink-0 text-xs text-[#6A665E]">覆盖描述</span>
                <div className="flex-1 space-y-2">
                  {row.expectedTools.length > 1 && (
                    <NativeSelect
                      value={overrideToolName}
                      onChange={(e) => setOverrideToolName(e.target.value)}
                      className="h-7 font-mono text-[11px]"
                    >
                      {row.expectedTools.map((t) => (
                        <option key={t} value={t}>
                          {t}
                        </option>
                      ))}
                    </NativeSelect>
                  )}
                  {loadingToolDesc ? (
                    <div className="flex items-center gap-2 py-2 text-xs text-[#7A746A]">
                      <Loader2 className="h-3.5 w-3.5 animate-spin" />
                      加载中...
                    </div>
                  ) : (
                    <Textarea
                      rows={3}
                      value={overrideText}
                      onChange={(e) => setOverrideText(e.target.value)}
                      placeholder="输入覆盖描述"
                      className="text-xs leading-relaxed"
                    />
                  )}
                </div>
              </div>

              <div className="flex items-center justify-between pl-17">
                <button
                  type="button"
                  disabled={savingOverride}
                  onClick={onClearOverride}
                  className="text-xs text-[#8A8479] hover:text-[#1F1E1C] cursor-pointer"
                >
                  清除覆盖
                </button>
                <div className="flex items-center gap-2">
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={savingOverride}
                    onClick={onCancelExpand}
                  >
                    取消
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    disabled={savingOverride || loadingToolDesc || !overrideText.trim()}
                    onClick={onSaveOverride}
                  >
                    {savingOverride ? "重建中..." : "保存并重建"}
                  </Button>
                </div>
              </div>
            </div>
          </td>
        </tr>
      )}
    </>
  );
}
