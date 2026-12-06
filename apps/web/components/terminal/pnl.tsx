import { cn } from "cn";
import {
  formatDisplayNumber,
  signFromNumericString,
} from "@/lib/numeric-display";
import { Num } from "@/components/terminal/num";

type PnlProps = {
  value: string;
  decimals?: number;
  align?: "left" | "right";
  className?: string;
};

export function Pnl({ value, decimals, align = "left", className }: PnlProps) {
  const sign = signFromNumericString(value);
  const formatted = formatDisplayNumber(value, decimals);
  const shown =
    sign === "positive" && !formatted.startsWith("+")
      ? `+${formatted}`
      : formatted;

  return (
    <Num
      value={shown}
      align={align}
      className={cn(
        sign === "positive" && "text-long",
        sign === "negative" && "text-short",
        sign === "zero" && "text-muted-foreground",
        className,
      )}
    />
  );
}
