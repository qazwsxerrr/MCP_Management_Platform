import * as React from "react";
import { cn } from "@/lib/utils";

export const Input = React.forwardRef<
  HTMLInputElement,
  React.InputHTMLAttributes<HTMLInputElement>
>(({ className, ...props }, ref) => (
  <input
    ref={ref}
    className={cn(
      "flex h-9 w-full rounded-lg border border-[#DCD6CA] bg-white px-3 py-1.5 text-sm text-[#1F1E1C] placeholder:text-[#9C968B] focus:border-[#B4532A] focus:outline-none focus:ring-2 focus:ring-[#B4532A]/15 disabled:cursor-not-allowed disabled:opacity-50",
      className,
    )}
    {...props}
  />
));
Input.displayName = "Input";

export const Textarea = React.forwardRef<
  HTMLTextAreaElement,
  React.TextareaHTMLAttributes<HTMLTextAreaElement>
>(({ className, ...props }, ref) => (
  <textarea
    ref={ref}
    className={cn(
      "flex min-h-[72px] w-full rounded-lg border border-[#DCD6CA] bg-white px-3 py-2 text-sm text-[#1F1E1C] placeholder:text-[#9C968B] focus:border-[#B4532A] focus:outline-none focus:ring-2 focus:ring-[#B4532A]/15 disabled:cursor-not-allowed disabled:opacity-50",
      className,
    )}
    {...props}
  />
));
Textarea.displayName = "Textarea";

export const NativeSelect = React.forwardRef<
  HTMLSelectElement,
  React.SelectHTMLAttributes<HTMLSelectElement>
>(({ className, ...props }, ref) => (
  <select
    ref={ref}
    className={cn(
      "flex h-9 rounded-lg border border-[#DCD6CA] bg-white px-2.5 py-1.5 text-sm text-[#1F1E1C] focus:border-[#B4532A] focus:outline-none focus:ring-2 focus:ring-[#B4532A]/15 disabled:cursor-not-allowed disabled:opacity-50",
      className,
    )}
    {...props}
  />
));
NativeSelect.displayName = "NativeSelect";
