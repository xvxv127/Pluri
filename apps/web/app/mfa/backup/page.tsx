import { Suspense } from "react";
import { redirect } from "next/navigation";
import {
  MfaEnrollForm,
  MfaSetupError,
} from "@/components/auth/mfa-enroll-form";
import { AuthShell } from "@/components/auth/auth-shell";
import {
  countVerifiedTotpFactors,
  prepareTotpEnrollment,
} from "@/lib/auth/mfa-setup";
import { nextFriendlyName } from "@/lib/auth/security-rules";
import { safeRedirectPath } from "@/lib/auth/safe-redirect";
import { createClient } from "@/lib/supabase/server";

export default function MfaBackupPage({
  searchParams,
}: {
  searchParams: Promise<{ next?: string }>;
}) {
  return (
    <Suspense
      fallback={
        <AuthShell title="Backup authenticator">
          <p className="text-[13px] text-muted-foreground">Loading...</p>
        </AuthShell>
      }
    >
      <MfaBackupContent searchParams={searchParams} />
    </Suspense>
  );
}

async function MfaBackupContent({
  searchParams,
}: {
  searchParams: Promise<{ next?: string }>;
}) {
  const params = await searchParams;
  const supabase = await createClient();
  const { data: listed, error: listError } =
    await supabase.auth.mfa.listFactors();
  if (!listError && listed && countVerifiedTotpFactors(listed) >= 2) {
    redirect(safeRedirectPath(params.next));
  }

  const names = (listed?.all ?? []).map((factor) => factor.friendly_name);
  const enrollment = await prepareTotpEnrollment(
    supabase,
    nextFriendlyName(names),
  );
  if (!enrollment) {
    return <MfaSetupError title="Backup authenticator" />;
  }

  return (
    <MfaEnrollForm
      title="Backup authenticator"
      factorId={enrollment.factorId}
      qrCode={enrollment.qrCode}
      secret={enrollment.secret}
      note="Use a different device or a password manager for this one, so losing one phone does not lock the account."
    />
  );
}
