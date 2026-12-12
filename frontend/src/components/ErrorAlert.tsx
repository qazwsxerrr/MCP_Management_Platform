import { AlertCircle } from "lucide-react";
import { formatApiError } from "@/api/client";
import { cn } from "@/lib/utils";

interface ErrorAlertProps {
  error: unknown;
  title?: string;
  className?: string;
}

export function ErrorAlert({ error, title = "请求失败", className }: ErrorAlertProps) {
  if (!error) return null;
  return (
    <div
      role="alert"
      className={cn(
        "flex items-start gap-2.5 rounded-lg border border-[#F0C8C3] bg-[#FDF0EE] px-3.5 py-2.5 text-sm text-[#9E2A21]",
        className,
      )}
    >
      <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-[#B9382C]" />
      <div className="min-w-0 flex-1">
        <div className="font-medium text-[#8C231B]">{title}</div>
        <div className="mt-0.5 break-all font-mono text-xs leading-relaxed">
          {formatApiError(error)}
        </div>
      </div>
    </div>
  );
}
