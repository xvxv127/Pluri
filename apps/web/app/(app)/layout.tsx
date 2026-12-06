import { Suspense } from "react";
import { AppShell } from "@/components/shell/app-shell";
import { getUserEmail } from "@/lib/auth/user-email";

export default function AppLayout({ children }: { children: React.ReactNode }) {
  return (
    <Suspense fallback={<AppShell email={null}>{children}</AppShell>}>
      <SignedInShell>{children}</SignedInShell>
    </Suspense>
  );
}

async function SignedInShell({ children }: { children: React.ReactNode }) {
  const email = await getUserEmail();
  return <AppShell email={email}>{children}</AppShell>;
}
