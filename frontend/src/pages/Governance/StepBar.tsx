import { AlertCircle, Check, Lock } from "lucide-react";
import { cn } from "@/lib/utils";

export type StepId = 1 | 2 | 3 | 4 | 5;
export type StepVisualState = "idle" | "active" | "done" | "blocked" | "locked";

export const GOVERNANCE_STEPS: Array<{ id: StepId; label: string }> = [
  { id: 1, label: "拉取工具" },
  { id: 2, label: "描述整理" },
  { id: 3, label: "待发预入库" },
  { id: 4, label: "发布前评测" },
  { id: 5, label: "发布上线" },
];

interface StepBarProps {
  currentStep: StepId;
  states: Record<StepId, StepVisualState>;
  onSelectStep: (step: StepId) => void;
}

export function StepBar({ currentStep, states, onSelectStep }: StepBarProps) {
  return (
    <div className="flex items-center justify-between gap-2 overflow-x-auto py-1">
      {GOVERNANCE_STEPS.map((step, idx) => {
        const st = states[step.id];
        const isSelected = currentStep === step.id;
        return (
          <div key={step.id} className="flex min-w-0 flex-1 items-center last:flex-none">
            <button
              type="button"
              disabled={st === "locked"}
              onClick={() => onSelectStep(step.id)}
              className={cn(
                "inline-flex shrink-0 items-center gap-2 rounded-full px-2.5 py-1 text-[13px] transition-colors",
                st === "locked"
                  ? "cursor-not-allowed opacity-70"
                  : isSelected
                    ? "bg-[#F5F2EC] font-medium cursor-pointer"
                    : "hover:bg-[#FAF8F4] cursor-pointer",
              )}
            >
              <span
                className={cn(
                  "flex h-5 w-5 items-center justify-center rounded-full border text-[11px] font-semibold transition-colors",
                  st === "done" && "border-[#4D9A58] bg-[#4D9A58] text-white",
                  st === "blocked" && "border-[#C43C31] bg-white text-[#C43C31]",
                  st === "active" && "border-[#B4532A] bg-[#B4532A] text-white",
                  st === "locked" && "border-[#D7D2C8] bg-[#F5F3EE] text-[#9A948A]",
                  st === "idle" &&
                    (isSelected
                      ? "border-[#22211F] bg-[#22211F] text-white"
                      : "border-[#D5CFC4] bg-white text-[#7A746A]"),
                )}
              >
                {st === "done" ? (
                  <Check className="h-3 w-3 stroke-[2.8]" />
                ) : st === "blocked" ? (
                  <AlertCircle className="h-3.5 w-3.5" />
                ) : st === "locked" ? (
                  <Lock className="h-2.5 w-2.5" />
                ) : (
                  step.id
                )}
              </span>
              <span
                className={cn(
                  "whitespace-nowrap",
                  st === "blocked" && "font-medium text-[#B9382C]",
                  st === "locked" && "text-[#9A948A]",
                  st === "active" && "font-medium text-[#B4532A]",
                  (st === "done" || st === "idle") &&
                    (isSelected ? "text-[#1F1E1C]" : "text-[#4D4942]"),
                )}
              >
                {step.label}
              </span>
            </button>

            {idx < GOVERNANCE_STEPS.length - 1 && (
              <div className="mx-3 h-px flex-1 min-w-5 bg-[#E8E4DC]" />
            )}
          </div>
        );
      })}
    </div>
  );
}
