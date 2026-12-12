import { useState } from "react";
import { Clock, Info } from "lucide-react";
import { Button } from "@/components/ui/button";
import type { ParsedInterrupt } from "./types";

interface ApprovalCardProps {
  interrupt: ParsedInterrupt;
  onDecision: (interruptId: string, approved: boolean, rejectReason?: string) => void;
  submitting: boolean;
}

function formatArgValue(val: unknown): string {
  if (val === null || val === undefined) return "null";
  if (typeof val === "string") return val;
  if (typeof val === "number" || typeof val === "boolean") return String(val);
  try {
    return JSON.stringify(val);
  } catch {
    return String(val);
  }
}

export function ApprovalCard({
  interrupt,
  onDecision,
  submitting,
}: ApprovalCardProps) {
  const [rejectReason, setRejectReason] = useState("");
  const [showRejectInput, setShowRejectInput] = useState(false);

  const argEntries = Object.entries(interrupt.args);
  const canApprove = interrupt.allowedDecisions.includes("approve");
  const canReject = interrupt.allowedDecisions.includes("reject");

  return (
    <div
      data-testid="approval-card"
      data-interrupt-id={interrupt.id}
      data-tool-name={interrupt.toolName}
      className="rounded-xl border border-[#F1DBB7] bg-[#FFFDF9] p-4 shadow-2xs space-y-3"
    >
      {/* 头部：等待人工审批（不含旧 action 徽章） */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Clock className="h-4 w-4 text-[#C6771A]" />
          <span className="text-sm font-semibold text-[#1F1E1C]">
            等待人工审批
          </span>
        </div>
        {interrupt.schemaVersion && (
          <span className="font-mono text-[11px] text-[#8A8479]">
            schema v{interrupt.schemaVersion}
          </span>
        )}
      </div>

      {/* 目标工具与 server / category */}
      <div className="space-y-1 text-xs">
        <div className="flex flex-wrap items-center gap-2">
          <span className="w-12 shrink-0 text-[#7A746A]">工具：</span>
          <code className="rounded bg-[#F3EFE8] px-1.5 py-0.5 font-mono font-semibold text-[#1F1E1C]">
            {interrupt.toolName}
          </code>
        </div>
        {(interrupt.serverName || interrupt.category) && (
          <div className="flex flex-wrap items-center gap-2">
            <span className="w-12 shrink-0 text-[#7A746A]">来源：</span>
            <span className="font-mono text-[#4D4942]">
              {interrupt.serverName ?? "unknown"}
              {interrupt.category ? ` / ${interrupt.category}` : ""}
            </span>
          </div>
        )}
      </div>

      {/* 入参表 */}
      <div className="overflow-hidden rounded-lg border border-[#EAE5DC] bg-white">
        {argEntries.length > 0 ? (
          <table className="w-full text-left text-xs">
            <tbody className="divide-y divide-[#F2EFE8]">
              {argEntries.map(([key, value]) => (
                <tr key={key}>
                  <td className="w-36 shrink-0 bg-[#FAF9F6] px-3 py-2 align-top font-mono font-medium text-[#4D4942]">
                    {key}
                  </td>
                  <td className="px-3 py-2 align-top font-mono text-[#1F1E1C] break-all whitespace-pre-wrap">
                    {formatArgValue(value)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : (
          <div className="px-3 py-2 text-xs text-[#8A8479]">无业务参数</div>
        )}
      </div>

      {interrupt.description && (
        <div className="flex items-start gap-1.5 text-[11px] text-[#7A746A]">
          <Info className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[#969086]" />
          <span>{interrupt.description}</span>
        </div>
      )}

      {/* 可选拒绝理由输入 */}
      {showRejectInput && (
        <div className="flex items-center gap-2">
          <input
            type="text"
            value={rejectReason}
            onChange={(e) => setRejectReason(e.target.value)}
            placeholder="可选：填写拒绝理由（默认“用户拒绝执行”）"
            disabled={submitting}
            data-testid="reject-reason-input"
            className="h-8 flex-1 rounded-md border border-[#DCD6CA] bg-white px-2.5 text-xs text-[#1F1E1C] placeholder:text-[#969086] focus:border-[#B4532A] focus:outline-none"
          />
          <Button
            type="button"
            variant="destructive"
            size="sm"
            disabled={submitting}
            data-testid="confirm-reject-btn"
            onClick={() =>
              onDecision(
                interrupt.id,
                false,
                rejectReason.trim() || "用户拒绝执行",
              )
            }
          >
            确认拒绝
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            disabled={submitting}
            onClick={() => setShowRejectInput(false)}
          >
            取消
          </Button>
        </div>
      )}

      {/* 审批操作按钮 */}
      {!showRejectInput && (
        <div className="flex items-center justify-end gap-2 pt-1">
          {canReject && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={submitting}
              data-testid="reject-btn"
              onClick={() => setShowRejectInput(true)}
            >
              拒绝
            </Button>
          )}
          {canApprove && (
            <Button
              type="button"
              variant="default"
              size="sm"
              disabled={submitting}
              data-testid="approve-btn"
              onClick={() => onDecision(interrupt.id, true)}
            >
              批准本次调用
            </Button>
          )}
        </div>
      )}
    </div>
  );
}
