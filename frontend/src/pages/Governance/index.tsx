import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  ArrowRight, CheckCircle2, Cpu, Download, Loader2, Lock, Plus, RefreshCw, Rocket, SlidersHorizontal, XCircle,
} from "lucide-react";
import { Link, useSearchParams } from "react-router-dom";
import { toast } from "sonner";
import {
  governanceApi, type GateJobResult, type PromoteResponse, type ReleaseBatchDetail,
  type ReleaseEvalRun, type SyncJobResult, type SyncToolDetail,
} from "@/api/governance";
import { ApiError, formatApiError } from "@/api/client";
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
import { useJobStream } from "./useJobStream";

const ROLE_PRESETS = ["admin", "analyst", "common"] as const;
const BATCH_STATUS_LABELS: Record<string, string> = { syncing: "同步中", no_change: "无变更", staged: "待评测/待发布", published: "已发布", failed: "执行失败" };
const STATUS_LABELS: Record<string, string> = { added: "新增", updated: "更新", unchanged: "未变更", disabled_manual: "已停用", disabled_missing: "待禁用" };
const STATUS_VARIANTS: Record<string, "success" | "accent" | "danger" | "neutral"> = { added: "success", updated: "accent", disabled_missing: "danger" };
const MODE_LABELS: Record<string, string> = { rewrite_and_classify: "重写整理", classify_only_keep_raw: "保留原描述", reused_cached_rewrite: "复用历史", disabled_missing: "下游移除" };
const STEP_TITLES: Record<StepId, string> = { 1: "拉取工具", 2: "描述整理", 3: "待发预入库", 4: "发布前评测", 5: "发布上线" };

function evalRunToGateResult(run: ReleaseEvalRun | null | undefined): GateJobResult | null {
  if (!run) return null;
  return {
    mode: "gate", eval_run_id: run.eval_run_id, release_id: run.release_id, run_kind: run.run_kind,
    is_release_eligible: run.is_release_eligible, ineligible_reasons: run.gate?.ineligible_reasons,
    index_version: run.index_version, baseline_version: run.baseline_version, baseline_summary: run.baseline_summary ?? null,
    retrieval_config: run.retrieval_config, inherited_case_count: run.summary?.inherited_case_count,
    added_case_count: run.summary?.added_case_count, added_tools: run.gate?.added_tools ?? [],
    summary: run.summary ?? {}, results: run.results ?? [], extra_capture_summary: run.gate?.extra_capture_summary, gate: run.gate,
  };
}

function defaultStepForRelease(rel: ReleaseBatchDetail): StepId {
  if (rel.status === "published" || rel.can_promote) return 5;
  if (rel.eval_running || rel.latest_eval || rel.interrupted_stage === "eval") return 4;
  return rel.status === "staged" && rel.current_candidate_version ? 2 : 1;
}

export function GovernancePage() {
  const qc = useQueryClient();
  const [searchParams, setSearchParams] = useSearchParams();
  const selectedReleaseId = searchParams.get("release")?.trim() || null;

  const invalidate = useCallback(
    (keys: (readonly unknown[])[]) => {
      for (const queryKey of keys) qc.invalidateQueries({ queryKey });
    },
    [qc],
  );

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
  const [showSyncOptions, setShowSyncOptions] = useState(false);
  const [serverDialogOpen, setServerDialogOpen] = useState(false);
  const [targetServerName, setTargetServerName] = useState("");
  const [selectedRoles, setSelectedRoles] = useState<string[]>(["admin"]);
  const [disableMissing, setDisableMissing] = useState(false);
  const [forceSync, setForceSync] = useState(false);
  const [conflictJobId, setConflictJobId] = useState<string | null>(null);
  const [reviewTool, setReviewTool] = useState<SyncToolDetail | null>(null);
  const [minCasesPerNewTool, setMinCasesPerNewTool] = useState(2);
  const [maxMrrDrop, setMaxMrrDrop] = useState(0.02);
  const [evalLimit, setEvalLimit] = useState("");
  const [keepRecentVersions, setKeepRecentVersions] = useState(5);
  const [promoteReceipt, setPromoteReceipt] = useState<PromoteResponse | null>(null);

  // 批次与版本状态统一以 React Query 后端查询为准
  const statusQuery = useQuery({ queryKey: ["system-status"], queryFn: governanceApi.getSystemStatus });
  const snapshotsQuery = useQuery({ queryKey: ["snapshots"], queryFn: governanceApi.listSnapshots });
  const baselinesQuery = useQuery({ queryKey: ["baselines"], queryFn: governanceApi.listBaselines });
  const recentJobsQuery = useQuery({ queryKey: ["jobs-recent"], queryFn: () => governanceApi.listJobs(15) });
  const releasesQuery = useQuery({ queryKey: ["releases"], queryFn: () => governanceApi.listReleases({ limit: 30 }) });
  const releaseDetailQuery = useQuery({
    queryKey: ["release", selectedReleaseId],
    queryFn: () => governanceApi.getRelease(selectedReleaseId!),
    enabled: Boolean(selectedReleaseId),
  });

  // 统一的 SSE 任务进度订阅（sync / gate 按当前批次 ID 隔离清理；baseline 为全局任务）
  const syncStream = useJobStream(selectedReleaseId);
  const gateStream = useJobStream(selectedReleaseId);
  const baselineStream = useJobStream();
  const selectedReleaseIdRef = useRef(selectedReleaseId);
  selectedReleaseIdRef.current = selectedReleaseId;

  const releaseDetail = releaseDetailQuery.data?.release_id === selectedReleaseId ? releaseDetailQuery.data : null;
  const activeIndexVersion = statusQuery.data?.active_index_version ?? null;
  const candidateVersion = releaseDetail?.current_candidate_version ?? "";
  const syncResult = releaseDetail?.diff_summary && Object.keys(releaseDetail.diff_summary).length > 0 ? (releaseDetail.diff_summary as SyncJobResult) : null;

  // 实时同步进度从 SSE 事件投影；同步完成或切换批次后一律以 React Query 后端批次结果为准
  const { streamTools, activeLlmTool, fetchedInfo, syncPhase } = useMemo(() => {
    const toolsByName = new Map<string, SyncToolDetail>();
    let activeTool: { index: number; total: number; tool_name: string } | null = null;
    let fetched: Record<string, unknown> | null = null;
    let phase: 1 | 2 | 3 = 1;
    for (const ev of syncStream.events) {
      if (ev.event === "downstream_fetched") {
        fetched = ev.payload;
        phase = 2;
      } else if (ev.event === "tool_llm_start") {
        activeTool = { index: Number(ev.payload.index ?? 0), total: Number(ev.payload.total ?? 0), tool_name: String(ev.payload.tool_name ?? "") };
        phase = 2;
      } else if (ev.event === "tool_processed") {
        const detail = ev.payload.detail as SyncToolDetail | undefined;
        if (detail) toolsByName.set(detail.tool_name, detail);
        activeTool = null;
        const idx = Number(ev.payload.index ?? 0);
        const total = Number(ev.payload.total ?? 0);
        phase = total > 0 && idx >= total ? 3 : 2;
      } else if (ev.event === "embedding_done" || ev.event === "snapshot_staged" || ev.step === 3) {
        phase = 3;
      }
    }
    return { streamTools: Array.from(toolsByName.values()), activeLlmTool: syncStream.running ? activeTool : null, fetchedInfo: fetched, syncPhase: phase };
  }, [syncStream.events, syncStream.running]);

  const liveTools = useMemo(() => (syncStream.running || !syncResult ? streamTools : syncResult.tool_details ?? []), [syncStream.running, streamTools, syncResult]);
  const gateResult = useMemo(() => evalRunToGateResult(releaseDetail?.latest_eval), [releaseDetail?.latest_eval]);
  const activeBaseline = useMemo(() => {
    const targetVer = releaseDetail?.base_version || baselinesQuery.data?.active_index_version;
    return (baselinesQuery.data?.baselines ?? []).find((b) => targetVer && b.index_version === targetVer && b.has_baseline) ?? null;
  }, [baselinesQuery.data, releaseDetail?.base_version]);
  const baselineProgress = useMemo(() => {
    let phase: "capture" | "replay" | null = null;
    let completed = 0;
    let total = 0;
    for (const ev of baselineStream.events) {
      if (ev.event === "eval_llm_capture_done") {
        phase = "capture";
        completed = Math.max(completed, Number(ev.payload.completed ?? 0));
        total = Math.max(total, Number(ev.payload.total ?? 0));
      } else if (ev.event === "eval_replay_start") {
        phase = "replay";
        completed = 0;
        total = Number(ev.payload.total_cases ?? 0) || 0;
      } else if (ev.event === "eval_replay_progress") {
        phase = "replay";
        completed = Math.max(completed, Number(ev.payload.completed ?? 0));
        total = Math.max(total, Number(ev.payload.total ?? 0));
      }
    }
    const pct = total > 0 ? Math.min(100, Math.round((completed / total) * 100)) : 0;
    return { phase, completed, total, pct };
  }, [baselineStream.events]);

  const baselineDisplayEvents = useMemo(() => {
    const out = [] as typeof baselineStream.events;
    let lastProg: (typeof baselineStream.events)[number] | null = null;
    for (const ev of baselineStream.events) {
      if (ev.event === "eval_llm_capture_done" || ev.event === "eval_replay_progress") {
        lastProg = ev;
        continue;
      }
      if (lastProg) {
        out.push(lastProg);
        lastProg = null;
      }
      out.push(ev);
    }
    if (lastProg) out.push(lastProg);
    return out;
  }, [baselineStream.events]);

  useEffect(() => {
    if (!selectedReleaseId && !searchParams.get("server") && releasesQuery.data?.releases?.[0]) {
      setReleaseParam(releasesQuery.data.releases[0].release_id);
    }
  }, [selectedReleaseId, searchParams, releasesQuery.data, setReleaseParam]);

  // 切换批次时立即清理跨批次临时视图状态，加载完成后再按新批次推进步骤
  const hydratedReleaseRef = useRef<string | null>(null);
  useEffect(() => {
    setPromoteReceipt(null);
    setConflictJobId(null);
    setReviewTool(null);
  }, [selectedReleaseId]);

  useEffect(() => {
    if (!releaseDetail) return;
    setTargetServerName(releaseDetail.server_name);
    if (hydratedReleaseRef.current !== releaseDetail.release_id) {
      hydratedReleaseRef.current = releaseDetail.release_id;
      setCurrentStep(defaultStepForRelease(releaseDetail));
    }
  }, [releaseDetail]);

  const attachSyncJob = useCallback(
    (jobId: string, relId: string | null, silent = false) =>
      syncStream.attach(jobId, {
        releaseId: relId,
        onComplete: (payload, active) => {
          const res = payload as unknown as SyncJobResult;
          const rid = res.release_id ?? relId;
          if (!res.candidate_version) {
            hydratedReleaseRef.current = null;
            setReleaseParam(null);
            invalidate([["releases"], ["snapshots"], ["tools"]]);
          } else {
            invalidate([...(rid ? [["release", rid]] : []), ["releases"], ["snapshots"], ["tools"]]);
          }
          if (!silent && active) toast.success(res.candidate_version ? `同步完成：${res.candidate_version}` : "同步完成：无工具变更");
        },
        onJobError: (msg, active) => {
          invalidate([...(relId ? [["release", relId]] : []), ["releases"]]);
          if (!silent && active) toast.error(msg);
        },
      }),
    [invalidate, setReleaseParam, syncStream.attach],
  );

  const attachGateJob = useCallback(
    (jobId: string, relId: string | null, silent = false) =>
      gateStream.attach(jobId, {
        releaseId: relId,
        onComplete: (payload, active) => {
          const res = payload as unknown as GateJobResult;
          const rid = res.release_id ?? relId;
          invalidate([...(rid ? [["release", rid]] : []), ["releases"]]);
          if (!silent && active) {
            if (res.gate?.passed && res.is_release_eligible) toast.success(`正式评测通过：${res.index_version}`);
            else if (res.gate?.passed) toast.warning(`调试评测通过（不可发布）：${res.index_version}`);
            else toast.error(`评测阻断 (BLOCK)：${res.index_version}`);
          }
        },
        onJobError: (msg, active) => {
          invalidate([...(relId ? [["release", relId]] : []), ["releases"]]);
          if (!silent && active) toast.error(msg);
        },
      }),
    [invalidate, gateStream.attach],
  );

  const attachBaselineJob = useCallback(
    (jobId: string, silent = false) =>
      baselineStream.attach(jobId, {
        onComplete: () => {
          const rid = selectedReleaseIdRef.current;
          invalidate([["baselines"], ["system-status"], ["snapshots"], ["releases"], ["jobs-recent"], ...(rid ? [["release", rid]] : [])]);
          if (!silent) toast.success("正式基线已生成并绑定至 PostgreSQL");
        },
        onJobError: (msg) => {
          invalidate([["baselines"], ["jobs-recent"]]);
          if (!silent) toast.error(`基线生成失败：${msg}`);
        },
      }),
    [invalidate, baselineStream.attach],
  );

  useEffect(() => {
    const runningBaseline = (recentJobsQuery.data?.jobs ?? []).find(
      (j) => j.job_type === "baseline_refresh" && j.status === "running",
    );
    if (runningBaseline && baselineStream.jobId !== runningBaseline.job_id) {
      attachBaselineJob(runningBaseline.job_id, true);
    }
  }, [recentJobsQuery.data, baselineStream.jobId, attachBaselineJob]);

  useEffect(() => {
    if (!releaseDetail) return;
    if (releaseDetail.sync_running && releaseDetail.sync_job_id && syncStream.jobId !== releaseDetail.sync_job_id) {
      attachSyncJob(releaseDetail.sync_job_id, releaseDetail.release_id, true);
    }
    if (releaseDetail.eval_running && releaseDetail.eval_job_id && gateStream.jobId !== releaseDetail.eval_job_id) {
      attachGateJob(releaseDetail.eval_job_id, releaseDetail.release_id, true);
    }
  }, [releaseDetail, syncStream.jobId, gateStream.jobId, attachSyncJob, attachGateJob]);

  const startSyncMutation = useMutation({
    mutationFn: (serverName?: string) => {
      const target = (serverName ?? targetServerName).trim();
      if (!target) throw new Error("请先注册或指定要拉取的 MCP 服务");
      setTargetServerName(target);
      setConflictJobId(null);
      return governanceApi.startSync({ server_name: target, roles: selectedRoles.length > 0 ? selectedRoles : ["admin"], disable_missing: disableMissing, force: forceSync });
    },
    onSuccess: (job) => {
      setCurrentStep(1);
      setPromoteReceipt(null);
      if (job.release_id) { hydratedReleaseRef.current = job.release_id; setReleaseParam(job.release_id); }
      invalidate([["releases"]]);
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
        release_id: selectedReleaseId, candidate_version: candidateVersion || null,
        min_cases_per_new_tool: minCasesPerNewTool, max_mrr_drop: maxMrrDrop,
        limit: evalLimit.trim() ? Number(evalLimit) : null, concurrency: 4,
      });
    },
    onSuccess: (job) => { setCurrentStep(4); setPromoteReceipt(null); attachGateJob(job.job_id, job.release_id ?? selectedReleaseId); },
    onError: (err) => toast.error(formatApiError(err)),
  });

  const refreshBaselineMutation = useMutation({
    mutationFn: () => governanceApi.refreshBaseline({ baseline_name: "eval_baseline", concurrency: 4 }),
    onSuccess: (job) => attachBaselineJob(job.job_id),
    onError: (err) => toast.error(formatApiError(err)),
  });

  const handleGenerateBaselineClick = () => refreshBaselineMutation.mutate();

  const promoteMutation = useMutation({
    mutationFn: () => {
      if (!selectedReleaseId) throw new Error("缺少发布批次 release_id");
      return governanceApi.promoteRelease(selectedReleaseId, { target_version: candidateVersion || null, expected_active_version: activeIndexVersion, keep_recent_versions: keepRecentVersions });
    },
    onSuccess: (res) => {
      setPromoteReceipt(res);
      invalidate([["release", selectedReleaseId], ["releases"], ["baselines"], ["system-status"], ["snapshots"], ["servers"], ["tools"]]);
      toast.success(`已上线 ${res.active_index_version}`);
    },
    onError: (err) => toast.error(formatApiError(err)),
  });

  const syncRunning = syncStream.running || Boolean(releaseDetail?.sync_running);
  const gateRunning = gateStream.running || Boolean(releaseDetail?.eval_running);
  const syncError = syncStream.error ?? (releaseDetail?.status === "failed" ? releaseDetail.last_error : null);
  const gateError = gateStream.error ?? (releaseDetail?.status === "staged" ? releaseDetail.last_error : null);
  const hasCandidate = Boolean(releaseDetail?.current_candidate_version);
  const canPromoteBackend = Boolean(releaseDetail?.can_promote);
  const isPublished = releaseDetail?.status === "published";
  const gateBlocked = Boolean(gateResult && !gateResult.gate?.passed && gateResult.index_version === candidateVersion);

  const stepStates: Record<StepId, StepVisualState> = {
    1: syncRunning ? (syncPhase > 1 ? "done" : "active") : releaseDetail && releaseDetail.status !== "syncing" ? "done" : "idle",
    2: syncRunning ? (syncPhase < 2 ? "locked" : syncPhase === 2 ? "active" : "done") : !hasCandidate ? "locked" : currentStep === 2 ? "active" : "done",
    3: syncRunning ? (syncPhase < 3 ? "locked" : "active") : !hasCandidate ? "locked" : currentStep === 3 ? "active" : "done",
    4: gateRunning ? "active" : canPromoteBackend || isPublished ? "done" : gateBlocked || releaseDetail?.interrupted_stage === "eval" ? "blocked" : hasCandidate ? "idle" : "locked",
    5: isPublished || promoteReceipt ? "done" : canPromoteBackend ? (currentStep === 5 ? "active" : "idle") : "locked",
  };

  const goRunGate = () => {
    setCurrentStep(4);
    if (candidateVersion && !gateRunning && !startGateMutation.isPending) startGateMutation.mutate();
  };

  const exportGateReport = () => {
    if (!gateResult) return;
    const url = URL.createObjectURL(new Blob([JSON.stringify(gateResult, null, 2)], { type: "application/json" }));
    Object.assign(document.createElement("a"), { href: url, download: `gate_report_${gateResult.index_version}.json` }).click();
    URL.revokeObjectURL(url);
  };

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div className="flex flex-wrap items-center gap-3">
          <h1 className="text-[24px] font-semibold tracking-tight text-[#1F1E1C]">{STEP_TITLES[syncRunning && currentStep === 1 ? syncPhase : currentStep]}</h1>
          {(releasesQuery.data?.releases?.length ?? 0) > 0 && (
            <NativeSelect
              value={selectedReleaseId ?? ""}
              onChange={(e) => { hydratedReleaseRef.current = null; setReleaseParam(e.target.value || null); }}
              className="h-8 min-w-[26rem] max-w-[36rem] font-mono text-xs"
            >
              {(releasesQuery.data?.releases ?? []).map((r) => (
                <option key={r.release_id} value={r.release_id}>
                  {r.release_id} · {r.server_name} ({BATCH_STATUS_LABELS[r.status] ?? r.status}{r.can_promote ? "/可发布" : r.is_baseline_stale ? "/基线过期" : ""})
                </option>
              ))}
            </NativeSelect>
          )}
          {releaseDetail && (
            <Badge variant={isPublished || canPromoteBackend ? "success" : releaseDetail.is_baseline_stale || releaseDetail.interrupted_stage || releaseDetail.status === "failed" ? "danger" : "neutral"}>
              {releaseDetail.interrupted_stage ? `${releaseDetail.interrupted_stage === "sync" ? "同步" : "评测"}已中断` : releaseDetail.is_baseline_stale ? "基线已过期" : canPromoteBackend ? "门禁通过·可发布" : BATCH_STATUS_LABELS[releaseDetail.status] ?? releaseDetail.status}
            </Badge>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {currentStep === 1 && (
            <>
              {targetServerName && (
                <Button type="button" variant="outline" size="sm" disabled={syncRunning || startSyncMutation.isPending} onClick={() => startSyncMutation.mutate(targetServerName)}>
                  <RefreshCw className={cn("h-3.5 w-3.5", syncRunning && "animate-spin")} />
                  {syncRunning ? "同步中..." : `重新拉取 (${targetServerName})`}
                </Button>
              )}
              <Button type="button" variant={syncResult && !syncRunning ? "outline" : "default"} size="sm" disabled={syncRunning || startSyncMutation.isPending} onClick={() => setServerDialogOpen(true)}>
                <Plus className="h-3.5 w-3.5" />注册并拉取
              </Button>
              {hasCandidate && !syncRunning && (
                <Button type="button" size="sm" onClick={() => setCurrentStep(2)}>下一步：描述整理<ArrowRight className="h-3.5 w-3.5" /></Button>
              )}
            </>
          )}
          {currentStep === 4 && (
            <>
              <Button type="button" variant="outline" size="sm" disabled={baselineStream.running || refreshBaselineMutation.isPending} onClick={handleGenerateBaselineClick}>
                {baselineStream.running ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Plus className="h-3.5 w-3.5" />}
                {baselineStream.running ? "生成基线中..." : "生成基线"}
              </Button>
              {gateResult && <Button type="button" variant="outline" size="sm" onClick={exportGateReport}><Download className="h-3.5 w-3.5" />导出报告</Button>}
              <Button type="button" size="sm" disabled={!candidateVersion || gateRunning || startGateMutation.isPending} onClick={() => startGateMutation.mutate()}>
                <RefreshCw className={cn("h-3.5 w-3.5", gateRunning && "animate-spin")} />
                {gateRunning ? "评测中..." : gateResult ? "重跑评测" : "开始评测"}
              </Button>
            </>
          )}
          {(currentStep === 2 || currentStep === 3) && (
            <Button type="button" size="sm" disabled={currentStep === 3 && (!candidateVersion || gateRunning || startGateMutation.isPending)} onClick={currentStep === 3 ? goRunGate : () => setCurrentStep(3)}>
              下一步：{STEP_TITLES[(currentStep + 1) as StepId]}<ArrowRight className="h-3.5 w-3.5" />
            </Button>
          )}
        </div>
      </div>

      {!baselinesQuery.isLoading && !activeBaseline && !baselineStream.running && (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl bg-[#FEF6EA] px-4 py-2.5 text-xs text-[#94540F]">
          <span>
            当前正式版本 <code className="font-mono font-medium">{baselinesQuery.data?.active_index_version ?? activeIndexVersion ?? "—"}</code> 尚未绑定正式基线。
            生成时仅对缺少入参的题目调用真实 LLM，随后执行全量 Replay。
          </span>
          <Button type="button" variant="outline" size="xs" disabled={refreshBaselineMutation.isPending} onClick={handleGenerateBaselineClick}>
            生成基线
          </Button>
        </div>
      )}
      {(baselineStream.running || baselineStream.error || baselineDisplayEvents.length > 0) && (
        <div className="space-y-2.5 rounded-xl border border-[#ECE8E1] bg-white p-4 text-xs">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2 font-medium text-[#1F1E1C]">
              {baselineStream.running ? <Loader2 className="h-3.5 w-3.5 animate-spin text-[#B4532A]" /> : baselineStream.error ? <XCircle className="h-3.5 w-3.5 text-[#B9382C]" /> : <CheckCircle2 className="h-3.5 w-3.5 text-[#1E7A4C]" />}
              <span>
                正式基线任务
                {baselineProgress.phase === "capture" ? " · LLM 补采检索入参" : baselineProgress.phase === "replay" ? " · Replay 基线回放" : ""}
              </span>
              {baselineProgress.total > 0 && (
                <span className="font-mono text-[#6A665E]">
                  {baselineProgress.completed} / {baselineProgress.total} ({baselineProgress.pct}%)
                </span>
              )}
            </div>
            {!baselineStream.running && (
              <button type="button" onClick={baselineStream.reset} className="text-[#8A8479] hover:text-[#1F1E1C] cursor-pointer">
                收起
              </button>
            )}
          </div>
          {baselineProgress.total > 0 && (
            <div className="h-1.5 overflow-hidden rounded-full bg-[#EFECE5]">
              <div className="h-full rounded-full bg-[#68A357] transition-all duration-300" style={{ width: `${baselineProgress.pct}%` }} />
            </div>
          )}
          {baselineStream.error && <ErrorAlert error={baselineStream.error} title="正式基线生成失败" />}
          {baselineDisplayEvents.length > 0 && (
            <div className="max-h-36 space-y-1.5 overflow-y-auto pr-1">
              {baselineDisplayEvents.slice(-8).map((ev) => (
                <div key={ev.seq} className="flex items-start gap-2 leading-relaxed">
                  <span className="shrink-0 font-mono text-[11px] text-[#9A948A]">{formatTime(ev.timestamp)}</span>
                  <span className={cn("min-w-0 flex-1 break-words", ev.event === "job_error" ? "font-medium text-[#B9382C]" : "text-[#2F2C27]")}>
                    {ev.message || ev.event}
                  </span>
                </div>
              ))}
            </div>
          )}
        </div>
      )}
      {releaseDetail?.interrupted_stage && (
        <div className="rounded-xl bg-[#FBF0EE] px-4 py-2.5 text-xs text-[#9E2A21]">
          批次 <code className="font-mono">{releaseDetail.release_id}</code> 的{releaseDetail.interrupted_stage === "sync" ? "同步" : "发布前评测"}任务因进程中断未完成，不可视作通过，请重新执行。
        </div>
      )}
      {releaseDetail?.is_baseline_stale && (
        <div className="rounded-xl bg-[#FEF6EA] px-4 py-2.5 text-xs text-[#94540F]">
          批次基线已过期：本批次基于 <code className="font-mono">{releaseDetail.base_version}</code>，线上正式版本已推进为 <code className="font-mono">{activeIndexVersion}</code>，禁止旧候选覆盖，请重新拉取构建。
        </div>
      )}

      <div className="border-b border-[#EFECE5] pb-4">
        <StepBar
          currentStep={syncRunning && currentStep === 1 ? syncPhase : currentStep}
          states={stepStates}
          onSelectStep={(step) => stepStates[step] !== "locked" && !(syncRunning && (step === 2 || step === 3)) && setCurrentStep(step)}
        />
      </div>

      {currentStep === 1 && (
        <div className="space-y-6">
          <div className="space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="text-xs text-[#6A665E]">
                {targetServerName ? (
                  <span>当前拉取目标：<code className="font-mono font-medium text-[#1F1E1C]">{targetServerName}</code></span>
                ) : (
                  <span>点击右上角「注册并拉取」导入新 MCP 服务；已有服务请在「服务与工具」页发起同步更新。</span>
                )}
              </div>
              <button type="button" onClick={() => setShowSyncOptions((v) => !v)} className="inline-flex items-center gap-1 text-xs text-[#6A665E] hover:text-[#1F1E1C] cursor-pointer">
                <SlidersHorizontal className="h-3.5 w-3.5" />同步选项
              </button>
            </div>

            {showSyncOptions && (
              <div className="flex flex-wrap items-center gap-5 rounded-lg bg-[#F8F6F2] px-4 py-3 text-xs">
                <div className="flex items-center gap-1.5">
                  <span className="text-[#6A665E]">目标角色</span>
                  {ROLE_PRESETS.map((r) => (
                    <button
                      key={r} type="button"
                      onClick={() => setSelectedRoles((prev) => (prev.includes(r) ? prev.filter((x) => x !== r) : [...prev, r]))}
                      className={cn("rounded px-2 py-0.5 font-mono transition-colors cursor-pointer", selectedRoles.includes(r) ? "bg-[#22211F] text-white" : "border border-[#DCD6CA] bg-white text-[#57524A]")}
                    >
                      {r}
                    </button>
                  ))}
                </div>
                <label className="flex items-center gap-2 text-[#4D4942]"><span>禁用下游移除项</span><Switch checked={disableMissing} onCheckedChange={setDisableMissing} /></label>
                <label className="flex items-center gap-2 text-[#4D4942]"><span>强制重算</span><Switch checked={forceSync} onCheckedChange={setForceSync} /></label>
              </div>
            )}

            {conflictJobId && (
              <div className="flex items-center justify-between rounded-lg bg-[#FEF6EA] px-4 py-2 text-xs text-[#94540F]">
                <span>已有进行中的同步任务 ({conflictJobId})</span>
                <Button type="button" size="xs" variant="outline" onClick={() => { attachSyncJob(conflictJobId, selectedReleaseId); setConflictJobId(null); }}>查看进度</Button>
              </div>
            )}
            {syncError && <ErrorAlert error={syncError} title="同步失败" />}
          </div>

          <div className="grid grid-cols-1 gap-8 lg:grid-cols-12">
            <div className="lg:col-span-8">
              <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-baseline gap-2">
                  <h2 className="text-base font-semibold text-[#1F1E1C]">工具变更明细</h2>
                  <span className="text-xs text-[#8A8479]">{liveTools.length}</span>
                  {fetchedInfo && <span className="ml-2 text-xs text-[#8A8479]">拉取耗时 {formatMs(Number(fetchedInfo.fetch_ms))}</span>}
                </div>
                {activeLlmTool && (
                  <span className="inline-flex items-center gap-1.5 text-xs text-[#B4532A]">
                    <Loader2 className="h-3.5 w-3.5 animate-spin" />正在整理 [{activeLlmTool.index}/{activeLlmTool.total}] <code className="font-mono">{activeLlmTool.tool_name}</code>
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
                      <tr><td colSpan={6} className="py-12 text-center text-[#969086]">点击「注册并拉取」导入新 MCP 服务，或在「服务与工具」页对已有服务发起同步更新</td></tr>
                    ) : (
                      liveTools.map((t) => (
                        <tr key={t.tool_name} className="hover:bg-[#FAF8F4]">
                          <td className="py-2.5 pr-3">
                            <div className="font-mono font-medium text-[#1F1E1C]">{t.tool_name}</div>
                            <div className="text-[11px] text-[#8A8479]">{t.category || "—"}</div>
                          </td>
                          <td className="py-2.5 pr-3"><Badge variant={STATUS_VARIANTS[t.status_badge] ?? "neutral"}>{STATUS_LABELS[t.status_badge] ?? t.status_badge}</Badge></td>
                          <td className="py-2.5 pr-3">
                            <div className="flex items-center gap-1.5">
                              <span className="font-mono text-[11px] text-[#4D4942]">{t.schema_version || "—"}</span>
                              {t.schema_bumped && <Badge variant="warning" className="px-1.5 py-0 text-[10px]">更新</Badge>}
                            </div>
                          </td>
                          <td className="py-2.5 pr-3 text-[#57524A]">{MODE_LABELS[t.governance_mode] ?? t.governance_mode}</td>
                          <td className="py-2.5 pr-3 text-[#57524A]">{t.require_approval ? <span className="text-[#A86214]">需审批</span> : "免批"}</td>
                          <td className="py-2.5 text-right"><button type="button" onClick={() => setReviewTool(t)} className="font-medium text-[#B4532A] hover:underline cursor-pointer">审阅</button></td>
                        </tr>
                      ))
                    )}
                  </tbody>
                </table>
              </div>
            </div>

            <div className="border-l-0 lg:border-l lg:border-[#EFECE5] lg:pl-7 lg:col-span-4">
              <div className="flex items-center justify-between">
                <h3 className="text-base font-semibold text-[#1F1E1C]">同步日志</h3>
                {syncResult?.candidate_version && <code className="font-mono text-[11px] text-[#9E4420]">{syncResult.candidate_version}</code>}
              </div>
              <div className="mt-3 max-h-[540px] space-y-2.5 overflow-y-auto pr-1 text-xs">
                {syncStream.events.length === 0 ? (
                  <div className="py-8 text-[#969086]">暂无同步日志</div>
                ) : (
                  syncStream.events.map((ev) => (
                    <div key={ev.seq} className="flex items-start gap-2 leading-relaxed">
                      <span className="shrink-0 font-mono text-[11px] text-[#9A948A]">{formatTime(ev.timestamp)}</span>
                      {ev.event === "job_error" ? <XCircle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[#B9382C]" /> : ev.event === "tool_llm_start" ? <Cpu className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[#B4532A]" /> : <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[#529B58]" />}
                      <div className="min-w-0 flex-1 break-words text-[#2F2C27]">{ev.message || ev.event}</div>
                    </div>
                  ))
                )}
              </div>
            </div>
          </div>
        </div>
      )}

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
              <div className="py-14 text-center text-sm text-[#969086]">请先在「拉取工具」完成同步</div>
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
                      <tr key={t.tool_name} onClick={() => setReviewTool(t)} className="hover:bg-[#FAF8F4] cursor-pointer">
                        <td className="py-3 pr-3 font-mono font-medium text-[#1F1E1C]">{t.tool_name}</td>
                        <td className="py-3 pr-3 font-mono text-[#6A665E]">{t.category || "—"}</td>
                        <td className="py-3 pr-3 text-[#3E3B36]"><p className="line-clamp-2 max-w-2xl leading-relaxed">{t.effective_description || t.description}</p></td>
                        <td className="py-3 pr-3 font-mono text-[#7A746A]">{t.llm_trace ? formatMs(t.llm_trace.latency_ms) : "—"}</td>
                        <td className="py-3 text-right font-medium text-[#B4532A]">审阅</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )
          ) : (
            <EvalSetEditor key={selectedReleaseId ?? "none"} releaseId={selectedReleaseId} releaseCases={releaseDetail?.eval_cases ?? []} readOnly={isPublished} addedTools={syncResult?.added_tools ?? []} />
          )}
        </div>
      )}

      {currentStep === 3 && (
        <div className="space-y-6">
          <div className="grid grid-cols-2 gap-y-5 border-b border-[#EFECE5] pb-6 lg:grid-cols-4 lg:divide-x lg:divide-[#EFECE5]">
            <div className="pr-5">
              <div className="text-xs text-[#6A665E]">批次 / 候选版本</div>
              <div className="mt-1.5 font-mono text-sm font-semibold text-[#9E4420] break-all">{candidateVersion || "无变更"}</div>
              {releaseDetail && <div className="mt-1 font-mono text-[11px] text-[#8A8479]">{releaseDetail.release_id} · 基线 {releaseDetail.base_version}</div>}
            </div>
            <div className="lg:px-6">
              <div className="text-xs text-[#6A665E]">新算 / 复用向量（总复用）</div>
              <div className="mt-1.5 font-mono text-2xl font-semibold text-[#1F1E1C]">{syncResult ? `${syncResult.synced_embedded} / ${syncResult.vectors_reused_total ?? syncResult.reused_embeddings + syncResult.unchanged_skipped}` : "—"}</div>
              {syncResult && <div className="mt-1 text-xs text-[#8A8479]">正式 {syncResult.formal_tool_count ?? "—"} → 候选 {syncResult.candidate_tool_count ?? "—"} · {formatMs(syncResult.embed_ms)}</div>}
            </div>
            <div className="pr-5 lg:px-6">
              <div className="text-xs text-[#6A665E]">新增 / 更新 / Schema 变更</div>
              <div className="mt-1.5 font-mono text-2xl font-semibold text-[#1F1E1C]">{syncResult ? `${syncResult.added_tools.length} / ${syncResult.updated_tools.length} / ${syncResult.schema_bumped_tools.length}` : "—"}</div>
              {syncResult && <div className="mt-1 text-xs text-[#8A8479]">重写 {syncResult.rewritten_offline} · 仅分类 {syncResult.classified_offline} · 未变 {syncResult.unchanged_skipped}</div>}
            </div>
            <div className="lg:pl-6">
              <div className="text-xs text-[#6A665E]">本批新增测试题</div>
              <div className="mt-1.5 font-mono text-2xl font-semibold text-[#1F1E1C]">{releaseDetail ? `${releaseDetail.eval_cases_count} 条` : "—"}</div>
            </div>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-4 rounded-xl bg-[#F5FBF7] px-5 py-3.5 text-xs text-[#1E5635]">
            <div className="flex flex-wrap items-center gap-4">
              <span>线上正式版本：<code className="font-mono font-semibold">{activeIndexVersion ?? "—"}</code></span>
              <span>·</span>
              <span>隔离态新工具：{syncResult?.isolation_check?.isolated_new_tools_count ?? 0} 个（未发布、不可检索或调用）</span>
            </div>
            <Button type="button" size="sm" disabled={!candidateVersion || gateRunning || startGateMutation.isPending} onClick={goRunGate}>
              进入发布前评测<ArrowRight className="h-3.5 w-3.5" />
            </Button>
          </div>
        </div>
      )}

      {currentStep === 4 && (
        <GateDashboard
          key={selectedReleaseId ?? "none"}
          release={releaseDetail} activeIndexVersion={activeIndexVersion} candidateVersion={candidateVersion}
          onCandidateVersionChange={() => selectedReleaseId && invalidate([["release", selectedReleaseId]])}
          snapshots={snapshotsQuery.data?.snapshots ?? []} activeBaseline={activeBaseline}
          minCasesPerNewTool={minCasesPerNewTool} onMinCasesChange={setMinCasesPerNewTool}
          maxMrrDrop={maxMrrDrop} onMaxMrrDropChange={setMaxMrrDrop} evalLimit={evalLimit} onEvalLimitChange={setEvalLimit}
          gateRunning={gateRunning || startGateMutation.isPending} gateEvents={gateStream.events} gateResult={gateResult}
          gateError={gateError} onRunGate={() => startGateMutation.mutate()} onGoPromote={() => setCurrentStep(5)}
        />
      )}

      {currentStep === 5 && (
        <div className="space-y-6">
          <div className="flex flex-wrap items-center justify-between gap-4 border-b border-[#EFECE5] pb-5">
            <div className="flex flex-wrap items-center gap-2.5 text-sm">
              <span className="text-[#6A665E]">切换版本</span>
              <code className="rounded bg-[#F5F2EC] px-2 py-0.5 font-mono text-xs">{releaseDetail?.base_version ?? activeIndexVersion ?? "—"}</code>
              <span className="text-[#9A948A]">→</span>
              <code className="rounded bg-[#FCF4EF] px-2 py-0.5 font-mono text-xs font-semibold text-[#9E4420]">{candidateVersion || "—"}</code>
              <Badge variant={isPublished || canPromoteBackend ? "success" : "danger"}>{isPublished ? "已正式发布" : canPromoteBackend ? "后端资格复核通过" : "未满足发布资格"}</Badge>
            </div>

            <div className="flex items-center gap-3">
              <label className="flex items-center gap-1.5 text-xs text-[#6A665E]">
                <span>保留快照数</span>
                <Input type="number" min={1} max={50} value={keepRecentVersions} onChange={(e) => setKeepRecentVersions(Number(e.target.value) || 5)} className="h-8 w-16 text-center font-mono text-xs" />
              </label>
              <Button type="button" variant="accent" disabled={!canPromoteBackend || isPublished || promoteMutation.isPending} onClick={() => promoteMutation.mutate()}>
                {promoteMutation.isPending ? <><Loader2 className="h-4 w-4 animate-spin" />发布中...</> : isPublished ? <><CheckCircle2 className="h-4 w-4" />已发布</> : canPromoteBackend ? <><Rocket className="h-4 w-4" />确认发布上线</> : <><Lock className="h-4 w-4" />发布上线</>}
              </Button>
            </div>
          </div>

          {!isPublished && !canPromoteBackend && (
            <div className="flex items-center justify-between rounded-xl bg-[#FBF0EE] px-4 py-3 text-xs text-[#9E2A21]">
              <span>{(releaseDetail?.block_reasons ?? []).join("；") || "需先通过发布前全量评测后再执行上线。"}</span>
              <Button type="button" variant="outline" size="xs" onClick={() => setCurrentStep(4)}>返回发布前评测</Button>
            </div>
          )}

          {promoteMutation.error && <ErrorAlert error={promoteMutation.error} title="发布失败" />}

          {promoteReceipt && (
            <div className="space-y-4 rounded-xl bg-[#EDF7F0] p-5">
              <div className="flex items-center gap-2 text-sm font-semibold text-[#145A32]">
                <CheckCircle2 className="h-4.5 w-4.5 text-[#1E7A4C]" />已发布上线：{promoteReceipt.active_index_version}
              </div>
              <div className="flex flex-wrap items-center gap-6 text-xs text-[#2B593F]">
                <span>同步工具：{promoteReceipt.promoted_tools}</span>
                <span>新启用：{promoteReceipt.newly_enabled_tools.length}</span>
                <span>新增策略：{promoteReceipt.policies_upserted}</span>
                <span className="font-mono">reg:{promoteReceipt.registry_version} · perm:{promoteReceipt.perm_version ?? "—"}</span>
              </div>
              {promoteReceipt.newly_enabled_tools.length > 0 && (
                <div className="flex flex-wrap gap-1.5">
                  {promoteReceipt.newly_enabled_tools.map((name) => (
                    <span key={name} className="rounded bg-white px-2 py-0.5 font-mono text-[11px] text-[#1E5635]">{name}</span>
                  ))}
                </div>
              )}
              <div className="flex items-center gap-3 pt-1">
                <Button type="button" variant="outline" size="xs" asChild><Link to="/tools">服务与工具</Link></Button>
                <Button type="button" variant="outline" size="xs" asChild><Link to="/snapshots">版本记录</Link></Button>
              </div>
            </div>
          )}
        </div>
      )}

      <ServerFormDialog
        open={serverDialogOpen} onOpenChange={setServerDialogOpen} submitLabel="注册并拉取"
        onSaved={(srv) => { setTargetServerName(srv.server_name); startSyncMutation.mutate(srv.server_name); }}
      />
      <ToolReviewDrawer
        tool={reviewTool}
        open={Boolean(reviewTool)}
        onOpenChange={(o) => !o && setReviewTool(null)}
        releaseId={selectedReleaseId}
        candidateVersion={candidateVersion}
        readOnly={isPublished}
        onDescriptionSaved={(res) => {
          setReviewTool((prev) =>
            prev && prev.tool_name === res.tool_name
              ? { ...prev, description_override: res.description_override, effective_description: res.effective_description }
              : prev,
          );
        }}
      />
    </div>
  );
}
