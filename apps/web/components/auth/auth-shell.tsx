import { Panel } from "@/components/terminal/panel";

export function AuthShell({
  title,
  children,
}: {
  title: string;
  children: React.ReactNode;
}) {
  return (
    <main className="flex min-h-full flex-1 items-center justify-center bg-background px-4 py-8">
      <div className="w-full max-w-sm">
        <p className="mb-3 text-center text-[16px] font-medium tracking-tight text-foreground">
          Pluri
        </p>
        <Panel title={title}>{children}</Panel>
      </div>
    </main>
  );
}
