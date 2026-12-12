import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  ArrowRight,
  CheckCircle2,
  Cpu,
  Download,
  Loader2,
  Lock,
  Plus,
  RefreshCw,
  Rocket,
  SlidersHorizontal,
  XCircle,
} from "lucide-react";
import { Link, useSearchParams } from "react-router-dom";
import { toast } from "sonner";
import {
  governanceApi,
  type GateJobResult,
  type PromoteResponse,
  type ReleaseBatchDetail,
  type ReleaseEvalRun,
  type SyncJobResult,
  type SyncToolDetail,
} from "@/api/governance";
import { ApiError, formatApiError } from "@/api/client";
import { subscribeJobEvents, type JobSseEvent } from "@/api/sse";
import { cn, formatMs, formatTime } from "@/lib/utils";
import { ErrorAlert } from "@/components/ErrorAlert";
import { ServerFormDialog } from "@/components/ServerFormDialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input, NativeSelect } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { EvalSetEditor } from "./EvalSetEditor";
import { GateDashboard } from "./GateDashboard";
import { StepBar, type StepId, type StepVisualState } from "./StepBar";
import { ToolReviewDrawer } from "./ToolReviewDrawer";

const ROLE_PRESETS = ["admin", "analyst", "common"] as const;

const BATCH_STATUS_LABELS: Record<string, string> = {
  syncing: "同步中",
  no_change: "无变更",
  staged: "待评测/待发布",
  published: "已发布",
  failed: "执行失败",
};

function evalRunToGateResult(run: ReleaseEvalRun | null | undefined): GateJobResult | null {
  if (!run) return null;
  return {
    mode: "gate",
    eval_run_id: run.eval_run_id,
    release_id: run.release_id,
    run_kind: run.run_kind,
    is_release_eligible: run.is_release_eligible,
    ineligible_reasons: run.gate?.ineligible_reasons,
    index_version: run.index_version,
    baseline_version: run.baseline_version,
    baseline_summary: run.summary?.baseline_summary ?? null,
    retrieval_config: run.retrieval_config,
    inherited_case_count: run.summary?.inherited_case_count,
    added_case_count: run.summary?.added_case_count,
    added_tools: run.gate?.added_tools ?? [],
    summary: run.summary ?? {},
    results: run.results ?? [],
    extra_capture_summary: run.gate?.extra_capture_summary,
    gate: run.gate,
  };
}

function defaultStepForRelease(rel: ReleaseBatchDetail): StepId {
  if (rel.status === "published") return 5;
  if (rel.can_promote) return 5;
  if (rel.eval_running || rel.latest_eval || rel.interrupted_stage === "eval") return 4;
  if (rel.status === "staged" && rel.current_candidate_version) return 2;
  return 1;
}

const STATUS_LABELS: Record<string, string> = {
  added: "新增",
  updated: "更新",
  unchanged: "未变更",
  disabled_manual: "已停用",
  disabled_missing: "待禁用",
};

const MODE_LABELS: Record<string, string> = {
  rewrite_and_classify: "重写整理",
  classify_only_keep_raw: "保留原描述",
  reused_cached_rewrite: "复用历史",
  disabled_missing: "下游移除",
};

const STEP_TITLES: Record<StepId, string> = {
  1: "拉取工具",
  2: "描述整理",
  3: "待发预入库",
  4: "发布前评测",
  5: "发布上线",
};

export function GovernancePage() {
  const qc = useQueryClient();
  const [searchParams, setSearchParams] = useSearchParams();
  const selectedReleaseId = searchParams.get("release")?.trim() || null;

  const setReleaseParam = useCallback(
    (rid: string | null) => {
      const next = new URLSearchParams(searchParams);
      if (rid) next.set("release", rid);
      else next.delete("release");
      setSearchParams(next, { replace: true });
    },
    [searchParams, setSearchParams],
  );

  const [currentStep, setCurrentStep] = useState<StepId>(1);
  const [step2Tab, setStep2Tab] = useState<"review" | "eval">("review");
  const goToStep = useCallback((step: StepId) => setCurrentStep(step), []);
  const [showSyncOptions, setShowSyncOptions] = useState(false);

  const [serverDialogOpen, setServerDialogOpen] = useState(false);
  const [targetServerName, setTargetServerName] = useState<string>("");
  const [selectedRoles, setSelectedRoles] = useState<string[]>(["admin"]);
  const [disableMissing, setDisableMissing] = useState(false);
  const [forceSync, setForceSync] = useState(false);
  const [customEvalSetName, setCustomEvalSetName] = useState("");

  const [syncRunning, setSyncRunning] = useState(false);
  const [syncEvents, setSyncEvents] = useState<JobSseEvent[]>([]);
  const [syncError, setSyncError] = useState<string | null>(null);
  const [conflictJobId, setConflictJobId] = useState<string | null>(null);
  const [streamTools, setStreamTools] = useState<SyncToolDetail[]>([]);
  const [activeLlmTool, setActiveLlmTool] = useState<{ index: number; total: number; tool_name: string } | null>(null);
  const [reviewTool, setReviewTool] = useState<SyncToolDetail | null>(null);

  const [selectedEvalSetName, setSelectedEvalSetName] = useState<string>("");
  const [minCasesPerNewTool, setMinCasesPerNewTool] = useState<number>(2);
  const [maxMrrDrop, setMaxMrrDrop] = useState<number>(0.02);
  const [evalLimit, setEvalLimit] = useState<string>("");

  const [gateRunning, setGateRunning] = useState(false);
  const [gateEvents, setGateEvents] = useState<JobSseEvent[]>([]);
  const [gateError, setGateError] = useState<string | null>(null);
  const [baselineRunning, setBaselineRunning] = useState(false);
  const [keepRecentVersions, setKeepRecentVersions] = useState<number>(5);
  const [promoteReceipt, setPromoteReceipt] = useState<PromoteResponse | null>(null);

  const statusQuery = useQuery({ queryKey: ["system-status"], queryFn: governanceApi.getSystemStatus });
  const snapshotsQuery = useQuery({ queryKey: ["snapshots"], queryFn: governanceApi.listSnapshots });
  const baselinesQuery = useQuery({ queryKey: ["baselines"], queryFn: governanceApi.listBaselines });
  const releasesQuery = useQuery({ queryKey: ["releases"], queryFn: () => governanceApi.listReleases({ limit: 30 }) });
  const releaseDetailQuery = useQuery({
    queryKey: ["release", selectedReleaseId],
    queryFn: () => governanceApi.getRelease(selectedReleaseId!),
    enabled: Boolean(selectedReleaseId),
  });

  const releaseDetail = releaseDetailQuery.data ?? null;
  const activeIndexVersion = statusQuery.data?.active_index_version ?? null;
  const candidateVersion = releaseDetail?.current_candidate_version ?? "";
  const syncResult = (releaseDetail?.diff_summary && Object.keys(releaseDetail.diff_summary).length > 0
    ? (releaseDetail.diff_summary as SyncJobResult)
    : null);
  const liveTools = useMemo(
    () => (syncRunning && streamTools.length > 0 ? streamTools : syncResult?.tool_details ?? streamTools),
    [syncRunning, streamTools, syncResult],
  );
  const gateResult = useMemo(() => evalRunToGateResult(releaseDetail?.latest_eval), [releaseDetail?.latest_eval]);

  const activeBaseline = useMemo(() => {
    const list = baselinesQuery.data?.baselines ?? [];
    const targetVer = releaseDetail?.base_version || baselinesQuery.data?.active_index_version;
    return list.find((b) => targetVer && b.index_version === targetVer && b.has_baseline) ?? null;
  }, [baselinesQuery.data, releaseDetail?.base_version]);

  // 初次进入且无 ?release / ?server 时自动选中最近一条批次，实现刷新恢复
  useEffect(() => {
    if (selectedReleaseId || searchParams.get("server")) return;
    const latest = releasesQuery.data?.releases?.[0];
    if (latest) setReleaseParam(latest.release_id);
  }, [selectedReleaseId, searchParams, releasesQuery.data, setReleaseParam]);

  // 切换或恢复批次时同步目标服务名与默认步骤
  const hydratedReleaseRef = useRef<string | null>(null);
  useEffect(() => {
    if (!releaseDetail) return;
    setTargetServerName(releaseDetail.server_name);
    if (hydratedReleaseRef.current !== releaseDetail.release_id) {
      hydratedReleaseRef.current = releaseDetail.release_id;
      setPromoteReceipt(null);
      setSyncError(releaseDetail.status === "failed" ? releaseDetail.last_error : null);
      setGateError(releaseDetail.status === "staged" ? releaseDetail.last_error : null);
      setCurrentStep(defaultStepForRelease(releaseDetail));
    }
  }, [releaseDetail]);

  const syncUnsubRef = useRef<(() => void) | null>(null);
  const attachSyncJob = useCallback(
    (jobId: string, relId: string | null, silent = false) => {
      syncUnsubRef.current?.();
      setSyncRunning(true);
      setSyncError(null);
      setSyncEvents([]);
      setStreamTools([]);
      setActiveLlmTool(null);

      syncUnsubRef.current = subscribeJobEvents(jobId, {
        afterSeq: 0,
        onEvent: (ev) => {
          setSyncEvents((prev) => (prev.some((x) => x.seq === ev.seq) ? prev : [...prev, ev]));
          if (ev.event === "tool_llm_start") {
            setActiveLlmTool({
              index: Number(ev.payload.index ?? 0),
              total: Number(ev.payload.total ?? 0),
              tool_name: String(ev.payload.tool_name ?? ""),
            });
          } else if (ev.event === "tool_processed") {
            const detail = ev.payload.detail as SyncToolDetail | undefined;
            if (detail) {
              setStreamTools((prev) => {
                const idx = prev.findIndex((t) => t.tool_name === detail.tool_name);
                if (idx >= 0) {
                  const next = [...prev];
                  next[idx] = detail;
                  return next;
                }
                return [...prev, detail];
              });
            }
            setActiveLlmTool(null);
          }
        },
        onComplete: (payload) => {
          const res = payload as unknown as SyncJobResult;
          setSyncRunning(false);
          setActiveLlmTool(null);
          const effRid = res.release_id ?? relId;
          if (effRid) qc.invalidateQueries({ queryKey: ["release", effRid] });
          qc.invalidateQueries({ queryKey: ["releases"] });
          qc.invalidateQueries({ queryKey: ["snapshots"] });
          qc.invalidateQueries({ queryKey: ["tools"] });
          if (!silent) {
            toast.success(res.candidate_version ? `同步完成：${res.candidate_version}` : "同步完成：无工具变更");
          }
        },
        onJobError: (err) => {
          setSyncRunning(false);
          setActiveLlmTool(null);
          const msg = `${err.error_type ?? "Error"}: ${err.message ?? "同步失败"}`;
          setSyncError(msg);
          if (relId) qc.invalidateQueries({ queryKey: ["release", relId] });
          qc.invalidateQueries({ queryKey: ["releases"] });
          if (!silent) toast.error(msg);
        },
      });
    },
    [qc],
  );

  const gateUnsubRef = useRef<(() => void) | null>(null);
  const attachGateJob = useCallback(
    (jobId: string, relId: string | null, silent = false) => {
      gateUnsubRef.current?.();
      setGateRunning(true);
      setGateError(null);
      setGateEvents([]);

      gateUnsubRef.current = subscribeJobEvents(jobId, {
        afterSeq: 0,
        onEvent: (ev) => {
          setGateEvents((prev) => (prev.some((x) => x.seq === ev.seq) ? prev : [...prev, ev]));
        },
        onComplete: (payload) => {
          const res = payload as unknown as GateJobResult;
          setGateRunning(false);
          const effRid = res.release_id ?? relId;
          if (effRid) qc.invalidateQueries({ queryKey: ["release", effRid] });
          qc.invalidateQueries({ queryKey: ["releases"] });
          if (!silent) {
            if (res.gate?.passed && res.is_release_eligible) toast.success(`正式评测通过：${res.index_version}`);
            else if (res.gate?.passed) toast.warning(`调试评测通过（不可发布）：${res.index_version}`);
            else toast.error(`评测阻断 (BLOCK)：${res.index_version}`);
          }
        },
        onJobError: (err) => {
          setGateRunning(false);
          const msg = `${err.error_type ?? "Error"}: ${err.message ?? "评测失败"}`;
          setGateError(msg);
          if (relId) qc.invalidateQueries({ queryKey: ["release", relId] });
          qc.invalidateQueries({ queryKey: ["releases"] });
          if (!silent) toast.error(msg);
        },
      });
    },
    [qc],
  );

  const baseUnsubRef = useRef<(() => void) | null>(null);
  const attachBaselineJob = useCallback(
    (jobId: string) => {
      baseUnsubRef.current?.();
      setBaselineRunning(true);
      baseUnsubRef.current = subscribeJobEvents(jobId, {
        afterSeq: 0,
        onEvent: () => {},
        onComplete: () => {
          setBaselineRunning(false);
          qc.invalidateQueries({ queryKey: ["baselines"] });
          qc.invalidateQueries({ queryKey: ["snapshots"] });
          if (selectedReleaseId) qc.invalidateQueries({ queryKey: ["release", selectedReleaseId] });
          toast.success("正式基线已生成并绑定至 PostgreSQL");
        },
        onJobError: (err) => {
          setBaselineRunning(false);
          toast.error(`基线生成失败：${err.message ?? ""}`);
        },
      });
    },
    [qc, selectedReleaseId],
  );

  // 刷新后若后端该批次仍有运行中任务，自动恢复 SSE 订阅
  const attachedJobsRef = useRef<Set<string>>(new Set());
  useEffect(() => {
    if (releaseDetail?.sync_running && releaseDetail.sync_job_id && !attachedJobsRef.current.has(releaseDetail.sync_job_id)) {
      attachedJobsRef.current.add(releaseDetail.sync_job_id);
      attachSyncJob(releaseDetail.sync_job_id, releaseDetail.release_id, true);
    }
    if (releaseDetail?.eval_running && releaseDetail.eval_job_id && !attachedJobsRef.current.has(releaseDetail.eval_job_id)) {
      attachedJobsRef.current.add(releaseDetail.eval_job_id);
      attachGateJob(releaseDetail.eval_job_id, releaseDetail.release_id, true);
    }
  }, [releaseDetail, attachSyncJob, attachGateJob]);

  useEffect(() => () => {
    syncUnsubRef.current?.();
    gateUnsubRef.current?.();
    baseUnsubRef.current?.();
  }, []);

  const startSyncMutation = useMutation({
    mutationFn: (serverName?: string) => {
      const target = (serverName ?? targetServerName).trim();
      if (!target) throw new Error("请先注册或指定要拉取的 MCP 服务");
      setTargetServerName(target);
      setConflictJobId(null);
      return governanceApi.startSync({
        server_name: target,
        roles: selectedRoles.length > 0 ? selectedRoles : ["admin"],
        disable_missing: disableMissing,
        force: forceSync,
        eval_set_name: customEvalSetName.trim() || null,
      });
    },
    onSuccess: (job) => {
      setCurrentStep(1);
      setPromoteReceipt(null);
      if (job.release_id) {
        hydratedReleaseRef.current = job.release_id;
        setReleaseParam(job.release_id);
      }
      qc.invalidateQueries({ queryKey: ["releases"] });
      attachSyncJob(job.job_id, job.release_id ?? null);
    },
    onError: (err) => {
      if (err instanceof ApiError && err.status === 409) {
        const d = err.detail as { running_job_id?: string } | null;
        if (d?.running_job_id) setConflictJobId(d.running_job_id);
      }
      toast.error(formatApiError(err));
    },
  });

  useEffect(() => {
    const serverFromUrl = searchParams.get("server")?.trim();
    if (!serverFromUrl) return;
    setCurrentStep(1);
    setTargetServerName(serverFromUrl);
    const next = new URLSearchParams(searchParams);
    next.delete("server");
    setSearchParams(next, { replace: true });
    startSyncMutation.mutate(serverFromUrl);
  }, [searchParams, setSearchParams]);

  const startGateMutation = useMutation({
    mutationFn: () => {
      if (!selectedReleaseId && !candidateVersion) throw new Error("请先同步生成候选版本");
      return governanceApi.startGate({
        release_id: selectedReleaseId,
        candidate_version: candidateVersion || null,
        min_cases_per_new_tool: minCasesPerNewTool,
        max_mrr_drop: maxMrrDrop,
        limit: evalLimit.trim() ? Number(evalLimit) : null,
        concurrency: 4,
      });
    },
    onSuccess: (job) => {
      goToStep(4);
      setPromoteReceipt(null);
      attachGateJob(job.job_id, job.release_id ?? selectedReleaseId);
    },
    onError: (err) => {
      toast.error(formatApiError(err));
    },
  });

  const refreshBaselineMutation = useMutation({
    mutationFn: () =>
      governanceApi.refreshBaseline({
        baseline_name: "eval_baseline",
        limit: evalLimit.trim() ? Number(evalLimit) : null,
        concurrency: 4,
      }),
    onSuccess: (job) => attachBaselineJob(job.job_id),
    onError: (err) => toast.error(formatApiError(err)),
  });

  const promoteMutation = useMutation({
    mutationFn: () => {
      if (!selectedReleaseId) throw new Error("缺少发布批次 release_id");
      return governanceApi.promoteRelease(selectedReleaseId, {
        target_version: candidateVersion || null,
        expected_active_version: activeIndexVersion,
        keep_recent_versions: keepRecentVersions,
      });
    },
    onSuccess: (res) => {
      setPromoteReceipt(res);
      qc.invalidateQueries({ queryKey: ["release", selectedReleaseId] });
      qc.invalidateQueries({ queryKey: ["releases"] });
      qc.invalidateQueries({ queryKey: ["baselines"] });
      qc.invalidateQueries({ queryKey: ["system-status"] });
      qc.invalidateQueries({ queryKey: ["snapshots"] });
      qc.invalidateQueries({ queryKey: ["servers"] });
      qc.invalidateQueries({ queryKey: ["tools"] });
      toast.success(`已上线 ${res.active_index_version}`);
    },
    onError: (err) => toast.error(formatApiError(err)),
  });

  const fetchedInfo = useMemo(() => syncEvents.find((e) => e.event === "downstream_fetched")?.payload ?? null, [syncEvents]);
  const hasCandidate = Boolean(releaseDetail?.current_candidate_version);
  const canPromoteBackend = Boolean(releaseDetail?.can_promote);
  const isPublished = releaseDetail?.status === "published";
  const gateBlockedForCandidate = Boolean(
    gateResult && !gateResult.gate?.passed && gateResult.index_version === candidateVersion,
  );

  const stepStates: Record<StepId, StepVisualState> = {
    1: syncRunning ? "active" : releaseDetail && releaseDetail.status !== "syncing" ? "done" : "idle",
    2: !hasCandidate ? "locked" : currentStep === 2 ? "active" : "done",
    3: !hasCandidate ? "locked" : currentStep === 3 ? "active" : "done",
    4: gateRunning
      ? "active"
      : canPromoteBackend || isPublished
        ? "done"
        : gateBlockedForCandidate || releaseDetail?.interrupted_stage === "eval"
          ? "blocked"
          : hasCandidate
            ? "idle"
            : "locked",
    5: isPublished || promoteReceipt
      ? "done"
      : canPromoteBackend
        ? currentStep === 5
          ? "active"
          : "idle"
        : "locked",
  };

  const toggleRole = (role: string) => {
    setSelectedRoles((prev) =>
      prev.includes(role) ? prev.filter((r) => r !== role) : [...prev, role],
    );
  };

  const exportGateReport = () => {
    if (!gateResult) return;
    const blob = new Blob([JSON.stringify(gateResult, null, 2)], {
      type: "application/json",
    });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `gate_report_${gateResult.index_version}.json`;
    a.click();
    URL.revokeObjectURL(url);
  };

  return (
    <div className="space-y-6">
      {/* 标题行 + 批次选择器 + 单一顶部操作组 */}
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div className="flex flex-wrap items-center gap-3">
          <h1 className="text-[24px] font-semibold tracking-tight text-[#1F1E1C]">
            {STEP_TITLES[currentStep]}
          </h1>
          {(releasesQuery.data?.releases?.length ?? 0) > 0 && (
            <NativeSelect
              value={selectedReleaseId ?? ""}
              onChange={(e) => {
                const rid = e.target.value || null;
                hydratedReleaseRef.current = null;
                setReleaseParam(rid);
              }}
              className="h-8 max-w-xs font-mono text-xs"
            >
              {(releasesQuery.data?.releases ?? []).map((r) => (
                <option key={r.release_id} value={r.release_id}>
                  {r.release_id} · {r.server_name} ({BATCH_STATUS_LABELS[r.status] ?? r.status}
                  {r.can_promote ? "/可发布" : r.is_baseline_stale ? "/基线过期" : ""})
                </option>
              ))}
            </NativeSelect>
          )}
          {releaseDetail && (
            <Badge
              variant={
                isPublished || canPromoteBackend
                  ? "success"
                  : releaseDetail.is_baseline_stale || releaseDetail.interrupted_stage || releaseDetail.status === "failed"
                    ? "danger"
                    : "neutral"
              }
            >
              {releaseDetail.interrupted_stage
                ? `${releaseDetail.interrupted_stage === "sync" ? "同步" : "评测"}已中断`
                : releaseDetail.is_baseline_stale
                  ? "基线已过期"
                  : canPromoteBackend
                    ? "门禁通过·可发布"
                    : BATCH_STATUS_LABELS[releaseDetail.status] ?? releaseDetail.status}
            </Badge>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {currentStep === 1 && (
            <>
              {targetServerName && (
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  disabled={syncRunning || startSyncMutation.isPending}
                  onClick={() => startSyncMutation.mutate(targetServerName)}
                >
                  <RefreshCw className={cn("h-3.5 w-3.5", syncRunning && "animate-spin")} />
                  {syncRunning ? "同步中..." : `重新拉取 (${targetServerName})`}
                </Button>
              )}
              <Button
                type="button"
                variant={syncResult && !syncRunning ? "outline" : "default"}
                size="sm"
                disabled={syncRunning || startSyncMutation.isPending}
                onClick={() => setServerDialogOpen(true)}
              >
                <Plus className="h-3.5 w-3.5" />
                注册并拉取
              </Button>
              {hasCandidate && !syncRunning && (
                <Button type="button" size="sm" onClick={() => goToStep(2)}>
                  下一步：描述整理
                  <ArrowRight className="h-3.5 w-3.5" />
                </Button>
              )}
            </>
          )}

          {currentStep === 4 && (
            <>
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={baselineRunning || refreshBaselineMutation.isPending}
                onClick={() => refreshBaselineMutation.mutate()}
              >
                {baselineRunning ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : (
                  <Plus className="h-3.5 w-3.5" />
                )}
                {baselineRunning ? "生成基线中..." : "生成基线"}
              </Button>
              {gateResult && (
                <Button type="button" variant="outline" size="sm" onClick={exportGateReport}>
                  <Download className="h-3.5 w-3.5" />
                  导出报告
                </Button>
              )}
              <Button
                type="button"
                size="sm"
                disabled={!candidateVersion || gateRunning || startGateMutation.isPending}
                onClick={() => startGateMutation.mutate()}
              >
                <RefreshCw className={cn("h-3.5 w-3.5", gateRunning && "animate-spin")} />
                {gateRunning ? "评测中..." : gateResult ? "重跑评测" : "开始评测"}
              </Button>
            </>
          )}

          {(currentStep === 2 || currentStep === 3) && (
            <Button
              type="button"
              size="sm"
              disabled={currentStep === 3 && (!candidateVersion || gateRunning || startGateMutation.isPending)}
              onClick={() => {
                if (currentStep === 3) {
                  goToStep(4);
                  if (candidateVersion && !gateRunning && !startGateMutation.isPending) {
                    startGateMutation.mutate();
                  }
                } else {
                  goToStep(3);
                }
              }}
            >
              下一步：{STEP_TITLES[(currentStep + 1) as StepId]}
              <ArrowRight className="h-3.5 w-3.5" />
            </Button>
          )}
        </div>
      </div>

      {/* 批次异常 / 中断 / 基线过期提示 */}
      {releaseDetail?.interrupted_stage && (
        <div className="rounded-xl bg-[#FBF0EE] px-4 py-2.5 text-xs text-[#9E2A21]">
          批次 <code className="font-mono">{releaseDetail.release_id}</code> 的
          {releaseDetail.interrupted_stage === "sync" ? "同步" : "发布前评测"}任务因进程中断未完成，不可视作通过，请重新执行。
        </div>
      )}
      {releaseDetail?.is_baseline_stale && (
        <div className="rounded-xl bg-[#FEF6EA] px-4 py-2.5 text-xs text-[#94540F]">
          批次基线已过期：本批次基于 <code className="font-mono">{releaseDetail.base_version}</code>，线上正式版本已推进为{" "}
          <code className="font-mono">{activeIndexVersion}</code>，禁止旧候选覆盖，请重新拉取构建。
        </div>
      )}

      {/* 无边框 5 步条，仅底部分割线 */}
      <div className="border-b border-[#EFECE5] pb-4">
        <StepBar
          currentStep={currentStep}
          states={stepStates}
          onSelectStep={(step) => {
            if (stepStates[step] !== "locked") goToStep(step);
          }}
        />
      </div>

      {/* ==================== 步骤 ① 拉取工具 ==================== */}
      {currentStep === 1 && (
        <div className="space-y-6">
          <div className="space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="text-xs text-[#6A665E]">
                {targetServerName ? (
                  <span>
                    当前拉取目标：<code className="font-mono font-medium text-[#1F1E1C]">{targetServerName}</code>
                  </span>
                ) : (
                  <span>点击右上角「注册并拉取」导入新 MCP 服务；已有服务请在「服务与工具」页发起同步更新。</span>
                )}
              </div>

              <button
                type="button"
                onClick={() => setShowSyncOptions((v) => !v)}
                className="inline-flex items-center gap-1 text-xs text-[#6A665E] hover:text-[#1F1E1C] cursor-pointer"
              >
                <SlidersHorizontal className="h-3.5 w-3.5" />
                同步选项
              </button>
            </div>

            {showSyncOptions && (
              <div className="flex flex-wrap items-center gap-5 rounded-lg bg-[#F8F6F2] px-4 py-3 text-xs">
                <div className="flex items-center gap-1.5">
                  <span className="text-[#6A665E]">目标角色</span>
                  {ROLE_PRESETS.map((r) => {
                    const active = selectedRoles.includes(r);
                    return (
                      <button
                        key={r}
                        type="button"
                        onClick={() => toggleRole(r)}
                        className={cn(
                          "rounded px-2 py-0.5 font-mono transition-colors cursor-pointer",
                          active
                            ? "bg-[#22211F] text-white"
                            : "border border-[#DCD6CA] bg-white text-[#57524A]",
                        )}
                      >
                        {r}
                      </button>
                    );
                  })}
                </div>

                <label className="flex items-center gap-2 text-[#4D4942]">
                  <span>禁用下游移除项</span>
                  <Switch checked={disableMissing} onCheckedChange={setDisableMissing} />
                </label>

                <label className="flex items-center gap-2 text-[#4D4942]">
                  <span>强制重算</span>
                  <Switch checked={forceSync} onCheckedChange={setForceSync} />
                </label>

                <Input
                  value={customEvalSetName}
                  onChange={(e) => setCustomEvalSetName(e.target.value)}
                  placeholder="自定义评测集名（可选）"
                  className="h-7 w-48 font-mono text-xs"
                />
              </div>
            )}

            {conflictJobId && (
              <div className="flex items-center justify-between rounded-lg bg-[#FEF6EA] px-4 py-2 text-xs text-[#94540F]">
                <span>已有进行中的同步任务 ({conflictJobId})</span>
                <Button
                  type="button"
                  size="xs"
                  variant="outline"
                  onClick={() => {
                    attachSyncJob(conflictJobId, selectedReleaseId);
                    setConflictJobId(null);
                  }}
                >
                  查看进度
                </Button>
              </div>
            )}
            {syncError && <ErrorAlert error={syncError} title="同步失败" />}
          </div>

          {/* 2 栏主体：左工具变更表 / 右同步日志 */}
          <div className="grid grid-cols-1 gap-8 lg:grid-cols-12">
            <div className="lg:col-span-8">
              <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-baseline gap-2">
                  <h2 className="text-base font-semibold text-[#1F1E1C]">工具变更明细</h2>
                  <span className="text-xs text-[#8A8479]">{liveTools.length}</span>
                  {fetchedInfo && (
                    <span className="ml-2 text-xs text-[#8A8479]">
                      拉取耗时 {formatMs(Number(fetchedInfo.fetch_ms))}
                    </span>
                  )}
                </div>
                {activeLlmTool && (
                  <span className="inline-flex items-center gap-1.5 text-xs text-[#B4532A]">
                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                    正在整理 [{activeLlmTool.index}/{activeLlmTool.total}]{" "}
                    <code className="font-mono">{activeLlmTool.tool_name}</code>
                  </span>
                )}
              </div>

              <div className="overflow-x-auto">
                <table className="w-full border-collapse text-left text-xs">
                  <thead>
                    <tr className="border-b border-[#EFECE5] text-[#8A8479]">
                      <th className="py-2.5 pr-3 font-medium">工具名</th>
                      <th className="w-20 py-2.5 pr-3 font-medium">状态</th>
                      <th className="w-32 py-2.5 pr-3 font-medium">Schema</th>
                      <th className="w-28 py-2.5 pr-3 font-medium">处理方式</th>
                      <th className="w-20 py-2.5 pr-3 font-medium">审批</th>
                      <th className="w-14 py-2.5 text-right font-medium">操作</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-[#F2EFE8]">
                    {liveTools.length === 0 ? (
                      <tr>
                        <td colSpan={6} className="py-12 text-center text-[#969086]">
                          点击「注册并拉取」导入新 MCP 服务，或在「服务与工具」页对已有服务发起同步更新
                        </td>
                      </tr>
                    ) : (
                      liveTools.map((t) => (
                        <tr key={t.tool_name} className="hover:bg-[#FAF8F4]">
                          <td className="py-2.5 pr-3">
                            <div className="font-mono font-medium text-[#1F1E1C]">{t.tool_name}</div>
                            <div className="text-[11px] text-[#8A8479]">{t.category || "—"}</div>
                          </td>
                          <td className="py-2.5 pr-3">
                            <Badge
                              variant={
                                t.status_badge === "added"
                                  ? "success"
                                  : t.status_badge === "updated"
                                    ? "accent"
                                    : t.status_badge === "disabled_missing"
                                      ? "danger"
                                      : "neutral"
                              }
                            >
                              {STATUS_LABELS[t.status_badge] ?? t.status_badge}
                            </Badge>
                          </td>
                          <td className="py-2.5 pr-3">
                            <div className="flex items-center gap-1.5">
                              <span className="font-mono text-[11px] text-[#4D4942]">
                                {t.schema_version || "—"}
                              </span>
                              {t.schema_bumped && (
                                <Badge variant="warning" className="px-1.5 py-0 text-[10px]">
                                  更新
                                </Badge>
                              )}
                            </div>
                          </td>
                          <td className="py-2.5 pr-3 text-[#57524A]">
                            {MODE_LABELS[t.governance_mode] ?? t.governance_mode}
                          </td>
                          <td className="py-2.5 pr-3 text-[#57524A]">
                            {t.require_approval ? (
                              <span className="text-[#A86214]">需审批</span>
                            ) : (
                              "免批"
                            )}
                          </td>
                          <td className="py-2.5 text-right">
                            <button
                              type="button"
                              onClick={() => setReviewTool(t)}
                              className="font-medium text-[#B4532A] hover:underline cursor-pointer"
                            >
                              审阅
                            </button>
                          </td>
                        </tr>
                      ))
                    )}
                  </tbody>
                </table>
              </div>
            </div>

            {/* 右侧同步日志 */}
            <div className="border-l-0 lg:border-l lg:border-[#EFECE5] lg:pl-7 lg:col-span-4">
              <div className="flex items-center justify-between">
                <h3 className="text-base font-semibold text-[#1F1E1C]">同步日志</h3>
                {syncResult?.candidate_version && (
                  <code className="font-mono text-[11px] text-[#9E4420]">
                    {syncResult.candidate_version}
                  </code>
                )}
              </div>
              <div className="mt-3 max-h-[540px] space-y-2.5 overflow-y-auto pr-1 text-xs">
                {syncEvents.length === 0 ? (
                  <div className="py-8 text-[#969086]">暂无同步日志</div>
                ) : (
                  syncEvents.map((ev) => (
                    <div key={ev.seq} className="flex items-start gap-2 leading-relaxed">
                      <span className="shrink-0 font-mono text-[11px] text-[#9A948A]">
                        {formatTime(ev.timestamp)}
                      </span>
                      {ev.event === "job_error" ? (
                        <XCircle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[#B9382C]" />
                      ) : ev.event === "tool_llm_start" ? (
                        <Cpu className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[#B4532A]" />
                      ) : (
                        <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[#529B58]" />
                      )}
                      <div className="min-w-0 flex-1 break-words text-[#2F2C27]">
                        {ev.message || ev.event}
                      </div>
                    </div>
                  ))
                )}
              </div>
            </div>
          </div>
        </div>
      )}

      {/* ==================== 步骤 ② 描述整理与冷启动测试题 ==================== */}
      {currentStep === 2 && (
        <div className="space-y-4">
          <Tabs value={step2Tab} onValueChange={(v) => setStep2Tab(v as "review" | "eval")}>
            <TabsList>
              <TabsTrigger value="review">工具审阅 ({liveTools.length})</TabsTrigger>
              <TabsTrigger value="eval">冷启动测试题</TabsTrigger>
            </TabsList>
          </Tabs>

          {step2Tab === "review" ? (
            liveTools.length === 0 ? (
              <div className="py-14 text-center text-sm text-[#969086]">
                请先在「拉取工具」完成同步
              </div>
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full border-collapse text-left text-xs">
                  <thead>
                    <tr className="border-b border-[#EFECE5] text-[#8A8479]">
                      <th className="py-2.5 pr-3 font-medium">工具名</th>
                      <th className="w-24 py-2.5 pr-3 font-medium">业务域</th>
                      <th className="py-2.5 pr-3 font-medium">整理后描述</th>
                      <th className="w-28 py-2.5 pr-3 font-medium">模型耗时</th>
                      <th className="w-16 py-2.5 text-right font-medium">详情</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-[#F2EFE8]">
                    {liveTools.map((t) => (
                      <tr
                        key={t.tool_name}
                        onClick={() => setReviewTool(t)}
                        className="hover:bg-[#FAF8F4] cursor-pointer"
                      >
                        <td className="py-3 pr-3 font-mono font-medium text-[#1F1E1C]">
                          {t.tool_name}
                        </td>
                        <td className="py-3 pr-3 font-mono text-[#6A665E]">
                          {t.category || "—"}
                        </td>
                        <td className="py-3 pr-3 text-[#3E3B36]">
                          <p className="line-clamp-2 max-w-2xl leading-relaxed">
                            {t.effective_description || t.description}
                          </p>
                        </td>
                        <td className="py-3 pr-3 font-mono text-[#7A746A]">
                          {t.llm_trace ? formatMs(t.llm_trace.latency_ms) : "—"}
                        </td>
                        <td className="py-3 text-right font-medium text-[#B4532A]">
                          审阅
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )
          ) : (
            <EvalSetEditor
              releaseId={selectedReleaseId}
              releaseCases={releaseDetail?.eval_cases ?? []}
              readOnly={isPublished}
              selectedSetName={selectedEvalSetName}
              onSelectSetName={setSelectedEvalSetName}
              defaultServerName={syncResult?.server_name ?? targetServerName}
              defaultCandidateVersion={candidateVersion}
              addedTools={syncResult?.added_tools ?? []}
            />
          )}
        </div>
      )}

      {/* ==================== 步骤 ③ 待发预入库 ==================== */}
      {currentStep === 3 && (
        <div className="space-y-6">
          <div className="grid grid-cols-2 gap-y-5 border-b border-[#EFECE5] pb-6 lg:grid-cols-4 lg:divide-x lg:divide-[#EFECE5]">
            <div className="pr-5">
              <div className="text-xs text-[#6A665E]">批次 / 候选版本</div>
              <div className="mt-1.5 font-mono text-sm font-semibold text-[#9E4420] break-all">
                {candidateVersion || "无变更"}
              </div>
              {releaseDetail && (
                <div className="mt-1 font-mono text-[11px] text-[#8A8479]">
                  {releaseDetail.release_id} · 基线 {releaseDetail.base_version}
                </div>
              )}
            </div>
            <div className="lg:px-6">
              <div className="text-xs text-[#6A665E]">新算 / 复用向量（总复用）</div>
              <div className="mt-1.5 font-mono text-2xl font-semibold text-[#1F1E1C]">
                {syncResult
                  ? `${syncResult.synced_embedded} / ${syncResult.vectors_reused_total ?? syncResult.reused_embeddings + syncResult.unchanged_skipped}`
                  : "—"}
              </div>
              {syncResult && (
                <div className="mt-1 text-xs text-[#8A8479]">
                  正式 {syncResult.formal_tool_count ?? "—"} → 候选 {syncResult.candidate_tool_count ?? "—"} · {formatMs(syncResult.embed_ms)}
                </div>
              )}
            </div>
            <div className="pr-5 lg:px-6">
              <div className="text-xs text-[#6A665E]">新增 / 更新 / Schema 变更</div>
              <div className="mt-1.5 font-mono text-2xl font-semibold text-[#1F1E1C]">
                {syncResult
                  ? `${syncResult.added_tools.length} / ${syncResult.updated_tools.length} / ${syncResult.schema_bumped_tools.length}`
                  : "—"}
              </div>
              {syncResult && (
                <div className="mt-1 text-xs text-[#8A8479]">
                  重写 {syncResult.rewritten_offline} · 仅分类 {syncResult.classified_offline} · 未变 {syncResult.unchanged_skipped}
                </div>
              )}
            </div>
            <div className="lg:pl-6">
              <div className="text-xs text-[#6A665E]">本批新增测试题</div>
              <div className="mt-1.5 font-mono text-2xl font-semibold text-[#1F1E1C]">
                {releaseDetail ? `${releaseDetail.eval_cases_count} 条` : "—"}
              </div>
            </div>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-4 rounded-xl bg-[#F5FBF7] px-5 py-3.5 text-xs text-[#1E5635]">
            <div className="flex flex-wrap items-center gap-4">
              <span>
                线上正式版本：<code className="font-mono font-semibold">{activeIndexVersion ?? "—"}</code>
              </span>
              <span>·</span>
              <span>
                隔离态新工具：{syncResult?.isolation_check?.isolated_new_tools_count ?? 0} 个（未发布、不可检索或调用）
              </span>
            </div>
            <Button
              type="button"
              size="sm"
              disabled={!candidateVersion || gateRunning || startGateMutation.isPending}
              onClick={() => {
                goToStep(4);
                if (candidateVersion && !gateRunning && !startGateMutation.isPending) {
                  startGateMutation.mutate();
                }
              }}
            >
              进入发布前评测
              <ArrowRight className="h-3.5 w-3.5" />
            </Button>
          </div>
        </div>
      )}

      {/* ==================== 步骤 ④ 发布前评测 ==================== */}
      {currentStep === 4 && (
        <GateDashboard
          release={releaseDetail}
          activeIndexVersion={activeIndexVersion}
          candidateVersion={candidateVersion}
          onCandidateVersionChange={() => {
            if (selectedReleaseId) qc.invalidateQueries({ queryKey: ["release", selectedReleaseId] });
          }}
          snapshots={snapshotsQuery.data?.snapshots ?? []}
          activeBaseline={activeBaseline}
          activeEvalSet={null}
          minCasesPerNewTool={minCasesPerNewTool}
          onMinCasesChange={setMinCasesPerNewTool}
          maxMrrDrop={maxMrrDrop}
          onMaxMrrDropChange={setMaxMrrDrop}
          evalLimit={evalLimit}
          onEvalLimitChange={setEvalLimit}
          gateRunning={gateRunning || startGateMutation.isPending}
          gateEvents={gateEvents}
          gateResult={gateResult}
          gateError={gateError}
          onRunGate={() => startGateMutation.mutate()}
          onGoPromote={() => goToStep(5)}
        />
      )}

      {/* ==================== 步骤 ⑤ 发布上线 ==================== */}
      {currentStep === 5 && (
        <div className="space-y-6">
          <div className="flex flex-wrap items-center justify-between gap-4 border-b border-[#EFECE5] pb-5">
            <div className="flex flex-wrap items-center gap-2.5 text-sm">
              <span className="text-[#6A665E]">切换版本</span>
              <code className="rounded bg-[#F5F2EC] px-2 py-0.5 font-mono text-xs">
                {releaseDetail?.base_version ?? activeIndexVersion ?? "—"}
              </code>
              <span className="text-[#9A948A]">→</span>
              <code className="rounded bg-[#FCF4EF] px-2 py-0.5 font-mono text-xs font-semibold text-[#9E4420]">
                {candidateVersion || "—"}
              </code>
              <Badge variant={isPublished || canPromoteBackend ? "success" : "danger"}>
                {isPublished ? "已正式发布" : canPromoteBackend ? "后端资格复核通过" : "未满足发布资格"}
              </Badge>
            </div>

            <div className="flex items-center gap-3">
              <label className="flex items-center gap-1.5 text-xs text-[#6A665E]">
                <span>保留快照数</span>
                <Input
                  type="number"
                  min={1}
                  max={50}
                  value={keepRecentVersions}
                  onChange={(e) => setKeepRecentVersions(Number(e.target.value) || 5)}
                  className="h-8 w-16 text-center font-mono text-xs"
                />
              </label>

              <Button
                type="button"
                variant="accent"
                disabled={!canPromoteBackend || isPublished || promoteMutation.isPending}
                onClick={() => promoteMutation.mutate()}
              >
                {promoteMutation.isPending ? (
                  <>
                    <Loader2 className="h-4 w-4 animate-spin" />
                    发布中...
                  </>
                ) : isPublished ? (
                  <>
                    <CheckCircle2 className="h-4 w-4" />
                    已发布
                  </>
                ) : canPromoteBackend ? (
                  <>
                    <Rocket className="h-4 w-4" />
                    确认发布上线
                  </>
                ) : (
                  <>
                    <Lock className="h-4 w-4" />
                    发布上线
                  </>
                )}
              </Button>
            </div>
          </div>

          {!isPublished && !canPromoteBackend && (
            <div className="flex items-center justify-between rounded-xl bg-[#FBF0EE] px-4 py-3 text-xs text-[#9E2A21]">
              <span>{(releaseDetail?.block_reasons ?? []).join("；") || "需先通过发布前全量评测后再执行上线。"}</span>
              <Button type="button" variant="outline" size="xs" onClick={() => goToStep(4)}>
                返回发布前评测
              </Button>
            </div>
          )}

          {promoteMutation.error && <ErrorAlert error={promoteMutation.error} title="发布失败" />}

          {promoteReceipt && (
            <div className="space-y-4 rounded-xl bg-[#EDF7F0] p-5">
              <div className="flex items-center gap-2 text-sm font-semibold text-[#145A32]">
                <CheckCircle2 className="h-4.5 w-4.5 text-[#1E7A4C]" />
                已发布上线：{promoteReceipt.active_index_version}
              </div>

              <div className="flex flex-wrap items-center gap-6 text-xs text-[#2B593F]">
                <span>同步工具：{promoteReceipt.promoted_tools}</span>
                <span>新启用：{promoteReceipt.newly_enabled_tools.length}</span>
                <span>新增策略：{promoteReceipt.policies_upserted}</span>
                <span className="font-mono">
                  reg:{promoteReceipt.registry_version} · perm:{promoteReceipt.perm_version ?? "—"}
                </span>
              </div>

              {promoteReceipt.newly_enabled_tools.length > 0 && (
                <div className="flex flex-wrap gap-1.5">
                  {promoteReceipt.newly_enabled_tools.map((name) => (
                    <span
                      key={name}
                      className="rounded bg-white px-2 py-0.5 font-mono text-[11px] text-[#1E5635]"
                    >
                      {name}
                    </span>
                  ))}
                </div>
              )}

              <div className="flex items-center gap-3 pt-1">
                <Button type="button" variant="outline" size="xs" asChild>
                  <Link to="/tools">服务与工具</Link>
                </Button>
                <Button type="button" variant="outline" size="xs" asChild>
                  <Link to="/snapshots">版本记录</Link>
                </Button>
              </div>
            </div>
          )}
        </div>
      )}

      <ServerFormDialog
        open={serverDialogOpen}
        onOpenChange={setServerDialogOpen}
        submitLabel="注册并拉取"
        onSaved={(srv) => {
          setTargetServerName(srv.server_name);
          startSyncMutation.mutate(srv.server_name);
        }}
      />

      <ToolReviewDrawer
        tool={reviewTool}
        open={Boolean(reviewTool)}
        onOpenChange={(o) => !o && setReviewTool(null)}
      />
    </div>
  );
}
