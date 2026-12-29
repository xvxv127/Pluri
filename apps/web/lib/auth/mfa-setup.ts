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

type ListedFactor = {
  id: string;
  factor_type: string;
  status: string;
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
 * "authenticator" and "backup" keep fixed labels. extra-N and any other
 * name become "Authenticator N" by position among those other names.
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

/** Ids of unverified TOTP factors only. Never includes verified factors. */
export function unverifiedTotpFactorIds(listed: {
  all: ReadonlyArray<ListedFactor>;
}): string[] {
  return listed.all
    .filter(
      (factor) =>
        factor.factor_type === "totp" && factor.status === "unverified",
    )
    .map((factor) => factor.id);
}

async function unenrollUnverifiedTotp(
  supabase: ServerSupabase,
  listed: { all: ReadonlyArray<ListedFactor> },
): Promise<boolean> {
  for (const factorId of unverifiedTotpFactorIds(listed)) {
    const { error } = await supabase.auth.mfa.unenroll({ factorId });
    if (error) {
      return false;
    }
  }
  return true;
}

async function enrollTotp(
  supabase: ServerSupabase,
  friendlyName: string,
): Promise<TotpEnrollment | null> {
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

/**
 * Drop abandoned unverified TOTP factors, then enroll a fresh one.
 * On enroll failure, clean unverified leftovers again and retry once
 * (covers a double-render name conflict). Never logs errors, factor ids,
 * QR data, or secrets. Never unenrolls a verified factor.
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

  if (!(await unenrollUnverifiedTotp(supabase, listed))) {
    return null;
  }

  const first = await enrollTotp(supabase, friendlyName);
  if (first) {
    return first;
  }

  const { data: again, error: againError } =
    await supabase.auth.mfa.listFactors();
  if (againError || !again) {
    return null;
  }
  if (!(await unenrollUnverifiedTotp(supabase, again))) {
    return null;
  }

  return enrollTotp(supabase, friendlyName);
}
