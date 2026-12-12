import * as React from "react";
import { Slot } from "@radix-ui/react-slot";
import { cva, type VariantProps } from "class-variance-authority";
import { cn } from "@/lib/utils";

const buttonVariants = cva(
  "inline-flex items-center justify-center gap-1.5 whitespace-nowrap rounded-lg text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#B4532A]/30 disabled:pointer-events-none disabled:opacity-45 cursor-pointer",
  {
    variants: {
      variant: {
        default: "bg-[#22211F] text-white hover:bg-[#35332F] shadow-xs",
        accent: "bg-[#B4532A] text-white hover:bg-[#9C4420] shadow-xs",
        outline:
          "border border-[#DCD6CA] bg-white text-[#1F1E1C] hover:bg-[#F7F5F0] shadow-2xs",
        secondary: "bg-[#F3EFE8] text-[#1F1E1C] hover:bg-[#E9E3D8]",
        ghost: "text-[#5C574F] hover:bg-[#F3EFE8] hover:text-[#1F1E1C]",
        destructive: "bg-[#B9382C] text-white hover:bg-[#9E2E24] shadow-xs",
        "destructive-outline":
          "border border-[#E9C4BF] bg-[#FDF0EE] text-[#B9382C] hover:bg-[#FAE2DF]",
      },
      size: {
        default: "h-9 px-3.5 py-2",
        sm: "h-8 rounded-md px-2.5 text-xs",
        xs: "h-7 rounded-md px-2 text-xs",
        lg: "h-10 rounded-lg px-5",
        icon: "h-8 w-8",
      },
    },
    defaultVariants: {
      variant: "default",
      size: "default",
    },
  },
);

export interface ButtonProps
  extends React.ButtonHTMLAttributes<HTMLButtonElement>,
    VariantProps<typeof buttonVariants> {
  asChild?: boolean;
}

export const Button = React.forwardRef<HTMLButtonElement, ButtonProps>(
  ({ className, variant, size, asChild = false, ...props }, ref) => {
    const Comp = asChild ? Slot : "button";
    return (
      <Comp
        className={cn(buttonVariants({ variant, size, className }))}
        ref={ref}
        {...props}
      />
    );
  },
);
Button.displayName = "Button";
