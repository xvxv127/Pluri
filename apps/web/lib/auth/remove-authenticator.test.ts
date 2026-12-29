import { describe, expect, it } from "vitest";
import {
  removeAuthenticatorWith,
  type RemoveAuthenticatorClient,
} from "./remove-authenticator";

const NOW_S = 1_700_000_300;
const OWN_A = "own-factor-a";
const OWN_B = "own-factor-b";

type FakeOptions = {
  aal?: { currentLevel?: string | null } | null;
  aalError?: unknown;
  claims?: { amr?: unknown } | null;
  claimsError?: unknown;
  factors?: Array<{
    id: string;
    factor_type: string;
    status: string;
  }>;
  listError?: unknown;
  unenrollError?: unknown;
};

function fakeClient(options: FakeOptions = {}) {
  const calls = {
    aal: 0,
    claims: 0,
    list: 0,
    unenroll: [] as string[],
  };

  const factors = options.factors ?? [
    { id: OWN_A, factor_type: "totp", status: "verified" },
    { id: OWN_B, factor_type: "totp", status: "verified" },
  ];

  const client: RemoveAuthenticatorClient = {
    auth: {
      async getClaims() {
        calls.claims += 1;
        if (options.claimsError) {
          return { data: null, error: options.claimsError };
        }
        return {
          data: {
            claims: options.claims ?? {
              amr: [{ method: "totp", timestamp: NOW_S - 10 }],
            },
          },
          error: null,
        };
      },
      mfa: {
        async getAuthenticatorAssuranceLevel() {
          calls.aal += 1;
          if (options.aalError) {
            return { data: null, error: options.aalError };
          }
          return {
            data: options.aal ?? { currentLevel: "aal2" },
            error: null,
          };
        },
        async listFactors() {
          calls.list += 1;
          if (options.listError) {
            return { data: null, error: options.listError };
          }
          return {
            data: {
              all: factors,
              totp: factors.filter(
                (factor) =>
                  factor.factor_type === "totp" && factor.status === "verified",
              ),
            },
            error: null,
          };
        },
        async unenroll({ factorId }) {
          calls.unenroll.push(factorId);
          return { error: options.unenrollError ?? null };
        },
      },
    },
  };

  return { client, calls };
}

describe("removeAuthenticatorWith", () => {
  it("returns mfa_required when the session is not aal2", async () => {
    const { client, calls } = fakeClient({ aal: { currentLevel: "aal1" } });
    await expect(
      removeAuthenticatorWith(client, OWN_A, NOW_S),
    ).resolves.toEqual({ status: "mfa_required" });
    expect(calls.unenroll).toEqual([]);
  });

  it("returns mfa_required when the aal check errors", async () => {
    const { client, calls } = fakeClient({ aalError: { status: 500 } });
    await expect(
      removeAuthenticatorWith(client, OWN_A, NOW_S),
    ).resolves.toEqual({ status: "mfa_required" });
    expect(calls.unenroll).toEqual([]);
  });

  it("returns mfa_required when claims cannot be read", async () => {
    const { client, calls } = fakeClient({ claimsError: { status: 401 } });
    await expect(
      removeAuthenticatorWith(client, OWN_A, NOW_S),
    ).resolves.toEqual({ status: "mfa_required" });
    expect(calls.unenroll).toEqual([]);
  });

  it("returns stale when the totp timestamp is 301 seconds old", async () => {
    const { client, calls } = fakeClient({
      claims: { amr: [{ method: "totp", timestamp: NOW_S - 301 }] },
    });
    await expect(
      removeAuthenticatorWith(client, OWN_A, NOW_S),
    ).resolves.toEqual({ status: "stale" });
    expect(calls.unenroll).toEqual([]);
  });

  it("returns stale for password-only amr", async () => {
    const { client, calls } = fakeClient({
      claims: { amr: [{ method: "password", timestamp: NOW_S - 5 }] },
    });
    await expect(
      removeAuthenticatorWith(client, OWN_A, NOW_S),
    ).resolves.toEqual({ status: "stale" });
    expect(calls.unenroll).toEqual([]);
  });

  it("returns not_found for an unknown id and never unenrolls", async () => {
    const { client, calls } = fakeClient();
    await expect(
      removeAuthenticatorWith(client, "missing-id", NOW_S),
    ).resolves.toEqual({ status: "not_found" });
    expect(calls.unenroll).toEqual([]);
  });

  it("treats another user's factor id as unknown", async () => {
    const { client, calls } = fakeClient();
    await expect(
      removeAuthenticatorWith(client, "other-user-factor", NOW_S),
    ).resolves.toEqual({ status: "not_found" });
    expect(calls.unenroll).toEqual([]);
  });

  it("returns last_factor and never unenrolls the only verified authenticator", async () => {
    const { client, calls } = fakeClient({
      factors: [{ id: OWN_A, factor_type: "totp", status: "verified" }],
    });
    await expect(
      removeAuthenticatorWith(client, OWN_A, NOW_S),
    ).resolves.toEqual({ status: "last_factor" });
    expect(calls.unenroll).toEqual([]);
  });

  it("unenrolls exactly once with the owned id when two factors exist", async () => {
    const { client, calls } = fakeClient();
    await expect(
      removeAuthenticatorWith(client, OWN_B, NOW_S),
    ).resolves.toEqual({ status: "ok" });
    expect(calls.unenroll).toEqual([OWN_B]);
  });

  it("returns failed when unenroll errors", async () => {
    const { client, calls } = fakeClient({ unenrollError: { status: 400 } });
    await expect(
      removeAuthenticatorWith(client, OWN_A, NOW_S),
    ).resolves.toEqual({ status: "failed" });
    expect(calls.unenroll).toEqual([OWN_A]);
  });

  it("returns failed for an id longer than 64 characters without any client call", async () => {
    const { client, calls } = fakeClient();
    await expect(
      removeAuthenticatorWith(client, "x".repeat(65), NOW_S),
    ).resolves.toEqual({ status: "failed" });
    expect(calls.aal).toBe(0);
    expect(calls.claims).toBe(0);
    expect(calls.list).toBe(0);
    expect(calls.unenroll).toEqual([]);
  });

  it("allows a fresh totp timestamp through the later checks", async () => {
    const { client } = fakeClient({
      claims: { amr: [{ method: "totp", timestamp: NOW_S - 300 }] },
    });
    await expect(
      removeAuthenticatorWith(client, OWN_A, NOW_S),
    ).resolves.toEqual({ status: "ok" });
  });
});
