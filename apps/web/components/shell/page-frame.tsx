import { PageHeader } from "@/components/shell/page-header";
import { Panel } from "@/components/terminal/panel";

export function PageFrame({
  title,
  panelTitle,
  children,
}: {
  title: string;
  panelTitle: string;
  children: React.ReactNode;
}) {
  return (
    <div className="flex h-full min-h-0 flex-col overflow-auto">
      <PageHeader title={title} />
      <div className="p-3">
        <Panel title={panelTitle}>
          <div className="flex flex-col items-start gap-3 text-[13px] text-muted-foreground">
            {children}
          </div>
        </Panel>
      </div>
    </div>
  );
}
