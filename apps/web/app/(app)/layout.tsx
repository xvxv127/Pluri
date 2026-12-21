import { Suspense } from "react";
import { redirect } from "next/navigation";
import { AppShell } from "@/components/shell/app-shell";
import { decideAppLayoutGate } from "@/lib/auth/mfa-gate";
import { countVerifiedTotpFactors } from "@/lib/auth/mfa-setup";
import { getUserEmail } from "@/lib/auth/user-email";
import { createClient } from "@/lib/supabase/server";

export default function AppLayout({ children }: { children: React.ReactNode }) {
  return (
    <Suspense fallback={null}>
      <SignedInShell>{children}</SignedInShell>
    </Suspense>
  );
}

async function SignedInShell({ children }: { children: React.ReactNode }) {
  const supabase = await createClient();
  const { data: aalData, error: aalError } =
    await supabase.auth.mfa.getAuthenticatorAssuranceLevel();
  const currentLevel = aalError ? null : (aalData?.currentLevel ?? null);
  const nextLevel = aalError ? null : (aalData?.nextLevel ?? null);

  let verifiedFactorCount = 0;
  if (currentLevel === "aal2") {
    const { data: listed, error: listError } =
      await supabase.auth.mfa.listFactors();
    if (!listError && listed) {
      verifiedFactorCount = countVerifiedTotpFactors(listed);
    }
  }

  const decision = decideAppLayoutGate({
    currentLevel,
    nextLevel,
    verifiedFactorCount,
  });
  if (decision.action === "redirect") {
    redirect(decision.to);
  }

  const email = await getUserEmail();
  return <AppShell email={email}>{children}</AppShell>;
}
