import { describe, expect, it } from "vitest";
import type { SessionCheckFetch } from "../api/session-check";
import {
  disconnectAccount,
  disconnectMessage,
  type DisconnectAccountResult,
} from "./disconnect-account";

const TOKEN = "test-access-token-value";
const HTTPS_BASE = "https://api.example.com";

function fakeAccountId(): string {
  return [
    "a".repeat(8),
    "b".repeat(4),
    "c".repeat(4),
    "d".repeat(4),
    "e".repeat(12),
  ].join("-");
}

function jsonResponse(
  status: number,
  body: unknown,
  retryAfter?: string,
): DisconnectHttpResponse {
  return {
    status,
    json: async () => body,
    headers: {
      get(name: string) {
        if (retryAfter !== undefined && name.toLowerCase() === "retry-after") {
          return retryAfter;
        }
        return null;
      },
    },
  };
}

type DisconnectHttpResponse = Pick<Response, "status" | "json"> & {
  headers: { get(name: string): string | null };
};

function recordingFetch(
  response: DisconnectHttpResponse | Error,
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
    accountId?: string;
  } = {},
): Promise<{
  result: DisconnectAccountResult;
  fetch: ReturnType<typeof recordingFetch>;
}> {
  const fetchFn =
    (overrides.fetch as ReturnType<typeof recordingFetch> | undefined) ??
    recordingFetch(jsonResponse(200, { status: "disconnected" }));
  const result = await disconnectAccount(
    {
      apiBaseUrl: overrides.apiBaseUrl ?? HTTPS_BASE,
      accessToken:
        overrides.accessToken === undefined ? TOKEN : overrides.accessToken,
      fetch: fetchFn,
    },
    overrides.accountId ?? fakeAccountId(),
  );
  assertSafe(result);
  return { result, fetch: fetchFn };
}

function assertSafe(result: DisconnectAccountResult) {
  const text = JSON.stringify(result) + disconnectMessage(result);
  expect(text).not.toContain(TOKEN);
  expect(text).not.toContain(HTTPS_BASE);
}

describe("disconnectAccount", () => {
  it("returns NEEDS_RELOGIN and never calls fetch when the token is missing", async () => {
    const missing = await run({ accessToken: null });
    expect(missing.result).toEqual({ kind: "NEEDS_RELOGIN" });
    expect(missing.fetch.calls).toHaveLength(0);
  });

  it("returns MISCONFIGURED and never calls fetch for a bad base URL", async () => {
    const { result, fetch } = await run({
      apiBaseUrl: "http://api.example.com",
    });
    expect(result).toEqual({ kind: "MISCONFIGURED" });
    expect(fetch.calls).toHaveLength(0);
  });

  it("returns NOT_FOUND and never calls fetch for a bad account id", async () => {
    const { result, fetch } = await run({ accountId: "not-a-uuid" });
    expect(result).toEqual({ kind: "NOT_FOUND" });
    expect(fetch.calls).toHaveLength(0);
  });

  it("calls fetch with no object as this", async () => {
    async function strictFetch(this: unknown) {
      if (this !== undefined) {
        throw new TypeError("Illegal invocation");
      }
      return jsonResponse(200, { status: "disconnected" });
    }

    const { result } = await run({
      fetch: strictFetch as unknown as SessionCheckFetch,
    });
    expect(result.kind).toBe("DISCONNECTED");
  });

  it("sends POST with Bearer auth, the disconnect path, and no body", async () => {
    const accountId = fakeAccountId();
    const { result, fetch } = await run({ accountId });
    expect(result).toEqual({ kind: "DISCONNECTED" });
    expect(fetch.calls).toHaveLength(1);
    const call = fetch.calls[0];
    expect(call?.url).toBe(`${HTTPS_BASE}/v1/accounts/${accountId}/disconnect`);
    expect(call?.init?.method).toBe("POST");
    expect(call?.init?.headers).toEqual({
      Authorization: `Bearer ${TOKEN}`,
    });
    expect(call?.init?.cache).toBe("no-store");
    expect(call?.init?.body).toBeUndefined();
  });

  it("maps API statuses and Retry-After values", async () => {
    const missing = await run({
      fetch: recordingFetch(jsonResponse(404, { error: "not_found" })),
    });
    expect(missing.result).toEqual({ kind: "NOT_FOUND" });

    const unauthorized = await run({
      fetch: recordingFetch(jsonResponse(401, { error: "unauthorized" })),
    });
    expect(unauthorized.result).toEqual({ kind: "NEEDS_RELOGIN" });

    const mfa = await run({
      fetch: recordingFetch(jsonResponse(403, { error: "mfa_required" })),
    });
    expect(mfa.result).toEqual({ kind: "NEEDS_RELOGIN" });

    const limited = await run({
      fetch: recordingFetch(jsonResponse(429, { error: "rate_limited" }, "12")),
    });
    expect(limited.result).toEqual({ kind: "RATE_LIMITED", retryAfter: 12 });

    const noHeader = await run({
      fetch: recordingFetch(jsonResponse(429, { error: "rate_limited" })),
    });
    expect(noHeader.result).toEqual({ kind: "RATE_LIMITED" });

    const zero = await run({
      fetch: recordingFetch(jsonResponse(429, { error: "rate_limited" }, "0")),
    });
    expect(zero.result).toEqual({ kind: "RATE_LIMITED", retryAfter: 0 });

    const nonNumber = await run({
      fetch: recordingFetch(jsonResponse(429, { error: "rate_limited" }, "soon")),
    });
    expect(nonNumber.result).toEqual({ kind: "RATE_LIMITED" });

    const temporary = await run({
      fetch: recordingFetch(jsonResponse(503, { error: "temporarily_unavailable" })),
    });
    expect(temporary.result).toEqual({ kind: "TEMPORARY" });

    const failed = await run({
      fetch: recordingFetch(jsonResponse(500, { error: "internal_error" })),
    });
    expect(failed.result).toEqual({ kind: "FAILED" });
  });

  it("returns FAILED when fetch throws or aborts", async () => {
    const thrown = await run({
      fetch: recordingFetch(new Error("network down")),
    });
    expect(thrown.result).toEqual({ kind: "FAILED" });

    const aborted = await run({
      fetch: recordingFetch(new DOMException("aborted", "AbortError")),
    });
    expect(aborted.result).toEqual({ kind: "FAILED" });
  });
});

describe("disconnectMessage", () => {
  it("returns the exact fixed sentences", () => {
    expect(disconnectMessage({ kind: "DISCONNECTED" })).toBe(
      "The account was disconnected. Pluri no longer holds its key.",
    );
    expect(disconnectMessage({ kind: "NOT_FOUND" })).toBe(
      "This account was not found.",
    );
    expect(disconnectMessage({ kind: "NEEDS_RELOGIN" })).toBe(
      "A fresh login with the second authenticator is needed.",
    );
    expect(disconnectMessage({ kind: "RATE_LIMITED", retryAfter: 12 })).toBe(
      "Please wait 12 seconds and try again.",
    );
    expect(disconnectMessage({ kind: "RATE_LIMITED", retryAfter: 0 })).toBe(
      "Please wait 0 seconds and try again.",
    );
    expect(disconnectMessage({ kind: "RATE_LIMITED" })).toBe(
      "Please wait and try again.",
    );
    expect(disconnectMessage({ kind: "TEMPORARY" })).toBe(
      "The request could not be completed. Please try again.",
    );
    expect(disconnectMessage({ kind: "FAILED" })).toBe(
      "The request could not be completed.",
    );
    expect(disconnectMessage({ kind: "MISCONFIGURED" })).toBe(
      "The API address is not set up.",
    );
  });
});
