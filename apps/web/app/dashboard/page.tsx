import { LogoutButton } from "@/components/auth/logout-button";

export default function DashboardPage() {
  return (
    <main className="flex min-h-full flex-1 flex-col items-center justify-center gap-4 bg-background px-6 text-center">
      <h1 className="text-[16px] font-medium text-foreground">
        Dashboard (coming soon)
      </h1>
      <LogoutButton />
    </main>
  );
}
