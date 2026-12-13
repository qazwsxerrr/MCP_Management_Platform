import { useEffect, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import * as Collapsible from "@radix-ui/react-collapsible";
import { ChevronDown, ChevronRight } from "lucide-react";
import { toast } from "sonner";
import { governanceApi, type OverrideResponse, type SyncToolDetail } from "@/api/governance";
import { formatApiError } from "@/api/client";
import { formatMs } from "@/lib/utils";
import { DiffViewer } from "@/components/DiffViewer";
import { JsonBlock } from "@/components/JsonBlock";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/input";
import {
  Dialog,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  SheetContent,
} from "@/components/ui/dialog";

const GOVERNANCE_MODE_LABELS: Record<string, string> = {
  rewrite_and_classify: "重写与分类",
  classify_only_keep_raw: "保留原描述仅分类",
  reused_cached_rewrite: "复用历史结果",
  disabled_missing: "待禁用",
};

const QUALITY_ISSUE_LABELS: Record<string, string> = {
  description_too_short: "描述过短",
  description_too_long: "描述过长",
  unstructured_or_api_noise: "含接口噪音",
  non_chinese_description: "非中文描述",
  contrastive_or_negative_clause: "含对比/否定句",
  missing_param_description: "参数缺说明",
  possible_missing_enum: "可能缺枚举",
};

const STATUS_LABELS: Record<string, string> = {
  added: "新增",
  updated: "更新",
  unchanged: "未变更",
  disabled_manual: "已停用",
  disabled_missing: "下游已移除",
};

interface ToolReviewDrawerProps {
  tool: SyncToolDetail | null;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  releaseId?: string | null;
  candidateVersion?: string;
  readOnly?: boolean;
  onDescriptionSaved?: (res: OverrideResponse) => void;
}

export function ToolReviewDrawer({ tool, open, onOpenChange, releaseId, candidateVersion, readOnly = false, onDescriptionSaved }: ToolReviewDrawerProps) {
  const qc = useQueryClient();
  const [showPrompts, setShowPrompts] = useState(false);
  const [showOutput, setShowOutput] = useState(false);
  const [draftDesc, setDraftDesc] = useState("");

  useEffect(() => {
    if (tool) setDraftDesc(tool.effective_description || tool.description || "");
  }, [tool?.tool_name, tool?.effective_description, tool?.description]);

  const canEdit = Boolean(!readOnly && tool && releaseId && candidateVersion && tool.status_badge !== "disabled_missing");
  const saveOverrideMutation = useMutation({
    mutationFn: (nextOverride: string | null) =>
      governanceApi.applyOverride({
        tool_name: tool!.tool_name,
        description_override: nextOverride,
        base_version: candidateVersion!,
        release_id: releaseId || null,
      }),
    onSuccess: (res) => {
      if (releaseId) qc.invalidateQueries({ queryKey: ["release", releaseId] });
      qc.invalidateQueries({ queryKey: ["releases"] });
      qc.invalidateQueries({ queryKey: ["snapshots"] });
      setDraftDesc(res.effective_description);
      onDescriptionSaved?.(res);
      toast.success(res.description_override ? `已保存 ${res.tool_name} 描述` : `已恢复 ${res.tool_name} 整理后描述`);
    },
    onError: (err) => toast.error(formatApiError(err)),
  });

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <SheetContent widthClass="max-w-2xl">
        {tool && (
          <>
            <div className="border-b border-[#EFECE5] px-6 py-4 pr-12">
              <DialogHeader>
                <div className="flex flex-wrap items-center gap-2">
                  <DialogTitle className="font-mono text-base">{tool.tool_name}</DialogTitle>
                  <Badge
                    variant={
                      tool.status_badge === "added"
                        ? "success"
                        : tool.status_badge === "updated"
                          ? "accent"
                          : tool.status_badge === "disabled_missing"
                            ? "danger"
                            : "neutral"
                    }
                  >
                    {STATUS_LABELS[tool.status_badge] ?? tool.status_badge}
                  </Badge>
                  {tool.schema_bumped && <Badge variant="warning">Schema 更新</Badge>}
                </div>
                <DialogDescription className="mt-1 flex flex-wrap items-center gap-3 text-xs">
                  <span>{tool.server_name}</span>
                  <span>·</span>
                  <span>域：{tool.category || "—"}</span>
                  <span>·</span>
                  <span className="font-mono">{tool.schema_version || "—"}</span>
                  <span>·</span>
                  <span>{tool.require_approval ? "需审批" : "免审批"}</span>
                </DialogDescription>
              </DialogHeader>
            </div>

            <div className="flex-1 space-y-6 overflow-y-auto px-6 py-5 text-xs">
              {/* 描述对比 */}
              <section className="space-y-2.5">
                <h4 className="text-xs font-semibold text-[#1F1E1C]">描述对比</h4>
                <DiffViewer
                  oldText={tool.raw_description ?? ""}
                  newText={tool.description ?? ""}
                  oldLabel="原始描述"
                  newLabel="整理后描述"
                />
                {canEdit ? (
                  <div className="space-y-2">
                    <Textarea rows={3} value={draftDesc} onChange={(e) => setDraftDesc(e.target.value)} className="text-xs leading-relaxed" />
                    <div className="flex items-center justify-between">
                      {tool.description_override ? (
                        <button type="button" disabled={saveOverrideMutation.isPending} onClick={() => saveOverrideMutation.mutate(null)} className="text-[11px] text-[#8A8479] hover:text-[#1F1E1C] cursor-pointer">
                          恢复重写描述
                        </button>
                      ) : <span />}
                      <Button type="button" size="xs" disabled={saveOverrideMutation.isPending || !draftDesc.trim()} onClick={() => saveOverrideMutation.mutate(draftDesc.trim())}>
                        {saveOverrideMutation.isPending ? "保存中..." : "保存并重建候选"}
                      </Button>
                    </div>
                  </div>
                ) : (
                  tool.description_override && (
                    <div className="rounded-lg border border-[#E8CFC2] bg-[#FCF6F2] p-3">
                      <div className="font-medium text-[#9E4420]">人工覆盖描述</div>
                      <p className="mt-1 leading-relaxed text-[#2F2C27]">{tool.effective_description}</p>
                    </div>
                  )
                )}
              </section>

              {/* 质检与约束 */}
              <section className="space-y-2.5">
                <h4 className="text-xs font-semibold text-[#1F1E1C]">质检与能力边界</h4>
                <div className="space-y-2 rounded-lg border border-[#EAE6DF] bg-[#FAF9F6] p-3.5">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="text-[#7A746A]">处理方式：</span>
                    <span className="font-medium text-[#1F1E1C]">
                      {GOVERNANCE_MODE_LABELS[tool.governance_mode] ?? tool.governance_mode}
                    </span>
                  </div>
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="text-[#7A746A]">质检项：</span>
                    {tool.quality_issues && tool.quality_issues.length > 0 ? (
                      tool.quality_issues.map((issue) => (
                        <Badge key={issue} variant="warning">
                          {QUALITY_ISSUE_LABELS[issue] ?? issue}
                        </Badge>
                      ))
                    ) : (
                      <span className="text-[#4D4942]">无问题</span>
                    )}
                  </div>
                  {tool.constraints && tool.constraints.length > 0 && (
                    <div className="pt-1">
                      <div className="mb-1 text-[#7A746A]">约束条件：</div>
                      <ul className="list-disc space-y-1 pl-4 text-[#3E3B36]">
                        {tool.constraints.map((c, i) => (
                          <li key={i}>{c}</li>
                        ))}
                      </ul>
                    </div>
                  )}
                </div>
              </section>

              {/* 参数补丁与安全配置 */}
              <section className="space-y-2.5">
                <h4 className="text-xs font-semibold text-[#1F1E1C]">元数据与安全配置</h4>
                <div className="grid grid-cols-2 gap-3 rounded-lg border border-[#EAE6DF] bg-white p-3.5 sm:grid-cols-3">
                  <div>
                    <div className="text-[11px] text-[#7A746A]">业务域</div>
                    <div className="mt-0.5 font-mono font-medium">{tool.category || "—"}</div>
                  </div>
                  <div>
                    <div className="text-[11px] text-[#7A746A]">人工审批</div>
                    <div className="mt-0.5 font-medium">
                      {tool.require_approval ? "需审批" : "免审批"}
                    </div>
                  </div>
                  <div>
                    <div className="text-[11px] text-[#7A746A]">可见角色</div>
                    <div className="mt-0.5 font-mono">{(tool.target_roles ?? []).join(", ") || "—"}</div>
                  </div>
                  {tool.security_normalization && (
                    <>
                      <div>
                        <div className="text-[11px] text-[#7A746A]">缓存策略</div>
                        <div className="mt-0.5 font-mono">
                          {tool.security_normalization.cache_scope} /{" "}
                          {tool.security_normalization.cacheable ? "可缓存" : "不缓存"}
                        </div>
                      </div>
                      <div>
                        <div className="text-[11px] text-[#7A746A]">剥离保留字段</div>
                        <div className="mt-0.5 font-mono">
                          {tool.security_normalization.stripped_reserved_fields.join(", ") || "无"}
                        </div>
                      </div>
                      <div>
                        <div className="text-[11px] text-[#7A746A]">主表初始状态</div>
                        <div className="mt-0.5">
                          {tool.security_normalization.isolated_registry_enabled ? "已启用" : "未启用"}
                        </div>
                      </div>
                    </>
                  )}
                </div>

                {tool.applied_param_patches &&
                  Object.keys(tool.applied_param_patches).length > 0 && (
                    <div>
                      <div className="mb-1 text-[11px] text-[#7A746A]">参数补丁</div>
                      <JsonBlock data={tool.applied_param_patches} maxHeightClass="max-h-40" />
                    </div>
                  )}
              </section>

              {/* 模型调用记录 */}
              {tool.llm_trace && (
                <section className="space-y-2.5">
                  <h4 className="text-xs font-semibold text-[#1F1E1C]">模型调用记录</h4>
                  <div className="space-y-2.5 rounded-lg border border-[#EAE6DF] bg-white p-3.5">
                    <div className="flex flex-wrap items-center gap-3 text-[#4D4942]">
                      <span>
                        模型：<code className="font-mono text-[#1F1E1C]">{tool.llm_trace.model_used}</code>
                      </span>
                      <span>耗时：{formatMs(tool.llm_trace.latency_ms)}</span>
                      {tool.llm_trace.used_fallback && (
                        <Badge variant="warning">
                          备模型 ({tool.llm_trace.fallback_reason || "主模型异常"})
                        </Badge>
                      )}
                    </div>

                    <Collapsible.Root open={showPrompts} onOpenChange={setShowPrompts}>
                      <Collapsible.Trigger className="flex w-full items-center justify-between rounded-md bg-[#F6F4EF] px-3 py-1.5 text-left font-medium text-[#3E3B36] hover:bg-[#EFECE4] cursor-pointer">
                        <span>模型输入</span>
                        {showPrompts ? (
                          <ChevronDown className="h-3.5 w-3.5" />
                        ) : (
                          <ChevronRight className="h-3.5 w-3.5" />
                        )}
                      </Collapsible.Trigger>
                      <Collapsible.Content className="mt-2 space-y-2">
                        {tool.llm_trace.input?.system_prompt && (
                          <JsonBlock data={tool.llm_trace.input.system_prompt} maxHeightClass="max-h-44" />
                        )}
                        {tool.llm_trace.input?.user_prompt && (
                          <JsonBlock data={tool.llm_trace.input.user_prompt} maxHeightClass="max-h-52" />
                        )}
                      </Collapsible.Content>
                    </Collapsible.Root>

                    <Collapsible.Root open={showOutput} onOpenChange={setShowOutput}>
                      <Collapsible.Trigger className="flex w-full items-center justify-between rounded-md bg-[#F6F4EF] px-3 py-1.5 text-left font-medium text-[#3E3B36] hover:bg-[#EFECE4] cursor-pointer">
                        <span>结构化输出</span>
                        {showOutput ? (
                          <ChevronDown className="h-3.5 w-3.5" />
                        ) : (
                          <ChevronRight className="h-3.5 w-3.5" />
                        )}
                      </Collapsible.Trigger>
                      <Collapsible.Content className="mt-2">
                        <JsonBlock data={tool.llm_trace.output} maxHeightClass="max-h-56" />
                      </Collapsible.Content>
                    </Collapsible.Root>
                  </div>
                </section>
              )}

              {/* 生成的测试题 */}
              {tool.candidate_eval_cases && tool.candidate_eval_cases.length > 0 && (
                <section className="space-y-2">
                  <h4 className="text-xs font-semibold text-[#1F1E1C]">
                    候选测试题 ({tool.candidate_eval_cases.length})
                  </h4>
                  <div className="divide-y divide-[#F0EDE6] rounded-lg border border-[#EAE6DF] bg-white">
                    {tool.candidate_eval_cases.map((c) => (
                      <div key={c.id} className="px-3.5 py-2">
                        <div className="text-[#1F1E1C]">{c.query}</div>
                        <div className="mt-0.5 font-mono text-[11px] text-[#8A8479]">
                          {c.roles.join(", ")}
                        </div>
                      </div>
                    ))}
                  </div>
                </section>
              )}
            </div>
          </>
        )}
      </SheetContent>
    </Dialog>
  );
}
