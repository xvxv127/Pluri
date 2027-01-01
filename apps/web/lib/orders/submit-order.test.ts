import { describe, expect, it } from "vitest";
import type { SessionCheckFetch } from "../api/session-check";
import type { OrderRequestBody } from "./order-form";
import {
  newRequestId,
  submitOrder,
  type SubmitOrderResult,
} from "./submit-order";

const TOKEN = "test-access-token-value";
const HTTPS_BASE = "https://api.example.com";
const ACCOUNT = "11111111-1111-4111-8111-111111111111";
const REQUEST_ID = "22222222-2222-4222-8222-222222222222";

const BODY: OrderRequestBody = {
  exchange_code: "hyperliquid",
  environment: "testnet",
  symbol: "BTC",
  side: "BUY",
  order_type: "MARKET",
  notional_usd: "20",
  account_ids: [ACCOUNT],
};

const ACCEPTED = {
  request_id: REQUEST_ID,
  created: true,
  status: "PENDING",
  legs: [
    {
      account_id: ACCOUNT,
      label: "desk",
      quantity: "0.00043",
      filled_quantity: "0",
      status: "PENDING",
    },
  ],
};

function jsonResponse(status: number, body: unknown): Pick<Response, "status" | "json"> {
  return { status, json: async () => body };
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
    requestId?: string;
  } = {},
): Promise<{
  result: SubmitOrderResult;
  fetch: ReturnType<typeof recordingFetch>;
}> {
  const fetchFn =
    (overrides.fetch as ReturnType<typeof recordingFetch> | undefined) ??
    recordingFetch(jsonResponse(202, ACCEPTED));
  const result = await submitOrder(BODY, overrides.requestId ?? REQUEST_ID, {
    apiBaseUrl: overrides.apiBaseUrl ?? HTTPS_BASE,
    accessToken:
      overrides.accessToken === undefined ? TOKEN : overrides.accessToken,
    fetch: fetchFn,
  });
  assertSafe(result);
  return { result, fetch: fetchFn };
}

function assertSafe(result: SubmitOrderResult) {
  const text = JSON.stringify(result);
  expect(text).not.toContain(TOKEN);
  expect(text).not.toContain(HTTPS_BASE);
}

describe("newRequestId", () => {
  it("returns the injected generator value", () => {
    expect(newRequestId(() => REQUEST_ID)).toBe(REQUEST_ID);
  });
});

describe("submitOrder", () => {
  it("returns ACCEPTED and sends request_id with the exact body", async () => {
    const { result, fetch } = await run();
    expect(result).toEqual({ kind: "ACCEPTED", ...ACCEPTED });
    expect(fetch.calls[0]?.url).toBe(`${HTTPS_BASE}/v1/orders`);
    expect(fetch.calls[0]?.init?.method).toBe("POST");
    expect(fetch.calls[0]?.init?.body).toBe(
      JSON.stringify({ ...BODY, request_id: REQUEST_ID }),
    );
  });

  it("returns NOT_ALLOWED and CONFLICT from 409 bodies", async () => {
    const denied = await run({
      fetch: recordingFetch(
        jsonResponse(409, {
          error: "order_not_allowed",
          accounts: [{ account_id: ACCOUNT, checks: ["ACCOUNT_NOT_ACTIVE"] }],
        }),
      ),
    });
    expect(denied.result).toEqual({
      kind: "NOT_ALLOWED",
      accounts: [{ account_id: ACCOUNT, checks: ["ACCOUNT_NOT_ACTIVE"] }],
    });
    const conflict = await run({
      fetch: recordingFetch(
        jsonResponse(409, { error: "request_id_conflict" }),
      ),
    });
    expect(conflict.result).toEqual({ kind: "CONFLICT" });
  });

  it("maps login, rate limit, temporary, and misconfigured errors", async () => {
    expect((await run({ accessToken: "" })).result).toEqual({
      kind: "NEEDS_RELOGIN",
    });
    expect(
      (
        await run({
          fetch: recordingFetch(jsonResponse(403, { error: "mfa_required" })),
        })
      ).result,
    ).toEqual({ kind: "NEEDS_RELOGIN" });
    expect(
      (
        await run({
          fetch: recordingFetch(jsonResponse(429, { error: "rate_limited" })),
        })
      ).result,
    ).toEqual({ kind: "RATE_LIMITED" });
    expect(
      (
        await run({
          fetch: recordingFetch(
            jsonResponse(503, { error: "temporarily_unavailable" }),
          ),
        })
      ).result,
    ).toEqual({ kind: "TEMPORARY" });
    expect(
      (await run({ apiBaseUrl: "http://api.example.com" })).result,
    ).toEqual({ kind: "MISCONFIGURED" });
  });

  it("returns FAILED for other status, malformed JSON, and a bad request id", async () => {
    expect(
      (
        await run({
          fetch: recordingFetch(jsonResponse(500, { error: "internal_error" })),
        })
      ).result,
    ).toEqual({ kind: "FAILED" });
    expect(
      (
        await run({
          fetch: recordingFetch({
            status: 202,
            json: async () => {
              throw new Error("not json");
            },
          }),
        })
      ).result,
    ).toEqual({ kind: "FAILED" });
    expect((await run({ requestId: "bad" })).result).toEqual({ kind: "FAILED" });
  });

  it("returns TEMPORARY when fetch throws or times out", async () => {
    expect(
      (await run({ fetch: recordingFetch(new Error("network down")) })).result,
    ).toEqual({ kind: "TEMPORARY" });
    const hanging: SessionCheckFetch = (_url, init) =>
      new Promise((_resolve, reject) => {
        init?.signal?.addEventListener("abort", () => {
          reject(new DOMException("aborted", "AbortError"));
        });
      });
    const pending = submitOrder(BODY, REQUEST_ID, {
      apiBaseUrl: HTTPS_BASE,
      accessToken: TOKEN,
      fetch: hanging,
    });
    await new Promise((resolve) => {
      setTimeout(resolve, 15_100);
    });
    const result = await pending;
    assertSafe(result);
    expect(result).toEqual({ kind: "TEMPORARY" });
  }, 20_000);

  it("calls fetch with no object as this", async () => {
    async function strictFetch(this: unknown) {
      if (this !== undefined) {
        throw new TypeError("Illegal invocation");
      }
      return jsonResponse(202, ACCEPTED);
    }
    const { result } = await run({
      fetch: strictFetch as unknown as SessionCheckFetch,
    });
    expect(result.kind).toBe("ACCEPTED");
  });
});
