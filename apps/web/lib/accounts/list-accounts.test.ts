import { describe, expect, it } from "vitest";
import type { SessionCheckFetch } from "../api/session-check";
import {
  describeAccount,
  loadAccounts,
  type ListedAccount,
  type ListAccountsResult,
} from "./list-accounts";

const TOKEN = "test-access-token-value";
const HTTPS_BASE = "https://api.example.com";
const NOW_MS = 1_700_000_000_000;

function fakeAccount(overrides: Partial<ListedAccount> = {}): ListedAccount {
  return {
    account_id: "11111111-1111-4111-8111-111111111111",
    label: "desk",
    exchange_code: "hyperliquid",
    environment: "TESTNET",
    account_status: "ACTIVE",
    credential_status: "PENDING",
    fingerprint: "abcd1234",
    agent_valid_until_ms: NOW_MS + 2 * 86_400_000,
    ...overrides,
  };
}

function jsonResponse(status: number, body: unknown): Pick<Response, "status" | "json"> {
  return {
    status,
    json: async () => body,
  };
}

function recordingFetch(
  response: Pick<Response, "status" | "json"> | Error,
): SessionCheckFetch & { calls: Array<{ url: string; init?: RequestInit }> } {
  const calls: Array<{ url: string; init?: RequestInit }> = [];
  const fetchFn = (async (url: string, init?: RequestInit) => {
    calls.push({ url, init });
    if (response instanceof Error) {
      throw response;
    }
    return response;
  }) as unknown as SessionCheckFetch & { calls: typeof calls };
  fetchFn.calls = calls;
  return fetchFn;
}

async function run(
  overrides: {
    apiBaseUrl?: string;
    accessToken?: string | null;
    fetch?: SessionCheckFetch;
  } = {},
): Promise<{
  result: ListAccountsResult;
  fetch: ReturnType<typeof recordingFetch>;
}> {
  const fetchFn =
    (overrides.fetch as ReturnType<typeof recordingFetch> | undefined) ??
    recordingFetch(jsonResponse(200, { accounts: [fakeAccount()] }));
  const result = await loadAccounts({
    apiBaseUrl: overrides.apiBaseUrl ?? HTTPS_BASE,
    accessToken:
      overrides.accessToken === undefined ? TOKEN : overrides.accessToken,
    fetch: fetchFn,
  });
  assertSafe(result);
  return { result, fetch: fetchFn };
}

function assertSafe(result: ListAccountsResult) {
  const text = JSON.stringify(result);
  expect(text).not.toContain(TOKEN);
  expect(text).not.toContain(HTTPS_BASE);
}

describe("loadAccounts", () => {
  it("returns NEEDS_RELOGIN and never calls fetch when the token is missing", async () => {
    const missing = await run({ accessToken: null });
    expect(missing.result).toEqual({ kind: "NEEDS_RELOGIN" });
    expect(missing.fetch.calls).toHaveLength(0);

    const empty = await run({ accessToken: "" });
    expect(empty.result).toEqual({ kind: "NEEDS_RELOGIN" });
    expect(empty.fetch.calls).toHaveLength(0);
  });

  it("returns MISCONFIGURED and never calls fetch for a bad base URL", async () => {
    const { result, fetch } = await run({
      apiBaseUrl: "http://api.example.com",
    });
    expect(result).toEqual({ kind: "MISCONFIGURED" });
    expect(fetch.calls).toHaveLength(0);
  });

  it("calls fetch with no object as this", async () => {
    async function strictFetch(this: unknown) {
      if (this !== undefined) {
        throw new TypeError("Illegal invocation");
      }
      return jsonResponse(200, { accounts: [fakeAccount()] });
    }

    const { result } = await run({
      fetch: strictFetch as unknown as SessionCheckFetch,
    });
    expect(result.kind).toBe("OK");
  });

  it("returns rebuilt accounts on a 200 happy path", async () => {
    const first = fakeAccount({ account_id: "acct-a", label: "alpha" });
    const second = fakeAccount({
      account_id: "acct-b",
      label: null,
      environment: "LIVE",
      account_status: "CONNECTING",
      credential_status: null,
      fingerprint: null,
      agent_valid_until_ms: null,
    });
    const { result, fetch } = await run({
      fetch: recordingFetch(jsonResponse(200, { accounts: [first, second] })),
    });
    expect(result).toEqual({ kind: "OK", accounts: [first, second] });
    expect(fetch.calls).toHaveLength(1);
    const call = fetch.calls[0];
    expect(call?.url).toBe(`${HTTPS_BASE}/v1/accounts`);
    expect(call?.init?.method).toBe("GET");
    expect(call?.init?.headers).toEqual({
      Authorization: `Bearer ${TOKEN}`,
    });
    expect(call?.init?.cache).toBe("no-store");
    expect(call?.init?.body).toBeUndefined();
  });

  it("drops unknown extra fields from each account", async () => {
    const extra = {
      ...fakeAccount({ account_id: "acct-a" }),
      account_ref: "hidden-ref",
      credential_id: "cred-1",
      master_address: "not-returned",
    };
    const { result } = await run({
      fetch: recordingFetch(jsonResponse(200, { accounts: [extra] })),
    });
    expect(result.kind).toBe("OK");
    if (result.kind === "OK") {
      expect(result.accounts).toHaveLength(1);
      expect(result.accounts[0]).toEqual(fakeAccount({ account_id: "acct-a" }));
      expect(JSON.stringify(result)).not.toContain("hidden-ref");
      expect(JSON.stringify(result)).not.toContain("account_ref");
    }
  });

  it("drops malformed items and keeps valid ones", async () => {
    const valid = fakeAccount({ account_id: "acct-ok" });
    const { result } = await run({
      fetch: recordingFetch(
        jsonResponse(200, {
          accounts: [
            valid,
            { account_id: "bad", label: "x" },
            { ...valid, environment: "MAINNET" },
            { ...valid, account_status: "UNKNOWN" },
            { ...valid, agent_valid_until_ms: 1.5 },
            "nope",
          ],
        }),
      ),
    });
    expect(result).toEqual({ kind: "OK", accounts: [valid] });
  });

  it("returns FAILED for a malformed body", async () => {
    const missing = await run({
      fetch: recordingFetch(jsonResponse(200, { items: [] })),
    });
    expect(missing.result).toEqual({ kind: "FAILED" });

    const notArray = await run({
      fetch: recordingFetch(jsonResponse(200, { accounts: {} })),
    });
    expect(notArray.result).toEqual({ kind: "FAILED" });

    const notObject = await run({
      fetch: recordingFetch(jsonResponse(200, ["x"])),
    });
    expect(notObject.result).toEqual({ kind: "FAILED" });
  });

  it("returns NEEDS_RELOGIN for 401 and 403", async () => {
    const unauthorized = await run({
      fetch: recordingFetch(jsonResponse(401, { error: "unauthorized" })),
    });
    expect(unauthorized.result).toEqual({ kind: "NEEDS_RELOGIN" });

    const mfa = await run({
      fetch: recordingFetch(jsonResponse(403, { error: "mfa_required" })),
    });
    expect(mfa.result).toEqual({ kind: "NEEDS_RELOGIN" });
  });

  it("returns TEMPORARY for 503, 500, throw, and bad JSON", async () => {
    const unavailable = await run({
      fetch: recordingFetch(jsonResponse(503, { error: "temporarily_unavailable" })),
    });
    expect(unavailable.result).toEqual({ kind: "TEMPORARY" });

    const failed = await run({
      fetch: recordingFetch(jsonResponse(500, { error: "internal_error" })),
    });
    expect(failed.result).toEqual({ kind: "TEMPORARY" });

    const thrown = await run({
      fetch: recordingFetch(new Error("network down")),
    });
    expect(thrown.result).toEqual({ kind: "TEMPORARY" });

    const badJson = await run({
      fetch: recordingFetch({
        status: 200,
        json: async () => {
          throw new Error("not json");
        },
      }),
    });
    expect(badJson.result).toEqual({ kind: "TEMPORARY" });
  });
});

describe("describeAccount", () => {
  it("uses the label or Unnamed account", () => {
    expect(describeAccount(fakeAccount({ label: "desk" }), NOW_MS).title).toBe(
      "desk",
    );
    expect(describeAccount(fakeAccount({ label: null }), NOW_MS).title).toBe(
      "Unnamed account",
    );
  });

  it("maps each account status to a fixed label", () => {
    const expected = {
      CONNECTING: "Connecting",
      ACTIVE: "Active",
      DEGRADED: "Degraded",
      AUTH_FAILED: "Login failed",
      AGENT_EXPIRED: "Agent key expired",
      DISCONNECTED: "Disconnected",
    } as const;
    for (const [status, label] of Object.entries(expected)) {
      expect(
        describeAccount(
          fakeAccount({ account_status: status as ListedAccount["account_status"] }),
          NOW_MS,
        ).statusLabel,
      ).toBe(label);
    }
  });

  it("describes null, past, under a day, 1 day, 2 days, and 40 days", () => {
    expect(
      describeAccount(fakeAccount({ agent_valid_until_ms: null }), NOW_MS)
        .expiryLabel,
    ).toBeNull();
    expect(
      describeAccount(
        fakeAccount({ agent_valid_until_ms: NOW_MS - 1 }),
        NOW_MS,
      ).expiryLabel,
    ).toBe("Agent key expired");
    expect(
      describeAccount(
        fakeAccount({ agent_valid_until_ms: NOW_MS + 60_000 }),
        NOW_MS,
      ).expiryLabel,
    ).toBe("Agent key valid for less than a day");
    expect(
      describeAccount(
        fakeAccount({ agent_valid_until_ms: NOW_MS + 86_400_000 }),
        NOW_MS,
      ).expiryLabel,
    ).toBe("Agent key valid for 1 more day");
    expect(
      describeAccount(
        fakeAccount({ agent_valid_until_ms: NOW_MS + 2 * 86_400_000 }),
        NOW_MS,
      ).expiryLabel,
    ).toBe("Agent key valid for 2 more days");
    expect(
      describeAccount(
        fakeAccount({ agent_valid_until_ms: NOW_MS + 40 * 86_400_000 }),
        NOW_MS,
      ).expiryLabel,
    ).toBe("Agent key valid for 40 more days");
  });
});
