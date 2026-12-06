import { cn } from "cn";
import { formatDisplayNumber } from "@/lib/numeric-display";

type NumProps = {
  value: string;
  decimals?: number;
  prefix?: string;
  suffix?: string;
  align?: "left" | "right";
  className?: string;
};

export function Num({
  value,
  decimals,
  prefix = "",
  suffix = "",
  align = "left",
  className,
}: NumProps) {
  return (
    <span
      className={cn(
        "font-mono text-[13px] leading-none tabular-nums",
        align === "right" && "block w-full text-right",
        className,
      )}
    >
      {prefix}
      {formatDisplayNumber(value, decimals)}
      {suffix}
    </span>
  );
}
