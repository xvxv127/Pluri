export type GateDecision =
  | { action: "allow" }
  | { action: "redirect"; to: "/mfa/enroll" | "/mfa/verify" | "/login" };

export type DecideGateInput = {
  signedIn: boolean;
  pathname: string;
  currentLevel: string | null;
  nextLevel: string | null;
};

export type AppLayoutGateDecision =
  | { action: "allow" }
  | { action: "redirect"; to: "/mfa/enroll" | "/mfa/verify" | "/mfa/backup" };

export type DecideAppLayoutGateInput = {
  currentLevel: string | null;
  nextLevel: string | null;
  verifiedFactorCount: number;
};

const MFA_ENROLL = "/mfa/enroll";
const MFA_VERIFY = "/mfa/verify";

const PROTECTED_PREFIXES = [
  "/dashboard",
  "/terminal",
  "/positions",
  "/orders",
  "/analytics",
  "/accounts",
  "/settings",
  "/api-check",
];

export function isProtectedPath(pathname: string): boolean {
  return (
    pathname === "/reset-password" ||
    PROTECTED_PREFIXES.some(
      (prefix) => pathname === prefix || pathname.startsWith(`${prefix}/`),
    )
  );
}

export function isMfaPath(pathname: string): boolean {
  return pathname === "/mfa" || pathname.startsWith("/mfa/");
}

function isKnownLevel(level: string | null): level is "aal1" | "aal2" {
  return level === "aal1" || level === "aal2";
}

function pathIs(pathname: string, target: string): boolean {
  return pathname === target || pathname.startsWith(`${target}/`);
}

function protectedPathDecision(
  currentLevel: string | null,
  nextLevel: string | null,
): GateDecision {
  if (currentLevel === "aal2") {
    return { action: "allow" };
  }
  if (currentLevel === "aal1" && nextLevel === "aal2") {
    return { action: "redirect", to: MFA_VERIFY };
  }
  if (currentLevel === "aal1" && nextLevel === "aal1") {
    return { action: "redirect", to: MFA_ENROLL };
  }
  return { action: "redirect", to: MFA_VERIFY };
}

function mfaPathDecision(
  pathname: string,
  currentLevel: string | null,
  nextLevel: string | null,
): GateDecision {
  if (!isKnownLevel(currentLevel) || !isKnownLevel(nextLevel)) {
    if (pathIs(pathname, MFA_VERIFY)) {
      return { action: "allow" };
    }
    return { action: "redirect", to: MFA_VERIFY };
  }

  if (currentLevel === "aal2") {
    return { action: "allow" };
  }

  // aal1: no factor enrolled
  if (nextLevel === "aal1") {
    if (pathIs(pathname, MFA_ENROLL)) {
      return { action: "allow" };
    }
    return { action: "redirect", to: MFA_ENROLL };
  }

  // aal1 with nextLevel aal2: factor exists, session not yet aal2
  if (pathIs(pathname, MFA_VERIFY)) {
    return { action: "allow" };
  }
  return { action: "redirect", to: MFA_VERIFY };
}

/** Pure login gate for required authenticator-app MFA. */
export function decideGate(input: DecideGateInput): GateDecision {
  const { signedIn, pathname, currentLevel, nextLevel } = input;
  const onProtected = isProtectedPath(pathname);
  const onMfa = isMfaPath(pathname);

  if (!signedIn) {
    if (onProtected || onMfa) {
      return { action: "redirect", to: "/login" };
    }
    return { action: "allow" };
  }

  if (onMfa) {
    return mfaPathDecision(pathname, currentLevel, nextLevel);
  }

  if (onProtected) {
    return protectedPathDecision(currentLevel, nextLevel);
  }

  return { action: "allow" };
}

/**
 * Second lock for the signed-in (app) layout: aal2 plus two verified
 * TOTP factors. Redirect targets stay outside the (app) route group.
 */
export function decideAppLayoutGate(
  input: DecideAppLayoutGateInput,
): AppLayoutGateDecision {
  const { currentLevel, nextLevel, verifiedFactorCount } = input;

  if (currentLevel !== "aal2") {
    if (nextLevel === "aal1") {
      return { action: "redirect", to: MFA_ENROLL };
    }
    return { action: "redirect", to: MFA_VERIFY };
  }

  if (verifiedFactorCount < 2) {
    return { action: "redirect", to: "/mfa/backup" };
  }

  return { action: "allow" };
}
