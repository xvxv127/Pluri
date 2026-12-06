export function PageHeader({ title }: { title: string }) {
  return (
    <header className="flex h-8 shrink-0 items-center border-b border-border px-3 text-[13px] font-medium text-foreground">
      {title}
    </header>
  );
}
