import { Suspense } from "react";
import {
  MfaEnrollForm,
  MfaSetupError,
} from "@/components/auth/mfa-enroll-form";
import { AuthShell } from "@/components/auth/auth-shell";
import { prepareTotpEnrollment } from "@/lib/auth/mfa-setup";
import { createClient } from "@/lib/supabase/server";

export default function MfaEnrollPage() {
  return (
    <Suspense
      fallback={
        <AuthShell title="Set up authenticator">
          <p className="text-[13px] text-muted-foreground">Loading...</p>
        </AuthShell>
      }
    >
      <MfaEnrollContent />
    </Suspense>
  );
}

async function MfaEnrollContent() {
  const supabase = await createClient();
  const enrollment = await prepareTotpEnrollment(supabase, "authenticator");
  if (!enrollment) {
    return <MfaSetupError title="Set up authenticator" />;
  }

  return (
    <MfaEnrollForm
      title="Set up authenticator"
      factorId={enrollment.factorId}
      qrCode={enrollment.qrCode}
      secret={enrollment.secret}
    />
  );
}
