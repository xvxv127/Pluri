import { describe, expect, it } from "vitest";
import {
  decideGate,
  isMfaPath,
  isProtectedPath,
  type DecideGateInput,
  type GateDecision,
} from "./mfa-gate";

describe("decideGate", () => {
  it.each([
    {
      name: "unsigned protected path goes to login",
      input: {
        signedIn: false,
        pathname: "/dashboard",
        currentLevel: null,
        nextLevel: null,
      },
      expected: { action: "redirect", to: "/login" },
    },
    {
      name: "unsigned mfa path goes to login",
      input: {
        signedIn: false,
        pathname: "/mfa/verify",
        currentLevel: null,
        nextLevel: null,
      },
      expected: { action: "redirect", to: "/login" },
    },
    {
      name: "unsigned login is allowed",
      input: {
        signedIn: false,
        pathname: "/login",
        currentLevel: null,
        nextLevel: null,
      },
      expected: { action: "allow" },
    },
    {
      name: "protected aal2 allows",
      input: {
        signedIn: true,
        pathname: "/dashboard",
        currentLevel: "aal2",
        nextLevel: "aal2",
      },
      expected: { action: "allow" },
    },
    {
      name: "protected aal2 with stale nextLevel still allows",
      input: {
        signedIn: true,
        pathname: "/settings",
        currentLevel: "aal2",
        nextLevel: "aal1",
      },
      expected: { action: "allow" },
    },
    {
      name: "protected aal1 with factor goes to verify",
      input: {
        signedIn: true,
        pathname: "/terminal",
        currentLevel: "aal1",
        nextLevel: "aal2",
      },
      expected: { action: "redirect", to: "/mfa/verify" },
    },
    {
      name: "protected aal1 without factor goes to enroll",
      input: {
        signedIn: true,
        pathname: "/accounts",
        currentLevel: "aal1",
        nextLevel: "aal1",
      },
      expected: { action: "redirect", to: "/mfa/enroll" },
    },
    {
      name: "protected unknown levels fail closed to verify",
      input: {
        signedIn: true,
        pathname: "/orders",
        currentLevel: null,
        nextLevel: null,
      },
      expected: { action: "redirect", to: "/mfa/verify" },
    },
    {
      name: "protected garbage levels fail closed to verify",
      input: {
        signedIn: true,
        pathname: "/positions",
        currentLevel: "garbage",
        nextLevel: "aal2",
      },
      expected: { action: "redirect", to: "/mfa/verify" },
    },
    {
      name: "verify with no factor goes to enroll",
      input: {
        signedIn: true,
        pathname: "/mfa/verify",
        currentLevel: "aal1",
        nextLevel: "aal1",
      },
      expected: { action: "redirect", to: "/mfa/enroll" },
    },
    {
      name: "enroll with unverified factor goes to verify",
      input: {
        signedIn: true,
        pathname: "/mfa/enroll",
        currentLevel: "aal1",
        nextLevel: "aal2",
      },
      expected: { action: "redirect", to: "/mfa/verify" },
    },
    {
      name: "enroll without factor is allowed",
      input: {
        signedIn: true,
        pathname: "/mfa/enroll",
        currentLevel: "aal1",
        nextLevel: "aal1",
      },
      expected: { action: "allow" },
    },
    {
      name: "verify with enrolled factor is allowed",
      input: {
        signedIn: true,
        pathname: "/mfa/verify",
        currentLevel: "aal1",
        nextLevel: "aal2",
      },
      expected: { action: "allow" },
    },
    {
      name: "backup with aal2 is allowed",
      input: {
        signedIn: true,
        pathname: "/mfa/backup",
        currentLevel: "aal2",
        nextLevel: "aal2",
      },
      expected: { action: "allow" },
    },
    {
      name: "backup without factor goes to enroll",
      input: {
        signedIn: true,
        pathname: "/mfa/backup",
        currentLevel: "aal1",
        nextLevel: "aal1",
      },
      expected: { action: "redirect", to: "/mfa/enroll" },
    },
    {
      name: "backup with unverified factor goes to verify",
      input: {
        signedIn: true,
        pathname: "/mfa/backup",
        currentLevel: "aal1",
        nextLevel: "aal2",
      },
      expected: { action: "redirect", to: "/mfa/verify" },
    },
    {
      name: "unknown levels on enroll go to verify",
      input: {
        signedIn: true,
        pathname: "/mfa/enroll",
        currentLevel: null,
        nextLevel: "aal2",
      },
      expected: { action: "redirect", to: "/mfa/verify" },
    },
    {
      name: "unknown levels on verify are allowed",
      input: {
        signedIn: true,
        pathname: "/mfa/verify",
        currentLevel: null,
        nextLevel: null,
      },
      expected: { action: "allow" },
    },
    {
      name: "garbage levels on backup go to verify",
      input: {
        signedIn: true,
        pathname: "/mfa/backup",
        currentLevel: "garbage",
        nextLevel: "garbage",
      },
      expected: { action: "redirect", to: "/mfa/verify" },
    },
  ] as const)("$name", ({ input, expected }) => {
    expect(decideGate(input)).toEqual(expected);
  });

  it("settles after one redirect for every path and level combination", () => {
    const paths = [
      "/dashboard",
      "/mfa/enroll",
      "/mfa/verify",
      "/mfa/backup",
      "/login",
    ] as const;
    const signedIns = [true, false] as const;
    const levels = ["aal1", "aal2", null, "garbage"] as const;

    for (const pathname of paths) {
      for (const signedIn of signedIns) {
        for (const currentLevel of levels) {
          for (const nextLevel of levels) {
            const input: DecideGateInput = {
              signedIn,
              pathname,
              currentLevel,
              nextLevel,
            };
            const first = decideGate(input);

            if (signedIn && isProtectedPath(pathname) && first.action === "allow") {
              expect(currentLevel).toBe("aal2");
            }

            if (first.action === "allow") {
              continue;
            }

            const second = decideGate({
              ...input,
              pathname: first.to,
            });

            expect(isSettled(second)).toBe(true);
          }
        }
      }
    }
  });
});

describe("path helpers", () => {
  it("recognises protected and mfa paths", () => {
    expect(isProtectedPath("/dashboard")).toBe(true);
    expect(isProtectedPath("/settings/security")).toBe(true);
    expect(isProtectedPath("/reset-password")).toBe(true);
    expect(isProtectedPath("/mfa/verify")).toBe(false);
    expect(isProtectedPath("/login")).toBe(false);

    expect(isMfaPath("/mfa")).toBe(true);
    expect(isMfaPath("/mfa/enroll")).toBe(true);
    expect(isMfaPath("/dashboard")).toBe(false);
  });
});

function isSettled(decision: GateDecision): boolean {
  return (
    decision.action === "allow" ||
    (decision.action === "redirect" && decision.to === "/login")
  );
}
