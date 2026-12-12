import { useMemo, useState } from "react";
import {
  Activity,
  AlertTriangle,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Clock,
  Copy,
  Database,
  Layers,
  Loader2,
  RefreshCw,
  Tag,
  XCircle,
} from "lucide-react";
import type { TraceResponse, TraceStep } from "@/api/chat";
import { ErrorAlert } from "@/components/ErrorAlert";
import { JsonBlock } from "@/components/JsonBlock";
import { Badge } from "@/components/ui/badge";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { cn, formatMs, formatNum, formatTime } from "@/lib/utils";
import type {
  ConversationTurn,
  ParsedInterrupt,
  TurnToolInvocation,
} from "./types";

interface TracePanelProps {
  traceId: string | null;
  turn: ConversationTurn | null;
  traceData: TraceResponse | undefined;
  isTraceLoading: boolean;
  traceError: unknown;
  onRefreshTrace: () => void;
  pendingInterrupts: ParsedInterrupt[];
}

interface MergedChainStep {
  key: string;
  stage: "search" | "describe" | "call" | string;
  toolCallName: string;
  invocation?: TurnToolInvocation;
  logStep?: TraceStep;
  pendingInterrupt?: ParsedInterrupt;
}

function stageFromToolName(name: string): string {
  if (name === "search_tools") return "search";
  if (name === "describe_tool") return "describe";
  if (name === "call_tool") return "call";
  return name;
}

function toolNameFromStage(stage: string): string {
  if (stage === "search") return "search_tools";
  if (stage === "describe") return "describe_tool";
  if (stage === "call") return "call_tool";
  return stage;
}

function statusBadge(
  status: string,
  waitingApproval: boolean,
): { label: string; variant: "success" | "warning" | "danger" | "info" | "neutral" } {
  if (waitingApproval) return { label: "等待审批", variant: "warning" };
  switch (status) {
    case "ok":
    case "completed":
      return { label: "完成", variant: "success" };
    case "pending":
      return { label: "执行中", variant: "info" };
    case "rejected":
      return { label: "已拒绝", variant: "warning" };
    case "forbidden":
      return { label: "无权限", variant: "danger" };
    case "disabled":
      return { label: "已禁用", variant: "warning" };
    case "not_found":
      return { label: "不存在", variant: "danger" };
    case "schema_version_mismatch":
      return { label: "Schema 变更", variant: "warning" };
    case "validation_error":
      return { label: "参数校验失败", variant: "warning" };
    case "error":
      return { label: "失败", variant: "danger" };
    default:
      return { label: status || "完成", variant: "neutral" };
  }
}

export function TracePanel({
  traceId,
  turn,
  traceData,
  isTraceLoading,
  traceError,
  onRefreshTrace,
  pendingInterrupts,
}: TracePanelProps) {
  const [activeTab, setActiveTab] = useState<"chain" | "events" | "json">("chain");
  const [copiedTrace, setCopiedTrace] = useState(false);

  const handleCopyTrace = async () => {
    if (!traceId) return;
    try {
      await navigator.clipboard.writeText(traceId);
      setCopiedTrace(true);
      setTimeout(() => setCopiedTrace(false), 1500);
    } catch {
      // ignore
    }
  };

  // 将本轮 LangGraph 工具调用与 call_log 步骤按阶段顺序合并
  const mergedSteps = useMemo<MergedChainStep[]>(() => {
    const logs = traceData?.steps ?? [];
    const logsByStage: Record<string, TraceStep[]> = {};
    for (const step of logs) {
      (logsByStage[step.stage] ??= []).push(step);
    }
    const stageCursor: Record<string, number> = {};
    const usedLogIds = new Set<number>();

    const usedInterruptIds = new Set<string>();
    const activeTurnInterrupts = turn?.isLatest ? pendingInterrupts : [];

    const steps: MergedChainStep[] = [];
    for (const inv of turn?.toolInvocations ?? []) {
      const stage = stageFromToolName(inv.name);
      const bucket = logsByStage[stage] ?? [];
      const curIdx = stageCursor[stage] ?? 0;

      // 优先按 tool_name 匹配 call/describe 日志；否则按顺序取下一条
      let matchedLog: TraceStep | undefined;
      if (stage === "call" || stage === "describe") {
        const targetTool =
          typeof inv.args.tool_name === "string" ? inv.args.tool_name : null;
        for (let i = curIdx; i < bucket.length; i++) {
          if (
            !usedLogIds.has(bucket[i].call_log_id) &&
            (!targetTool || bucket[i].tool_name === targetTool)
          ) {
            matchedLog = bucket[i];
            stageCursor[stage] = i + 1;
            break;
          }
        }
      } else if (curIdx < bucket.length) {
        matchedLog = bucket[curIdx];
        stageCursor[stage] = curIdx + 1;
      }

      if (matchedLog) {
        usedLogIds.add(matchedLog.call_log_id);
      }

      let pendingInterrupt: ParsedInterrupt | undefined;
      if (stage === "call" && inv.status === "pending") {
        const targetTool =
          typeof inv.args.tool_name === "string" ? inv.args.tool_name : null;
        pendingInterrupt = activeTurnInterrupts.find(
          (intr) =>
            !usedInterruptIds.has(intr.id) &&
            (!targetTool || intr.toolName === targetTool),
        );
        if (pendingInterrupt) {
          usedInterruptIds.add(pendingInterrupt.id);
        }
      }

      steps.push({
        key: `inv-${inv.id}`,
        stage,
        toolCallName: inv.name,
        invocation: inv,
        logStep: matchedLog,
        pendingInterrupt,
      });
    }

    // 补充未在消息中出现但存在于 call_log 中的记录（例如网关重试或刷新状态）
    for (const logStep of logs) {
      if (!usedLogIds.has(logStep.call_log_id)) {
        steps.push({
          key: `log-${logStep.call_log_id}`,
          stage: logStep.stage,
          toolCallName: toolNameFromStage(logStep.stage),
          logStep,
        });
      }
    }

    // 补充尚未配对到 tool_call 的待审批中断
    for (const intr of activeTurnInterrupts) {
      if (!usedInterruptIds.has(intr.id)) {
        steps.push({
          key: `intr-${intr.id}`,
          stage: "call",
          toolCallName: "call_tool",
          pendingInterrupt: intr,
        });
      }
    }

    return steps;
  }, [turn, traceData, pendingInterrupts]);

  // 本轮实际被 describe_tool / call_tool 选中的目标工具名集合
  const selectedToolNames = useMemo(() => {
    const names = new Set<string>();
    for (const s of mergedSteps) {
      if (s.stage === "describe" || s.stage === "call") {
        const t =
          s.logStep?.tool_name ??
          s.pendingInterrupt?.toolName ??
          (typeof s.invocation?.args.tool_name === "string"
            ? s.invocation.args.tool_name
            : null);
        if (t) names.add(t);
      }
    }
    return names;
  }, [mergedSteps]);

  // 聚合三层缓存状态与 invalidated_tags
  const cacheSummary = useMemo(() => {
    const logs = traceData?.steps ?? [];
    const metaValues = logs
      .map((s) => s.cache_layers?.meta_cache_hit)
      .filter((v): v is boolean => typeof v === "boolean");
    const searchValues = logs
      .map((s) => s.cache_layers?.search_cache_hit)
      .filter((v): v is boolean => typeof v === "boolean");
    const callSteps = logs.filter((s) => s.stage === "call");
    const resultValues = callSteps
      .map((s) => s.cache_layers?.result_cache_hit)
      .filter((v): v is boolean => typeof v === "boolean");

    const invalidatedTags = Array.from(
      new Set(
        logs.flatMap((s) => s.cache_layers?.invalidated_tags ?? []).filter(Boolean),
      ),
    );

    const metaState: "hit" | "miss" | "none" =
      metaValues.length === 0
        ? "none"
        : metaValues.some(Boolean)
          ? "hit"
          : "miss";
    const searchState: "hit" | "miss" | "none" =
      searchValues.length === 0
        ? "none"
        : searchValues.some(Boolean)
          ? "hit"
          : "miss";
    const resultState: "hit" | "miss" | "disabled" | "none" =
      callSteps.length === 0
        ? "none"
        : resultValues.some(Boolean)
          ? "hit"
          : resultValues.length > 0
            ? "miss"
            : "disabled";

    return { metaState, searchState, resultState, invalidatedTags };
  }, [traceData]);

  // 聚合分段耗时与 Token 统计
  const timingSummary = useMemo(() => {
    const logs = traceData?.steps ?? [];
    const searchStepsWithTimings = logs.filter(
      (s) => s.stage === "search" && s.timings_ms,
    );
    const sumField = (key: "embed_ms" | "dense_ms" | "bm25_ms" | "rerank_ms" | "total_ms") => {
      if (searchStepsWithTimings.length === 0) return null;
      return searchStepsWithTimings.reduce(
        (acc, s) => acc + Number(s.timings_ms?.[key] ?? 0),
        0,
      );
    };
    const totalLatency =
      logs.length > 0
        ? logs.reduce((acc, s) => acc + Number(s.latency_ms ?? 0), 0)
        : null;

    return {
      embed_ms: sumField("embed_ms"),
      dense_ms: sumField("dense_ms"),
      bm25_ms: sumField("bm25_ms"),
      rerank_ms: sumField("rerank_ms"),
      total_ms: totalLatency ?? sumField("total_ms"),
    };
  }, [traceData]);

  const selfHealCount = useMemo(() => {
    return mergedSteps.filter(
      (s) =>
        s.stage === "call" &&
        (s.logStep?.status === "schema_version_mismatch" ||
          s.invocation?.parsedResult?.error_type === "schema_version_mismatch"),
    ).length;
  }, [mergedSteps]);

  return (
    <aside
      data-testid="trace-panel"
      className="flex h-full min-h-0 flex-col rounded-xl border border-[#E8E5DF] bg-white overflow-hidden"
    >
      {/* 头部 */}
      <div className="flex items-center justify-between gap-2 border-b border-[#EFECE5] px-4 py-3">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <Layers className="h-4 w-4 shrink-0 text-[#57524A]" />
            <h2 className="text-sm font-semibold text-[#1F1E1C]">
              本轮调用追踪
            </h2>
          </div>
          <div className="mt-0.5 flex items-center gap-1.5 text-[11px] text-[#8A8479]">
            <span>trace_id:</span>
            <code
              data-testid="trace-id-text"
              className="truncate font-mono text-[#57524A]"
            >
              {traceId ?? "—"}
            </code>
            {traceId && (
              <button
                type="button"
                onClick={handleCopyTrace}
                title="复制 trace_id"
                className="rounded p-0.5 text-[#8A8479] hover:bg-[#F5F3EE] hover:text-[#1F1E1C] cursor-pointer"
              >
                {copiedTrace ? (
                  <Check className="h-3 w-3 text-[#1E7A4C]" />
                ) : (
                  <Copy className="h-3 w-3" />
                )}
              </button>
            )}
          </div>
        </div>

        <button
          type="button"
          onClick={onRefreshTrace}
          disabled={!traceId || isTraceLoading}
          title="从 PG call_log 刷新本轮追踪"
          className="rounded-md p-1.5 text-[#7A746A] hover:bg-[#F5F3EE] hover:text-[#1F1E1C] disabled:opacity-40 cursor-pointer"
        >
          <RefreshCw className={cn("h-3.5 w-3.5", isTraceLoading && "animate-spin")} />
        </button>
      </div>

      {/* Tabs */}
      <Tabs
        value={activeTab}
        onValueChange={(v) => setActiveTab(v as "chain" | "events" | "json")}
        className="flex min-h-0 flex-1 flex-col"
      >
        <div className="px-4 pt-2.5">
          <TabsList className="w-full">
            <TabsTrigger value="chain" className="text-xs pb-2">
              调用链
            </TabsTrigger>
            <TabsTrigger value="events" className="text-xs pb-2">
              事件日志 ({traceData?.count ?? 0})
            </TabsTrigger>
            <TabsTrigger value="json" className="text-xs pb-2">
              原始 JSON
            </TabsTrigger>
          </TabsList>
        </div>

        {traceError ? (
          <div className="px-4 pt-3">
            <ErrorAlert error={traceError} title="查询 call_log 追踪失败" />
          </div>
        ) : null}

        {/* Tab 1: 调用链 + 三层缓存 + 耗时统计 */}
        <TabsContent
          value="chain"
          className="mt-0 flex min-h-0 flex-1 flex-col overflow-y-auto px-4 py-3.5 space-y-4"
        >
          {!traceId && !turn ? (
            <div className="flex flex-1 flex-col items-center justify-center py-12 text-center text-xs text-[#8A8479]">
              发起对话或点击左侧历史轮次，即可在此查看三工具调用链、三层缓存与分段耗时。
            </div>
          ) : (
            <>
              {/* 三工具调用步骤 */}
              {mergedSteps.length === 0 ? (
                <div className="rounded-lg border border-dashed border-[#E4DFD5] bg-[#FAF9F6] px-4 py-6 text-center text-xs text-[#7A746A]">
                  {isTraceLoading ? (
                    <span className="inline-flex items-center gap-1.5">
                      <Loader2 className="h-3.5 w-3.5 animate-spin" />
                      正在查询本轮工具调用记录...
                    </span>
                  ) : (
                    "本轮未触发网关工具调用（模型直接回复）。"
                  )}
                </div>
              ) : (
                <div className="space-y-3">
                  {mergedSteps.map((step, idx) => (
                    <StepCard
                      key={step.key}
                      index={idx + 1}
                      step={step}
                      selectedToolNames={selectedToolNames}
                      selfHealCount={selfHealCount}
                    />
                  ))}
                </div>
              )}

              {/* 三层缓存命中条 */}
              <div
                data-testid="cache-layers-box"
                className="rounded-xl border border-[#EAE5DC] bg-[#FCFBFA] p-3 space-y-2.5"
              >
                <div className="flex items-center gap-1.5 text-xs font-semibold text-[#1F1E1C]">
                  <Database className="h-3.5 w-3.5 text-[#6A665E]" />
                  <span>三层缓存</span>
                </div>

                <div className="grid grid-cols-3 gap-2 text-[11px]">
                  <CachePill
                    label="① 元数据"
                    state={cacheSummary.metaState}
                    hitText="HIT"
                    missText="MISS"
                    noneText="未触发"
                  />
                  <CachePill
                    label="② 检索"
                    state={cacheSummary.searchState}
                    hitText="HIT"
                    missText="MISS"
                    noneText="未触发"
                  />
                  <CachePill
                    label="③ 结果"
                    state={cacheSummary.resultState}
                    hitText="HIT"
                    missText="MISS"
                    disabledText="不可缓存"
                    noneText="未执行"
                  />
                </div>

                {/* 写后标签失效明细 */}
                <InvalidatedTagsSection tags={cacheSummary.invalidatedTags} />
              </div>

              {/* 耗时与 Token 统计 */}
              <div
                data-testid="timings-box"
                className="rounded-xl border border-[#EAE5DC] bg-[#FCFBFA] p-3 space-y-2"
              >
                <div className="flex items-center gap-1.5 text-xs font-semibold text-[#1F1E1C]">
                  <Clock className="h-3.5 w-3.5 text-[#6A665E]" />
                  <span>耗时统计 (本轮)</span>
                </div>

                <div className="overflow-hidden rounded-lg border border-[#ECE8E0] bg-white">
                  <table className="w-full text-xs">
                    <tbody className="divide-y divide-[#F2EFE8]">
                      <tr>
                        <td className="bg-[#FAF9F6] px-2.5 py-1.5 font-medium text-[#57524A]">
                          embed
                        </td>
                        <td className="px-2.5 py-1.5 font-mono text-[#1F1E1C]">
                          {formatMs(timingSummary.embed_ms)}
                        </td>
                        <td className="bg-[#FAF9F6] px-2.5 py-1.5 font-medium text-[#57524A]">
                          rerank
                        </td>
                        <td className="px-2.5 py-1.5 font-mono text-[#1F1E1C]">
                          {formatMs(timingSummary.rerank_ms)}
                        </td>
                      </tr>
                      <tr>
                        <td className="bg-[#FAF9F6] px-2.5 py-1.5 font-medium text-[#57524A]">
                          dense
                        </td>
                        <td className="px-2.5 py-1.5 font-mono text-[#1F1E1C]">
                          {formatMs(timingSummary.dense_ms)}
                        </td>
                        <td className="bg-[#FAF9F6] px-2.5 py-1.5 font-medium text-[#57524A]">
                          total
                        </td>
                        <td className="px-2.5 py-1.5 font-mono font-semibold text-[#1F1E1C]">
                          {formatMs(timingSummary.total_ms)}
                        </td>
                      </tr>
                      <tr>
                        <td className="bg-[#FAF9F6] px-2.5 py-1.5 font-medium text-[#57524A]">
                          bm25
                        </td>
                        <td className="px-2.5 py-1.5 font-mono text-[#1F1E1C]">
                          {formatMs(timingSummary.bm25_ms)}
                        </td>
                        <td className="bg-[#FAF9F6] px-2.5 py-1.5 font-medium text-[#57524A]">
                          Token
                        </td>
                        <td className="px-2.5 py-1.5 font-mono text-[#1F1E1C]">
                          {turn && turn.tokenUsage.totalTokens > 0
                            ? `${turn.tokenUsage.inputTokens.toLocaleString()} 输入 / ${turn.tokenUsage.outputTokens.toLocaleString()} 输出`
                            : "—"}
                        </td>
                      </tr>
                    </tbody>
                  </table>
                </div>
              </div>
            </>
          )}
        </TabsContent>

        {/* Tab 2: 事件日志 */}
        <TabsContent
          value="events"
          className="mt-0 flex-1 min-h-0 overflow-y-auto px-4 py-3.5 space-y-2.5"
        >
          {!traceData || traceData.steps.length === 0 ? (
            <div className="rounded-lg border border-dashed border-[#E4DFD5] bg-[#FAF9F6] px-4 py-8 text-center text-xs text-[#8A8479]">
              暂无 PG call_log 事件记录
            </div>
          ) : (
            traceData.steps.map((s) => {
              const badge = statusBadge(s.status, false);
              return (
                <div
                  key={s.call_log_id}
                  className="rounded-lg border border-[#EAE5DC] bg-[#FCFBFA] p-3 text-xs space-y-1.5"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-1.5">
                      <Activity className="h-3.5 w-3.5 text-[#7A746A]" />
                      <span className="font-mono font-semibold text-[#1F1E1C]">
                        {toolNameFromStage(s.stage)}
                      </span>
                      {s.tool_name && (
                        <span className="font-mono text-[#57524A]">
                          → {s.tool_name}
                        </span>
                      )}
                      <Badge variant={badge.variant} className="text-[10px]">
                        {badge.label}
                      </Badge>
                    </div>
                    <div className="flex items-center gap-2 font-mono text-[11px] text-[#7A746A]">
                      <span>{formatMs(s.latency_ms)}</span>
                      <span>{formatTime(s.created_at)}</span>
                    </div>
                  </div>
                  <div className="flex flex-wrap items-center gap-2 text-[11px] text-[#6A665E]">
                    {s.server_name && (
                      <span>
                        server: <code className="font-mono">{s.server_name}</code>
                      </span>
                    )}
                    <span>
                      user: <code className="font-mono">{s.user_id}</code> (
                      {s.user_roles.join(", ")})
                    </span>
                    {s.cache_layers?.search_cache_hit !== null && (
                      <span>
                        search_cache:{" "}
                        {s.cache_layers.search_cache_hit ? "HIT" : "MISS"}
                      </span>
                    )}
                    {s.cache_layers?.meta_cache_hit !== null && (
                      <span>
                        meta_cache:{" "}
                        {s.cache_layers.meta_cache_hit ? "HIT" : "MISS"}
                      </span>
                    )}
                    {s.cache_layers?.result_cache_hit !== null && (
                      <span>
                        result_cache:{" "}
                        {s.cache_layers.result_cache_hit ? "HIT" : "MISS"}
                      </span>
                    )}
                  </div>
                  {s.error_message && (
                    <div className="rounded bg-[#FDF0EE] px-2 py-1 font-mono text-[11px] text-[#B9382C] break-all">
                      {s.error_message}
                    </div>
                  )}
                </div>
              );
            })
          )}
        </TabsContent>

        {/* Tab 3: 原始 JSON */}
        <TabsContent
          value="json"
          className="mt-0 flex-1 min-h-0 overflow-y-auto px-4 py-3.5"
        >
          <JsonBlock
            maxHeightClass="max-h-none"
            data={{
              trace_id: traceId,
              call_log: traceData ?? null,
              tool_invocations:
                turn?.toolInvocations.map((inv) => ({
                  id: inv.id,
                  name: inv.name,
                  args: inv.args,
                  status: inv.status,
                  result: inv.parsedResult ?? inv.rawResultText,
                })) ?? [],
              pending_interrupts: turn?.isLatest
                ? pendingInterrupts.map((i) => ({
                    id: i.id,
                    toolName: i.toolName,
                    serverName: i.serverName,
                    category: i.category,
                    args: i.args,
                    description: i.description,
                  }))
                : [],
            }}
          />
        </TabsContent>
      </Tabs>
    </aside>
  );
}

function CachePill({
  label,
  state,
  hitText,
  missText,
  disabledText,
  noneText,
}: {
  label: string;
  state: "hit" | "miss" | "disabled" | "none";
  hitText: string;
  missText: string;
  disabledText?: string;
  noneText: string;
}) {
  const valueText =
    state === "hit"
      ? hitText
      : state === "miss"
        ? missText
        : state === "disabled"
          ? (disabledText ?? "不可缓存")
          : noneText;

  return (
    <div
      className={cn(
        "flex items-center justify-center gap-1 rounded-lg border px-2 py-1.5 font-medium text-center",
        state === "hit"
          ? "border-[#BFE3CE] bg-[#ECF7F0] text-[#1E7A4C]"
          : state === "miss"
            ? "border-[#E4DFD5] bg-white text-[#57524A]"
            : "border-[#EAE5DC] bg-[#F6F4EF] text-[#8A8479]",
      )}
    >
      <span>{label}</span>
      <span>·</span>
      <span className="font-mono">{valueText}</span>
    </div>
  );
}

function InvalidatedTagsSection({ tags }: { tags: string[] }) {
  const [open, setOpen] = useState(tags.length > 0);
  const expanded = open || tags.length > 0;

  return (
    <div className="pt-0.5 text-[11px]">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="flex items-center gap-1.5 text-[#6A665E] hover:text-[#1F1E1C] cursor-pointer"
      >
        {expanded ? (
          <ChevronDown className="h-3.5 w-3.5" />
        ) : (
          <ChevronRight className="h-3.5 w-3.5" />
        )}
        <Tag className="h-3 w-3" />
        <span>
          写后标签失效 (invalidated_tags) ·{" "}
          {tags.length > 0 ? `${tags.length} 条` : "无"}
        </span>
      </button>

      {expanded && tags.length > 0 && (
        <div
          data-testid="invalidated-tags-list"
          className="mt-1.5 flex flex-wrap gap-1.5 pl-5"
        >
          {tags.map((tag) => (
            <code
              key={tag}
              className="rounded border border-[#F1DBB7] bg-[#FEF6EA] px-1.5 py-0.5 font-mono text-[10px] text-[#9E5A0E]"
            >
              {tag}
            </code>
          ))}
        </div>
      )}
    </div>
  );
}

function StepCard({
  index,
  step,
  selectedToolNames,
  selfHealCount,
}: {
  index: number;
  step: MergedChainStep;
  selectedToolNames: Set<string>;
  selfHealCount: number;
}) {
  const [collapsed, setCollapsed] = useState(false);
  const waitingApproval = Boolean(step.pendingInterrupt);
  const isRejected =
    step.stage === "call" &&
    !step.logStep &&
    !waitingApproval &&
    Boolean(step.invocation?.resultMessage) &&
    /reject|拒绝/i.test(step.invocation?.rawResultText ?? "");
  const effectiveStatus = isRejected
    ? "rejected"
    : (step.logStep?.status ??
      step.invocation?.status ??
      (waitingApproval ? "pending" : "ok"));
  const badge = statusBadge(effectiveStatus, waitingApproval);

  const circleColor = waitingApproval
    ? "border-[#E5B870] bg-[#FEF6EA] text-[#A86214]"
    : badge.variant === "success"
      ? "border-[#B5DEC6] bg-[#ECF7F0] text-[#1E7A4C]"
      : badge.variant === "danger"
        ? "border-[#F0C8C3] bg-[#FDF0EE] text-[#B9382C]"
        : "border-[#DDD7CB] bg-[#F6F4EF] text-[#57524A]";

  return (
    <div className="rounded-xl border border-[#EAE5DC] bg-white overflow-hidden">
      {/* 步骤头 */}
      <button
        type="button"
        onClick={() => setCollapsed((v) => !v)}
        className="flex w-full items-center justify-between gap-2 px-3 py-2.5 text-left hover:bg-[#FAF9F6] cursor-pointer"
      >
        <div className="flex min-w-0 items-center gap-2">
          <span
            className={cn(
              "inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-full border font-mono text-[11px] font-semibold",
              circleColor,
            )}
          >
            {index}
          </span>
          <span className="font-mono text-xs font-semibold text-[#1F1E1C]">
            {step.toolCallName}
          </span>
          <Badge variant={badge.variant} className="text-[10px] px-1.5 py-0">
            {badge.label}
          </Badge>
          {step.logStep && (
            <span className="font-mono text-[11px] text-[#7A746A]">
              耗时 {formatMs(step.logStep.latency_ms)}
            </span>
          )}
        </div>
        {collapsed ? (
          <ChevronRight className="h-3.5 w-3.5 shrink-0 text-[#8A8479]" />
        ) : (
          <ChevronDown className="h-3.5 w-3.5 shrink-0 text-[#8A8479]" />
        )}
      </button>

      {!collapsed && (
        <div className="border-t border-[#F0EDE6] px-3 py-2.5 text-xs">
          {step.stage === "search" ? (
            <SearchStepBody step={step} selectedToolNames={selectedToolNames} />
          ) : step.stage === "describe" ? (
            <DescribeStepBody step={step} />
          ) : (
            <CallStepBody step={step} selfHealCount={selfHealCount} />
          )}
        </div>
      )}
    </div>
  );
}

function SearchStepBody({
  step,
  selectedToolNames,
}: {
  step: MergedChainStep;
  selectedToolNames: Set<string>;
}) {
  const [showCategories, setShowCategories] = useState(false);
  const [showDiagnostics, setShowDiagnostics] = useState(false);

  const req = step.logStep?.request_payload ?? step.invocation?.args ?? {};
  const parsed = step.invocation?.parsedResult;
  const rs = step.logStep?.response_summary;

  const groupedTools =
    parsed?.grouped_tools && typeof parsed.grouped_tools === "object"
      ? (parsed.grouped_tools as Record<string, Array<Record<string, unknown>>>)
      : null;

  const emptyRecall = Boolean(parsed?.empty_recall ?? rs?.empty_recall ?? false);
  const availableCategories = Array.isArray(parsed?.available_categories)
    ? (parsed.available_categories as Array<{ category?: string; tool_count?: number }>)
    : [];

  const diagnostics = step.logStep?.diagnostics ?? [];

  // 当只有 call_log（尚未有 parsedResult）时，退化显示 matched_tools
  const fallbackMatchedTools = Array.isArray(rs?.matched_tools)
    ? (rs.matched_tools as string[])
    : [];

  return (
    <div className="space-y-2.5">
      <div className="grid grid-cols-1 gap-2.5 xl:grid-cols-2">
        {/* 输入参数 */}
        <div className="space-y-1">
          <div className="text-[11px] font-medium text-[#6A665E]">输入参数</div>
          <div className="overflow-hidden rounded-lg border border-[#ECE8E0]">
            <table className="w-full text-[11px]">
              <tbody className="divide-y divide-[#F2EFE8]">
                {(["task", "entity", "action", "category"] as const).map((k) => (
                  <tr key={k}>
                    <td className="w-16 bg-[#FAF9F6] px-2 py-1 font-mono text-[#57524A]">
                      {k}
                    </td>
                    <td className="px-2 py-1 text-[#1F1E1C] break-all">
                      {req[k] !== undefined && req[k] !== null && String(req[k]) !== ""
                        ? String(req[k])
                        : "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>

        {/* 检索结果 */}
        <div className="space-y-1">
          <div className="text-[11px] font-medium text-[#6A665E]">
            检索结果
            {groupedTools && Object.keys(groupedTools).length > 0
              ? ` (${Object.keys(groupedTools).join(", ")})`
              : ""}
          </div>
          <div className="overflow-hidden rounded-lg border border-[#ECE8E0]">
            {groupedTools && Object.keys(groupedTools).length > 0 ? (
              <table className="w-full text-[11px]">
                <thead className="border-b border-[#ECE8E0] bg-[#FAF9F6] text-[#6A665E]">
                  <tr>
                    <th className="px-2 py-1 text-left font-medium">工具</th>
                    <th className="px-2 py-1 text-right font-medium">Rerank</th>
                    <th className="px-2 py-1 text-center font-medium">选择</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[#F2EFE8]">
                  {Object.values(groupedTools)
                    .flat()
                    .map((item) => {
                      const tname = String(item.tool_name ?? "");
                      const score =
                        typeof item.score === "number" ? item.score : null;
                      const picked = selectedToolNames.has(tname);
                      return (
                        <tr key={tname}>
                          <td className="px-2 py-1 font-mono text-[#1F1E1C] break-all">
                            {tname}
                          </td>
                          <td className="px-2 py-1 text-right font-mono text-[#4D4942]">
                            {score !== null ? formatNum(score, 3) : "—"}
                          </td>
                          <td className="px-2 py-1 text-center">
                            {picked ? (
                              <Check className="mx-auto h-3.5 w-3.5 text-[#1E7A4C]" />
                            ) : null}
                          </td>
                        </tr>
                      );
                    })}
                </tbody>
              </table>
            ) : fallbackMatchedTools.length > 0 ? (
              <div className="p-2 flex flex-wrap gap-1">
                {fallbackMatchedTools.map((tname) => (
                  <code
                    key={tname}
                    className="rounded bg-[#F5F3EE] px-1.5 py-0.5 font-mono text-[10px] text-[#1F1E1C]"
                  >
                    {tname}
                  </code>
                ))}
              </div>
            ) : (
              <div className="px-2.5 py-3 text-center text-[11px] text-[#8A8479]">
                {emptyRecall ? "未召回匹配工具" : "等待召回结果..."}
              </div>
            )}
          </div>
        </div>
      </div>

      {/* empty_recall + available_categories + diagnostics */}
      <div className="flex flex-wrap items-center gap-2 text-[11px]">
        <span
          className={cn(
            "rounded border px-1.5 py-0.5 font-mono",
            emptyRecall
              ? "border-[#F1DBB7] bg-[#FEF6EA] text-[#A86214]"
              : "border-[#E4DFD5] bg-[#F7F5F0] text-[#57524A]",
          )}
        >
          empty_recall={String(emptyRecall)}
        </span>

        {availableCategories.length > 0 && (
          <button
            type="button"
            onClick={() => setShowCategories((v) => !v)}
            data-testid="available-categories-toggle"
            className="inline-flex items-center gap-1 rounded border border-[#E4DFD5] bg-white px-1.5 py-0.5 font-mono text-[#4D4942] hover:bg-[#F5F3EE] cursor-pointer"
          >
            <span>available_categories ({availableCategories.length})</span>
            {showCategories ? (
              <ChevronDown className="h-3 w-3" />
            ) : (
              <ChevronRight className="h-3 w-3" />
            )}
          </button>
        )}

        {diagnostics.length > 0 && (
          <button
            type="button"
            onClick={() => setShowDiagnostics((v) => !v)}
            className="inline-flex items-center gap-1 rounded border border-[#E4DFD5] bg-white px-1.5 py-0.5 text-[#4D4942] hover:bg-[#F5F3EE] cursor-pointer"
          >
            <span>diagnostics 候选诊断 ({diagnostics.length})</span>
            {showDiagnostics ? (
              <ChevronDown className="h-3 w-3" />
            ) : (
              <ChevronRight className="h-3 w-3" />
            )}
          </button>
        )}
      </div>

      {showCategories && availableCategories.length > 0 && (
        <div className="flex flex-wrap gap-1.5 rounded-lg border border-[#ECE8E0] bg-[#FAF9F6] p-2">
          {availableCategories.map((c, i) => (
            <span
              key={c.category ?? i}
              className="rounded border border-[#E4DFD5] bg-white px-2 py-0.5 font-mono text-[10px] text-[#3D3A35]"
            >
              {c.category} ({c.tool_count ?? 0})
            </span>
          ))}
        </div>
      )}

      {showDiagnostics && diagnostics.length > 0 && (
        <div className="overflow-x-auto rounded-lg border border-[#ECE8E0]">
          <table className="w-full text-[10px] font-mono">
            <thead className="border-b border-[#ECE8E0] bg-[#FAF9F6] text-[#6A665E]">
              <tr>
                <th className="px-2 py-1 text-left">tool_name</th>
                <th className="px-2 py-1 text-right">dense</th>
                <th className="px-2 py-1 text-right">bm25</th>
                <th className="px-2 py-1 text-right">rerank</th>
                <th className="px-2 py-1 text-left">状态 / drop_reason</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-[#F2EFE8]">
              {diagnostics.map((d) => (
                <tr
                  key={d.tool_name}
                  className={d.selected ? "bg-[#F4FBF6]" : ""}
                >
                  <td className="px-2 py-1 text-[#1F1E1C]">{d.tool_name}</td>
                  <td className="px-2 py-1 text-right text-[#57524A]">
                    {d.dense_score !== null ? formatNum(d.dense_score, 3) : "—"}
                  </td>
                  <td className="px-2 py-1 text-right text-[#57524A]">
                    {d.bm25_score !== null ? formatNum(d.bm25_score, 2) : "—"}
                  </td>
                  <td className="px-2 py-1 text-right text-[#57524A]">
                    {d.rerank_score !== null ? formatNum(d.rerank_score, 3) : "—"}
                  </td>
                  <td className="px-2 py-1">
                    {d.selected ? (
                      <span className="text-[#1E7A4C]">selected</span>
                    ) : (
                      <span className="text-[#A86214]">
                        {d.drop_reason ?? "dropped"}
                      </span>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

function DescribeStepBody({ step }: { step: MergedChainStep }) {
  const [showSchema, setShowSchema] = useState(false);

  const req = step.logStep?.request_payload ?? step.invocation?.args ?? {};
  const parsed = step.invocation?.parsedResult;
  const rs = step.logStep?.response_summary;

  const toolName = String(
    step.logStep?.tool_name ?? parsed?.tool_name ?? req.tool_name ?? "—",
  );
  const schemaVersion =
    typeof parsed?.schema_version === "string" ? parsed.schema_version : "—";
  const sections =
    parsed?.sections && typeof parsed.sections === "object"
      ? (parsed.sections as Record<string, unknown>)
      : null;

  const sectionNames = sections
    ? Object.keys(sections)
    : Array.isArray(rs?.returned_sections)
      ? (rs.returned_sections as string[])
      : [];

  const schemaObj =
    sections?.schema && typeof sections.schema === "object"
      ? (sections.schema as Record<string, unknown>)
      : null;
  const requiredFields = Array.isArray(schemaObj?.required)
    ? (schemaObj.required as string[])
    : [];
  const constraints = Array.isArray(sections?.constraints)
    ? (sections.constraints as string[])
    : [];

  return (
    <div className="space-y-2.5">
      <div className="overflow-hidden rounded-lg border border-[#ECE8E0]">
        <table className="w-full text-[11px]">
          <tbody className="divide-y divide-[#F2EFE8]">
            <tr>
              <td className="w-28 bg-[#FAF9F6] px-2.5 py-1.5 font-mono text-[#57524A]">
                tool_name
              </td>
              <td className="px-2.5 py-1.5 font-mono font-medium text-[#1F1E1C]">
                {toolName}
              </td>
            </tr>
            <tr>
              <td className="bg-[#FAF9F6] px-2.5 py-1.5 font-mono text-[#57524A]">
                schema_version
              </td>
              <td className="px-2.5 py-1.5 font-mono text-[#1F1E1C]">
                {schemaVersion}
              </td>
            </tr>
            {requiredFields.length > 0 && (
              <tr>
                <td className="bg-[#FAF9F6] px-2.5 py-1.5 font-mono text-[#57524A]">
                  required
                </td>
                <td className="px-2.5 py-1.5 font-mono text-[#1F1E1C]">
                  {requiredFields.join(", ")}
                </td>
              </tr>
            )}
            <tr>
              <td className="bg-[#FAF9F6] px-2.5 py-1.5 font-mono text-[#57524A]">
                sections
              </td>
              <td className="px-2.5 py-1.5">
                <div className="flex flex-wrap gap-1">
                  {sectionNames.length > 0 ? (
                    sectionNames.map((sec) => (
                      <span
                        key={sec}
                        className="rounded border border-[#E4DFD5] bg-[#F7F5F0] px-1.5 py-0.5 font-mono text-[10px] text-[#3D3A35]"
                      >
                        {sec}
                      </span>
                    ))
                  ) : (
                    <span className="text-[#8A8479]">—</span>
                  )}
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      {constraints.length > 0 && (
        <div className="rounded-lg border border-[#ECE8E0] bg-[#FAF9F6] px-2.5 py-2 space-y-1">
          <div className="text-[11px] font-medium text-[#57524A]">constraints</div>
          <ul className="list-disc pl-4 space-y-0.5 text-[11px] text-[#4D4942]">
            {constraints.map((c, idx) => (
              <li key={idx}>{c}</li>
            ))}
          </ul>
        </div>
      )}

      {sections && (
        <div>
          <button
            type="button"
            onClick={() => setShowSchema((v) => !v)}
            className="inline-flex items-center gap-1 text-[11px] font-medium text-[#245C94] hover:underline cursor-pointer"
          >
            {showSchema ? (
              <ChevronDown className="h-3.5 w-3.5" />
            ) : (
              <ChevronRight className="h-3.5 w-3.5" />
            )}
            <span>{showSchema ? "收起 Schema / sections" : "展开完整 Schema / sections"}</span>
          </button>
          {showSchema && <JsonBlock data={sections} className="mt-1.5" maxHeightClass="max-h-56" />}
        </div>
      )}
    </div>
  );
}

function CallStepBody({
  step,
  selfHealCount,
}: {
  step: MergedChainStep;
  selfHealCount: number;
}) {
  const [showResult, setShowResult] = useState(false);

  const req = step.logStep?.request_payload ?? step.invocation?.args ?? {};
  const parsed = step.invocation?.parsedResult;
  const serverName =
    step.logStep?.server_name ?? step.pendingInterrupt?.serverName ?? null;
  const toolName =
    step.logStep?.tool_name ??
    step.pendingInterrupt?.toolName ??
    (typeof req.tool_name === "string" ? req.tool_name : "—");
  const isMismatch =
    step.logStep?.status === "schema_version_mismatch" ||
    parsed?.error_type === "schema_version_mismatch";

  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-2 text-[11px]">
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="text-[#7A746A]">目标工具:</span>
          <code className="rounded bg-[#F3EFE8] px-1.5 py-0.5 font-mono font-medium text-[#1F1E1C]">
            {toolName}
          </code>
        </div>
        {serverName && (
          <div className="font-mono text-[#57524A]">
            路由: {serverName}
          </div>
        )}
      </div>

      {step.pendingInterrupt ? (
        <div className="flex items-center gap-1.5 rounded-lg border border-[#F1DBB7] bg-[#FEF6EA] px-2.5 py-2 text-[11px] text-[#9E5A0E]">
          <Clock className="h-3.5 w-3.5 shrink-0" />
          <span>尚未执行下游，等待左侧人工审批确认。</span>
        </div>
      ) : null}

      {isMismatch && (
        <div className="flex items-start gap-1.5 rounded-lg border border-[#F1DBB7] bg-[#FEF6EA] px-2.5 py-2 text-[11px] text-[#9E5A0E]">
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          <span>
            触发 schema_version_mismatch 版本校验，Agent 已按网关提示重载 Schema 自愈重试（本轮自愈事件: {selfHealCount}）。
          </span>
        </div>
      )}

      {step.logStep?.error_message && (
        <div className="flex items-start gap-1.5 rounded-lg border border-[#F0C8C3] bg-[#FDF0EE] px-2.5 py-2 font-mono text-[11px] text-[#B9382C] break-all">
          <XCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          <span>{step.logStep.error_message}</span>
        </div>
      )}

      {step.invocation?.resultMessage && !step.pendingInterrupt && (
        <div>
          <button
            type="button"
            onClick={() => setShowResult((v) => !v)}
            className="inline-flex items-center gap-1 text-[11px] font-medium text-[#245C94] hover:underline cursor-pointer"
          >
            {showResult ? (
              <ChevronDown className="h-3.5 w-3.5" />
            ) : (
              <ChevronRight className="h-3.5 w-3.5" />
            )}
            <span>
              {showResult ? "收起下游返回结果" : "查看下游返回结果"}
            </span>
          </button>
          {showResult && (
            <JsonBlock
              data={parsed ?? step.invocation.rawResultText}
              className="mt-1.5"
              maxHeightClass="max-h-56"
            />
          )}
        </div>
      )}

      {!step.invocation?.resultMessage &&
        step.logStep &&
        step.logStep.status === "ok" && (
          <div className="flex items-center gap-1.5 text-[11px] text-[#1E7A4C]">
            <CheckCircle2 className="h-3.5 w-3.5" />
            <span>下游调用成功并已写入 call_log</span>
          </div>
        )}
    </div>
  );
}
