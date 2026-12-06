import { cn } from "cn";

const states = {
  connected: { dot: "bg-long", label: "Connected" },
  degraded: { dot: "bg-warning", label: "Degraded" },
  disconnected: { dot: "bg-short", label: "Disconnected" },
  unknown: { dot: "bg-faint", label: "Unknown" },
} as const;

type StatusDotProps = {
  status: keyof typeof states;
  className?: string;
};

export function StatusDot({ status, className }: StatusDotProps) {
  const state = states[status];

  return (
    <span
      className={cn(
        "inline-flex items-center gap-1.5 text-[13px] text-foreground",
        className,
      )}
    >
      <span className={cn("size-1.5 shrink-0 rounded-full", state.dot)} />
      {state.label}
    </span>
  );
}
