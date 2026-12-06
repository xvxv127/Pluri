import { cn } from "cn";

type PanelProps = {
  title: string;
  children: React.ReactNode;
  className?: string;
  bodyClassName?: string;
};

export function Panel({ title, children, className, bodyClassName }: PanelProps) {
  return (
    <section
      className={cn("rounded-[4px] border border-border bg-panel", className)}
    >
      <header className="border-b border-border px-2.5 py-1 text-[11px] font-medium tracking-wide text-muted-foreground uppercase">
        {title}
      </header>
      <div className={cn("p-2.5", bodyClassName)}>{children}</div>
    </section>
  );
}
