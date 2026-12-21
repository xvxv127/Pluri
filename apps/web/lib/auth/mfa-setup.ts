import type { createClient } from "@/lib/supabase/server";

type ServerSupabase = Awaited<ReturnType<typeof createClient>>;

export type TotpEnrollment = {
  factorId: string;
  qrCode: string;
  secret: string;
};

/** Count verified authenticator-app factors from listFactors(). */
export function countVerifiedTotpFactors(listed: {
  totp: ReadonlyArray<unknown>;
}): number {
  return listed.totp.length;
}

/**
 * Drop abandoned unverified TOTP factors, then enroll a fresh one.
 * Never logs factor ids, QR data, or secrets.
 */
export async function prepareTotpEnrollment(
  supabase: ServerSupabase,
  friendlyName: string,
): Promise<TotpEnrollment | null> {
  const { data: listed, error: listError } =
    await supabase.auth.mfa.listFactors();
  if (listError || !listed) {
    return null;
  }

  const leftovers = listed.all.filter(
    (factor) =>
      factor.factor_type === "totp" && factor.status === "unverified",
  );
  for (const factor of leftovers) {
    const { error } = await supabase.auth.mfa.unenroll({
      factorId: factor.id,
    });
    if (error) {
      return null;
    }
  }

  const { data, error } = await supabase.auth.mfa.enroll({
    factorType: "totp",
    friendlyName,
  });
  if (error || !data?.totp) {
    return null;
  }

  return {
    factorId: data.id,
    qrCode: data.totp.qr_code,
    secret: data.totp.secret,
  };
}
