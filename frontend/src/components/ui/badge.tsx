import * as React from "react";
import { cva, type VariantProps } from "class-variance-authority";
import { cn } from "@/lib/utils";

const badgeVariants = cva(
  "inline-flex items-center gap-1 rounded-md border px-2 py-0.5 text-xs font-medium transition-colors whitespace-nowrap",
  {
    variants: {
      variant: {
        neutral: "border-[#E4DFD5] bg-[#F6F4EF] text-[#57524A]",
        accent: "border-[#E8CFC2] bg-[#F7EBE4] text-[#9E4420]",
        success: "border-[#C6E5D3] bg-[#ECF7F0] text-[#1E7A4C]",
        danger: "border-[#F0C8C3] bg-[#FDF0EE] text-[#B9382C]",
        warning: "border-[#F1DBB7] bg-[#FEF6EA] text-[#A86214]",
        info: "border-[#C9DCF0] bg-[#EEF5FC] text-[#245C94]",
      },
    },
    defaultVariants: {
      variant: "neutral",
    },
  },
);

export interface BadgeProps
  extends React.HTMLAttributes<HTMLSpanElement>,
    VariantProps<typeof badgeVariants> {}

export function Badge({ className, variant, ...props }: BadgeProps) {
  return <span className={cn(badgeVariants({ variant }), className)} {...props} />;
}
