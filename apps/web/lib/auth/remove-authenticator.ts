import {
  canRemoveFactor,
  isStepUpFresh,
  latestTotpTimestamp,
} from "./security-rules";

export type RemoveAuthenticatorStatus =
  | "ok"
  | "stale"
  | "mfa_required"
  | "not_found"
  | "last_factor"
  | "failed";

export type RemoveAuthenticatorClient = {
  auth: {
    getClaims: () => Promise<{
      data: { claims?: { amr?: unknown } } | null;
      error: unknown;
    }>;
    mfa: {
      getAuthenticatorAssuranceLevel: () => Promise<{
        data: { currentLevel?: string | null } | null;
        error: unknown;
      }>;
      listFactors: () => Promise<{
        data: {
          all: ReadonlyArray<{
            id: string;
            factor_type: string;
            status: string;
          }>;
          totp: ReadonlyArray<unknown>;
        } | null;
        error: unknown;
      }>;
      unenroll: (params: { factorId: string }) => Promise<{ error: unknown }>;
    };
  };
};

function isValidFactorId(factorId: unknown): factorId is string {
  return (
    typeof factorId === "string" &&
    factorId.length >= 1 &&
    factorId.length <= 64
  );
}

function countVerifiedTotp(listed: {
  all: ReadonlyArray<{ factor_type: string; status: string }>;
}): number {
  return listed.all.filter(
    (factor) => factor.factor_type === "totp" && factor.status === "verified",
  ).length;
}

/**
 * Remove one authenticator after aal2, a fresh TOTP amr, ownership, and
 * the last-factor rule. Never returns ids or server text.
 */
export async function removeAuthenticatorWith(
  supabase: RemoveAuthenticatorClient,
  factorId: string,
  nowS: number,
): Promise<{ status: RemoveAuthenticatorStatus }> {
  if (!isValidFactorId(factorId)) {
    return { status: "failed" };
  }

  const { data: aalData, error: aalError } =
    await supabase.auth.mfa.getAuthenticatorAssuranceLevel();
  if (aalError || aalData?.currentLevel !== "aal2") {
    return { status: "mfa_required" };
  }

  const { data: claimsData, error: claimsError } =
    await supabase.auth.getClaims();
  if (claimsError || !claimsData?.claims) {
    return { status: "mfa_required" };
  }

  const lastTotpS = latestTotpTimestamp(claimsData.claims.amr);
  if (!isStepUpFresh({ lastTotpS, nowS })) {
    return { status: "stale" };
  }

  const { data: listed, error: listError } =
    await supabase.auth.mfa.listFactors();
  if (listError || !listed) {
    return { status: "failed" };
  }

  const target = listed.all.find((factor) => factor.id === factorId);
  if (!target) {
    return { status: "not_found" };
  }

  const targetIsVerifiedTotp =
    target.factor_type === "totp" && target.status === "verified";
  if (targetIsVerifiedTotp) {
    const verifiedCount = countVerifiedTotp(listed);
    if (!canRemoveFactor({ verifiedCount })) {
      return { status: "last_factor" };
    }
  }

  const { error: unenrollError } = await supabase.auth.mfa.unenroll({
    factorId,
  });
  if (unenrollError) {
    return { status: "failed" };
  }

  return { status: "ok" };
}
