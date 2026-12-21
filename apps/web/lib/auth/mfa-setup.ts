import type { createClient } from "@/lib/supabase/server";

type ServerSupabase = Awaited<ReturnType<typeof createClient>>;

export type TotpEnrollment = {
  factorId: string;
  qrCode: string;
  secret: string;
};

export type VerifiedTotpChoice = {
  id: string;
  label: string;
};

type ListedTotpFactor = {
  id: string;
  friendly_name?: string;
};

/** Count verified authenticator-app factors from listFactors(). */
export function countVerifiedTotpFactors(listed: {
  totp: ReadonlyArray<unknown>;
}): number {
  return listed.totp.length;
}

/**
 * Labels for verified TOTP factors from listFactors().totp, in reply order.
 * Labels never include the factor id.
 */
export function verifiedTotpChoices(listed: {
  totp: ReadonlyArray<ListedTotpFactor>;
}): VerifiedTotpChoice[] {
  let unnamedIndex = 0;
  return listed.totp.map((factor) => {
    const name = factor.friendly_name;
    if (name === "authenticator") {
      return { id: factor.id, label: "Authenticator app" };
    }
    if (name === "backup") {
      return { id: factor.id, label: "Backup authenticator" };
    }
    unnamedIndex += 1;
    return { id: factor.id, label: `Authenticator ${unnamedIndex}` };
  });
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
