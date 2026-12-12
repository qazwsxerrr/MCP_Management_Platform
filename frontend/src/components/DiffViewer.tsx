import { diffChars } from "diff";
import { cn } from "@/lib/utils";

interface DiffViewerProps {
  oldText: string;
  newText: string;
  oldLabel?: string;
  newLabel?: string;
  className?: string;
}

export function DiffViewer({
  oldText,
  newText,
  oldLabel = "原始描述 (raw_description)",
  newLabel = "整理后描述 (description)",
  className,
}: DiffViewerProps) {
  const parts = diffChars(oldText || "", newText || "");
  const identical = (oldText || "") === (newText || "");

  return (
    <div className={cn("space-y-2.5", className)}>
      <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
        <div className="rounded-lg border border-[#E8E5DF] bg-[#FAF8F5] p-3">
          <div className="mb-1 text-[11px] font-medium text-[#7A746A]">{oldLabel}</div>
          <p className="whitespace-pre-wrap break-words text-xs leading-relaxed text-[#3E3B36]">
            {oldText || <span className="text-[#9E988E]">（空）</span>}
          </p>
        </div>
        <div className="rounded-lg border border-[#E8E5DF] bg-white p-3">
          <div className="mb-1 text-[11px] font-medium text-[#7A746A]">{newLabel}</div>
          <p className="whitespace-pre-wrap break-words text-xs leading-relaxed text-[#1F1E1C]">
            {newText || <span className="text-[#9E988E]">（空）</span>}
          </p>
        </div>
      </div>

      <div className="rounded-lg border border-[#E8E5DF] bg-white p-3">
        <div className="mb-1.5 flex items-center justify-between text-[11px] text-[#7A746A]">
          <span>字符级 Diff 对比</span>
          {identical && <span className="text-[#1E7A4C]">内容一致，无差异</span>}
        </div>
        <div className="whitespace-pre-wrap break-words text-xs leading-6">
          {parts.map((part, idx) => (
            <span
              key={idx}
              className={cn(
                part.added && "rounded bg-[#DDF3E4] px-0.5 text-[#145A32]",
                part.removed && "rounded bg-[#FCE3E0] px-0.5 text-[#9E2A21] line-through",
                !part.added && !part.removed && "text-[#423E38]",
              )}
            >
              {part.value}
            </span>
          ))}
        </div>
      </div>
    </div>
  );
}
