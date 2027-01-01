import { describe, expect, it } from "vitest";
import type { SessionCheckFetch } from "../api/session-check";
import type { OrderRequestBody } from "./order-form";
import {
  previewOrder,
  type PreviewOrderResult,
  type PreviewPlan,
} from "./preview-order";

const TOKEN = "test-access-token-value";
const HTTPS_BASE = "https://api.example.com";
const ACCOUNT = "11111111-1111-4111-8111-111111111111";

const BODY: OrderRequestBody = {
  exchange_code: "hyperliquid",
  environment: "testnet",
  symbol: "BTC",
  side: "BUY",
  order_type: "MARKET",
  notional_usd: "20",
  account_ids: [ACCOUNT],
};

function plan(ok: boolean): PreviewPlan {
  return {
    ok,
    symbol: "BTC",
    side: "BUY",
    order_type: "MARKET",
    reference_price: "46027.5",
    fetched_at_ms: 10,
    accounts: [
      {
        account_id: ACCOUNT,
        label: "desk",
        quantity: "0.00043",
        estimated_notional: "19.79",
        checks: ok ? [] : ["BELOW_MIN_NOTIONAL"],
      },
    ],
  };
}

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
  } = {},
): Promise<{
  result: PreviewOrderResult;
  fetch: ReturnType<typeof recordingFetch>;
}> {
  const fetchFn =
    (overrides.fetch as ReturnType<typeof recordingFetch> | undefined) ??
    recordingFetch(jsonResponse(200, plan(true)));
  const result = await previewOrder(BODY, {
    apiBaseUrl: overrides.apiBaseUrl ?? HTTPS_BASE,
    accessToken:
      overrides.accessToken === undefined ? TOKEN : overrides.accessToken,
    fetch: fetchFn,
  });
  assertSafe(result);
  return { result, fetch: fetchFn };
}

function assertSafe(result: PreviewOrderResult) {
  const text = JSON.stringify(result);
  expect(text).not.toContain(TOKEN);
  expect(text).not.toContain(HTTPS_BASE);
}

describe("previewOrder", () => {
  it("returns OK and sends the exact JSON body", async () => {
    const { result, fetch } = await run();
    expect(result).toEqual({ kind: "OK", plan: plan(true) });
    expect(fetch.calls[0]?.url).toBe(`${HTTPS_BASE}/v1/orders/preview`);
    expect(fetch.calls[0]?.init?.method).toBe("POST");
    expect(fetch.calls[0]?.init?.body).toBe(JSON.stringify(BODY));
  });

  it("returns NOT_ALLOWED when the API says the plan is not ok", async () => {
    const { result } = await run({
      fetch: recordingFetch(jsonResponse(200, plan(false))),
    });
    expect(result).toEqual({ kind: "NOT_ALLOWED", plan: plan(false) });
  });

  it("maps login, rate limit, temporary, and misconfigured errors", async () => {
    expect((await run({ accessToken: null })).result).toEqual({
      kind: "NEEDS_RELOGIN",
    });
    expect(
      (
        await run({
          fetch: recordingFetch(jsonResponse(401, { error: "unauthorized" })),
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

  it("returns FAILED for other status, malformed JSON, and bad shape", async () => {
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
            status: 200,
            json: async () => {
              throw new Error("not json");
            },
          }),
        })
      ).result,
    ).toEqual({ kind: "FAILED" });
    expect(
      (await run({ fetch: recordingFetch(jsonResponse(200, { ok: true })) }))
        .result,
    ).toEqual({ kind: "FAILED" });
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
    const pending = previewOrder(BODY, {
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
      return jsonResponse(200, plan(true));
    }
    const { result } = await run({
      fetch: strictFetch as unknown as SessionCheckFetch,
    });
    expect(result.kind).toBe("OK");
  });
});
