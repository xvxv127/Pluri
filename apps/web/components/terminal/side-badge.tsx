import { cn } from "cn";

type SideBadgeProps = {
  side: "long" | "short";
  className?: string;
};

export function SideBadge({ side, className }: SideBadgeProps) {
  const isLong = side === "long";

  return (
    <span
      className={cn(
        "inline-flex h-5 items-center rounded-[4px] border px-1.5 text-[11px] font-medium tracking-wide",
        isLong
          ? "border-long/40 text-long"
          : "border-short/40 text-short",
        className,
      )}
    >
      {isLong ? "LONG" : "SHORT"}
    </span>
  );
}
