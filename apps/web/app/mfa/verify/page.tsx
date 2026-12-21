import { Suspense } from "react";
import { redirect } from "next/navigation";
import { AuthShell } from "@/components/auth/auth-shell";
import { MfaVerifyForm } from "@/components/auth/mfa-verify-form";
import { createClient } from "@/lib/supabase/server";

export default function MfaVerifyPage() {
  return (
    <Suspense
      fallback={
        <AuthShell title="Authenticator code">
          <p className="text-[13px] text-muted-foreground">Loading...</p>
        </AuthShell>
      }
    >
      <MfaVerifyContent />
    </Suspense>
  );
}

async function MfaVerifyContent() {
  const supabase = await createClient();
  const { data, error } = await supabase.auth.mfa.listFactors();
  const factor = !error ? data?.totp[0] : undefined;
  if (!factor) {
    redirect("/mfa/enroll");
  }

  return <MfaVerifyForm factorId={factor.id} />;
}
