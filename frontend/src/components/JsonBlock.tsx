import { useState } from "react";
import { Check, Copy } from "lucide-react";
import { cn } from "@/lib/utils";

interface JsonBlockProps {
  data: unknown;
  maxHeightClass?: string;
  className?: string;
}

export function JsonBlock({
  data,
  maxHeightClass = "max-h-72",
  className,
}: JsonBlockProps) {
  const [copied, setCopied] = useState(false);
  const formatted =
    typeof data === "string" ? data : JSON.stringify(data, null, 2);

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(formatted);
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      // Clipboard API may be unavailable in restricted contexts
    }
  };

  return (
    <div
      className={cn(
        "relative rounded-lg border border-[#E8E5DF] bg-[#F8F6F2]",
        className,
      )}
    >
      <button
        type="button"
        onClick={handleCopy}
        className="absolute right-2 top-2 inline-flex items-center gap-1 rounded-md border border-[#E2DDD3] bg-white px-2 py-1 text-[11px] text-[#6A665E] hover:bg-[#F5F2EB] hover:text-[#1F1E1C] cursor-pointer"
      >
        {copied ? <Check className="h-3 w-3 text-[#1E7A4C]" /> : <Copy className="h-3 w-3" />}
        {copied ? "已复制" : "复制"}
      </button>
      <pre
        className={cn(
          "overflow-auto p-3 pr-16 font-mono text-[11px] leading-relaxed text-[#2F2C27] whitespace-pre-wrap break-all",
          maxHeightClass,
        )}
      >
        {formatted}
      </pre>
    </div>
  );
}
