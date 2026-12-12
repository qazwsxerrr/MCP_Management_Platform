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
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { EvalSetEditor } from "./EvalSetEditor";
import { GateDashboard } from "./GateDashboard";
import { StepBar, type StepId, type StepVisualState } from "./StepBar";
import { ToolReviewDrawer } from "./ToolReviewDrawer";

const STORAGE_KEYS = {
  syncJobId: "mcp_gov_sync_job_id",
  gateJobId: "mcp_gov_gate_job_id",
  baselineJobId: "mcp_gov_baseline_job_id",
  candidateVersion: "mcp_gov_candidate_version",
  evalSetName: "mcp_gov_eval_set_name",
};

const ROLE_PRESETS = ["common", "analyst", "admin"] as const;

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

  const [currentStep, setCurrentStep] = useState<StepId>(1);
  const [unlockedStep, setUnlockedStep] = useState<StepId>(() =>
    sessionStorage.getItem(STORAGE_KEYS.gateJobId) ? 4 : 1,
  );
  const [step2Tab, setStep2Tab] = useState<"review" | "eval">("review");

  const goToStep = useCallback((step: StepId) => {
    setUnlockedStep((prev) => (step > prev ? step : prev));
    setCurrentStep(step);
  }, []);
  const [showSyncOptions, setShowSyncOptions] = useState(false);

  const [serverDialogOpen, setServerDialogOpen] = useState(false);
  const [targetServerName, setTargetServerName] = useState<string>("");
  const [selectedRoles, setSelectedRoles] = useState<string[]>(["common"]);
  const [disableMissing, setDisableMissing] = useState(false);
  const [forceSync, setForceSync] = useState(false);
  const [customEvalSetName, setCustomEvalSetName] = useState("");

  const [syncJobId, setSyncJobId] = useState<string | null>(
    () => sessionStorage.getItem(STORAGE_KEYS.syncJobId),
  );
  const [syncRunning, setSyncRunning] = useState(false);
  const [syncEvents, setSyncEvents] = useState<JobSseEvent[]>([]);
  const [syncResult, setSyncResult] = useState<SyncJobResult | null>(null);
  const [syncError, setSyncError] = useState<string | null>(null);
  const [conflictJobId, setConflictJobId] = useState<string | null>(null);
  const [liveTools, setLiveTools] = useState<SyncToolDetail[]>([]);
  const [activeLlmTool, setActiveLlmTool] = useState<{
    index: number;
    total: number;
    tool_name: string;
  } | null>(null);
  const [reviewTool, setReviewTool] = useState<SyncToolDetail | null>(null);

  const [candidateVersion, setCandidateVersion] = useState<string>(
    () => sessionStorage.getItem(STORAGE_KEYS.candidateVersion) ?? "",
  );
  const [selectedEvalSetName, setSelectedEvalSetName] = useState<string>(
    () => sessionStorage.getItem(STORAGE_KEYS.evalSetName) ?? "",
  );
  const [minCasesPerNewTool, setMinCasesPerNewTool] = useState<number>(2);
  const [maxMrrDrop, setMaxMrrDrop] = useState<number>(0.02);
  const [evalLimit, setEvalLimit] = useState<string>("");

  const [gateJobId, setGateJobId] = useState<string | null>(
    () => sessionStorage.getItem(STORAGE_KEYS.gateJobId),
  );
  const [gateRunning, setGateRunning] = useState(false);
  const [gateEvents, setGateEvents] = useState<JobSseEvent[]>([]);
  const [gateResult, setGateResult] = useState<GateJobResult | null>(null);
  const [gateError, setGateError] = useState<string | null>(null);

  const [baselineJobId, setBaselineJobId] = useState<string | null>(
    () => sessionStorage.getItem(STORAGE_KEYS.baselineJobId),
  );
  const [baselineRunning, setBaselineRunning] = useState(false);

  const [keepRecentVersions, setKeepRecentVersions] = useState<number>(5);
  const [promoteReceipt, setPromoteReceipt] = useState<PromoteResponse | null>(null);

  const statusQuery = useQuery({
    queryKey: ["system-status"],
    queryFn: governanceApi.getSystemStatus,
  });
  const snapshotsQuery = useQuery({
    queryKey: ["snapshots"],
    queryFn: governanceApi.listSnapshots,
  });
  const evalSetsQuery = useQuery({
    queryKey: ["eval-sets"],
    queryFn: governanceApi.listEvalSets,
  });
  const baselinesQuery = useQuery({
    queryKey: ["baselines"],
    queryFn: governanceApi.listBaselines,
  });

  const activeBaseline = useMemo(() => {
    const list = baselinesQuery.data?.baselines ?? [];
    const activeVer = baselinesQuery.data?.active_index_version;
    return list.find((b) => activeVer && b.index_version === activeVer) ?? list[0] ?? null;
  }, [baselinesQuery.data]);

  const activeEvalSet = useMemo(() => {
    const sets = evalSetsQuery.data?.sets ?? [];
    return (
      sets.find((s) => s.candidate_version && s.candidate_version === candidateVersion) ??
      sets.find((s) => s.name === selectedEvalSetName) ??
      null
    );
  }, [evalSetsQuery.data, candidateVersion, selectedEvalSetName]);

  useEffect(() => {
    if (candidateVersion) sessionStorage.setItem(STORAGE_KEYS.candidateVersion, candidateVersion);
    else sessionStorage.removeItem(STORAGE_KEYS.candidateVersion);
  }, [candidateVersion]);
  useEffect(() => {
    if (selectedEvalSetName) sessionStorage.setItem(STORAGE_KEYS.evalSetName, selectedEvalSetName);
    else sessionStorage.removeItem(STORAGE_KEYS.evalSetName);
  }, [selectedEvalSetName]);

  useEffect(() => {
    const snaps = snapshotsQuery.data?.snapshots ?? [];
    if (snaps.length > 0 && (!candidateVersion || !snaps.some((s) => s.index_version === candidateVersion))) {
      setCandidateVersion(snaps.find((s) => !s.is_active)?.index_version ?? "");
    }
  }, [snapshotsQuery.data, candidateVersion]);

  const syncUnsubRef = useRef<(() => void) | null>(null);
  const attachSyncJob = useCallback(
    (jobId: string, silent = false) => {
      syncUnsubRef.current?.();
      setSyncJobId(jobId);
      sessionStorage.setItem(STORAGE_KEYS.syncJobId, jobId);
      setSyncRunning(true);
      setSyncError(null);
      setSyncEvents([]);
      setLiveTools([]);
      setActiveLlmTool(null);

      governanceApi
        .getJob<SyncJobResult>(jobId)
        .then((job) => {
          if (job.status === "completed" && job.result) {
            setSyncResult(job.result);
            setLiveTools(job.result.tool_details ?? []);
            if (job.result.candidate_version) setCandidateVersion(job.result.candidate_version);
            if (job.result.eval_set_name) setSelectedEvalSetName(job.result.eval_set_name);
            setUnlockedStep((prev) => (prev < 2 ? 2 : prev));
          }
          syncUnsubRef.current = subscribeJobEvents(jobId, {
            afterSeq: 0,
            onEvent: (ev) => {
              setSyncEvents((prev) =>
                prev.some((x) => x.seq === ev.seq) ? prev : [...prev, ev],
              );
              if (ev.event === "tool_llm_start") {
                setActiveLlmTool({
                  index: Number(ev.payload.index ?? 0),
                  total: Number(ev.payload.total ?? 0),
                  tool_name: String(ev.payload.tool_name ?? ""),
                });
              } else if (ev.event === "tool_processed") {
                const detail = ev.payload.detail as SyncToolDetail | undefined;
                if (detail) {
                  setLiveTools((prev) => {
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
              setSyncResult(res);
              setUnlockedStep((prev) => (prev < 2 ? 2 : prev));
              if (res.tool_details) setLiveTools(res.tool_details);
              if (res.candidate_version) setCandidateVersion(res.candidate_version);
              if (res.eval_set_name) setSelectedEvalSetName(res.eval_set_name);
              qc.invalidateQueries({ queryKey: ["snapshots"] });
              qc.invalidateQueries({ queryKey: ["eval-sets"] });
              qc.invalidateQueries({ queryKey: ["jobs"] });
              qc.invalidateQueries({ queryKey: ["tools"] });
              if (!silent) {
                toast.success(
                  res.candidate_version
                    ? `同步完成：${res.candidate_version}`
                    : `同步完成：无工具变更`,
                );
              }
            },
            onJobError: (err) => {
              setSyncRunning(false);
              setActiveLlmTool(null);
              const msg = `${err.error_type ?? "Error"}: ${err.message ?? "同步失败"}`;
              setSyncError(msg);
              if (!silent) toast.error(msg);
            },
          });
        })
        .catch(() => {
          sessionStorage.removeItem(STORAGE_KEYS.syncJobId);
          setSyncJobId(null);
          setSyncRunning(false);
        });
    },
    [qc],
  );

  const gateUnsubRef = useRef<(() => void) | null>(null);
  const attachGateJob = useCallback(
    (jobId: string, silent = false) => {
      gateUnsubRef.current?.();
      setGateJobId(jobId);
      sessionStorage.setItem(STORAGE_KEYS.gateJobId, jobId);
      setGateRunning(true);
      setGateError(null);
      setGateEvents([]);

      governanceApi
        .getJob<GateJobResult>(jobId)
        .then((job) => {
          if (job.status === "completed" && job.result) {
            setGateResult(job.result);
          }
          gateUnsubRef.current = subscribeJobEvents(jobId, {
            afterSeq: 0,
            onEvent: (ev) => {
              setGateEvents((prev) =>
                prev.some((x) => x.seq === ev.seq) ? prev : [...prev, ev],
              );
            },
            onComplete: (payload) => {
              const res = payload as unknown as GateJobResult;
              setGateRunning(false);
              setGateResult(res);
              qc.invalidateQueries({ queryKey: ["jobs"] });
              if (!silent) {
                if (res.gate?.passed) toast.success(`评测通过：${res.index_version}`);
                else toast.error(`评测未通过：${res.index_version}`);
              }
            },
            onJobError: (err) => {
              setGateRunning(false);
              const msg = `${err.error_type ?? "Error"}: ${err.message ?? "评测失败"}`;
              setGateError(msg);
              if (!silent) toast.error(msg);
            },
          });
        })
        .catch(() => {
          sessionStorage.removeItem(STORAGE_KEYS.gateJobId);
          setGateJobId(null);
          setGateRunning(false);
        });
    },
    [qc],
  );

  const baseUnsubRef = useRef<(() => void) | null>(null);
  const attachBaselineJob = useCallback(
    (jobId: string) => {
      baseUnsubRef.current?.();
      setBaselineJobId(jobId);
      sessionStorage.setItem(STORAGE_KEYS.baselineJobId, jobId);
      setBaselineRunning(true);

      governanceApi
        .getJob(jobId)
        .then(() => {
          baseUnsubRef.current = subscribeJobEvents(jobId, {
            afterSeq: 0,
            onEvent: () => {},
            onComplete: () => {
              setBaselineRunning(false);
              sessionStorage.removeItem(STORAGE_KEYS.baselineJobId);
              qc.invalidateQueries({ queryKey: ["baselines"] });
              qc.invalidateQueries({ queryKey: ["jobs"] });
              toast.success("基线已更新");
            },
            onJobError: (err) => {
              setBaselineRunning(false);
              sessionStorage.removeItem(STORAGE_KEYS.baselineJobId);
              toast.error(`基线生成失败：${err.message ?? ""}`);
            },
          });
        })
        .catch(() => {
          sessionStorage.removeItem(STORAGE_KEYS.baselineJobId);
          setBaselineJobId(null);
          setBaselineRunning(false);
        });
    },
    [qc],
  );

  const initializedRef = useRef(false);
  useEffect(() => {
    if (initializedRef.current) return;
    initializedRef.current = true;
    if (syncJobId) attachSyncJob(syncJobId, true);
    if (gateJobId) attachGateJob(gateJobId, true);
    if (baselineJobId) attachBaselineJob(baselineJobId);
    return () => {
      syncUnsubRef.current?.();
      gateUnsubRef.current?.();
      baseUnsubRef.current?.();
    };
  }, [syncJobId, gateJobId, baselineJobId, attachSyncJob, attachGateJob, attachBaselineJob]);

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
      setUnlockedStep(1);
      setSyncResult(null);
      setGateResult(null);
      setPromoteReceipt(null);
      attachSyncJob(job.job_id);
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
      if (!candidateVersion) throw new Error("请先选择候选版本");
      return governanceApi.startGate({
        candidate_version: candidateVersion,
        baseline_path: activeBaseline?.path ?? null,
        extra_eval_set_name: activeEvalSet?.name ?? null,
        min_cases_per_new_tool: minCasesPerNewTool,
        max_mrr_drop: maxMrrDrop,
        limit: evalLimit.trim() ? Number(evalLimit) : null,
        concurrency: 4,
      });
    },
    onSuccess: (job) => {
      goToStep(4);
      setPromoteReceipt(null);
      attachGateJob(job.job_id);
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
    onSuccess: (job) => {
      attachBaselineJob(job.job_id);
    },
    onError: (err) => {
      toast.error(formatApiError(err));
    },
  });

  const promoteMutation = useMutation({
    mutationFn: () => {
      if (!candidateVersion) throw new Error("缺少待发布版本");
      return governanceApi.promote({
        target_version: candidateVersion,
        keep_recent_versions: keepRecentVersions,
      });
    },
    onSuccess: (res) => {
      setPromoteReceipt(res);
      qc.invalidateQueries({ queryKey: ["system-status"] });
      qc.invalidateQueries({ queryKey: ["snapshots"] });
      qc.invalidateQueries({ queryKey: ["servers"] });
      qc.invalidateQueries({ queryKey: ["tools"] });
      toast.success(`已上线 ${res.active_index_version}`);
    },
    onError: (err) => {
      toast.error(formatApiError(err));
    },
  });

  const fetchedInfo = useMemo(() => {
    const ev = syncEvents.find((e) => e.event === "downstream_fetched");
    return ev?.payload ?? null;
  }, [syncEvents]);

  const gatePassedForCandidate = Boolean(
    gateResult?.gate?.passed && gateResult.index_version === candidateVersion,
  );
  const gateBlockedForCandidate = Boolean(
    gateResult && !gateResult.gate?.passed && gateResult.index_version === candidateVersion,
  );

  const stepStates: Record<StepId, StepVisualState> = {
    1: syncRunning ? "active" : syncResult ? "done" : "idle",
    2:
      unlockedStep < 2
        ? "locked"
        : unlockedStep > 2
          ? "done"
          : currentStep === 2
            ? "active"
            : "idle",
    3:
      unlockedStep < 3
        ? "locked"
        : unlockedStep > 3
          ? "done"
          : currentStep === 3
            ? "active"
            : "idle",
    4: gateRunning
      ? "active"
      : gatePassedForCandidate
        ? "done"
        : gateBlockedForCandidate
          ? "blocked"
          : unlockedStep >= 4 || (!syncRunning && !syncResult && Boolean(candidateVersion))
            ? "idle"
            : "locked",
    5: promoteReceipt
      ? "done"
      : gatePassedForCandidate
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

  const activeIndexVersion = statusQuery.data?.active_index_version ?? null;

  return (
    <div className="space-y-6">
      {/* 标题行 + 单一顶部操作组（无重复按钮） */}
      <div className="flex flex-wrap items-center justify-between gap-4">
        <h1 className="text-[24px] font-semibold tracking-tight text-[#1F1E1C]">
          {STEP_TITLES[currentStep]}
        </h1>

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
              {syncResult && !syncRunning && (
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
                    attachSyncJob(conflictJobId);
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
              <div className="text-xs text-[#6A665E]">候选版本</div>
              <div className="mt-1.5 font-mono text-sm font-semibold text-[#9E4420] break-all">
                {syncResult?.candidate_version || candidateVersion || "无变更"}
              </div>
            </div>
            <div className="lg:px-6">
              <div className="text-xs text-[#6A665E]">新算 / 复用 / 跳过</div>
              <div className="mt-1.5 font-mono text-2xl font-semibold text-[#1F1E1C]">
                {syncResult
                  ? `${syncResult.synced_embedded} / ${syncResult.reused_embeddings} / ${syncResult.unchanged_skipped}`
                  : "—"}
              </div>
              {syncResult && (
                <div className="mt-1 text-xs text-[#8A8479]">
                  {formatMs(syncResult.embed_ms)}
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
            </div>
            <div className="lg:pl-6">
              <div className="text-xs text-[#6A665E]">候选测试题</div>
              <div className="mt-1.5 font-mono text-2xl font-semibold text-[#1F1E1C]">
                {syncResult ? `${syncResult.generated_eval_cases.length} 条` : "—"}
              </div>
            </div>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-4 rounded-xl bg-[#F5FBF7] px-5 py-3.5 text-xs text-[#1E5635]">
            <div className="flex flex-wrap items-center gap-4">
              <span>
                线上版本：<code className="font-mono font-semibold">{syncResult?.isolation_check?.active_index_version_unchanged ?? activeIndexVersion ?? "—"}</code>
              </span>
              <span>·</span>
              <span>
                隔离态新工具：{syncResult?.isolation_check?.isolated_new_tools_count ?? 0} 个（未启用）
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
          activeIndexVersion={activeIndexVersion}
          candidateVersion={candidateVersion}
          onCandidateVersionChange={setCandidateVersion}
          snapshots={snapshotsQuery.data?.snapshots ?? []}
          activeBaseline={activeBaseline}
          activeEvalSet={activeEvalSet}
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
                {activeIndexVersion ?? "—"}
              </code>
              <span className="text-[#9A948A]">→</span>
              <code className="rounded bg-[#FCF4EF] px-2 py-0.5 font-mono text-xs font-semibold text-[#9E4420]">
                {candidateVersion || "—"}
              </code>
              <Badge variant={gatePassedForCandidate ? "success" : "danger"}>
                {gatePassedForCandidate ? "评测已通过" : "评测未通过"}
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
                disabled={!gatePassedForCandidate || promoteMutation.isPending}
                onClick={() => promoteMutation.mutate()}
              >
                {promoteMutation.isPending ? (
                  <>
                    <Loader2 className="h-4 w-4 animate-spin" />
                    发布中...
                  </>
                ) : gatePassedForCandidate ? (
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

          {!gatePassedForCandidate && (
            <div className="flex items-center justify-between rounded-xl bg-[#FBF0EE] px-4 py-3 text-xs text-[#9E2A21]">
              <span>需先通过发布前评测后再执行上线。</span>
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
