import { describe, expect, it } from "vitest";
import type { SessionCheckFetch } from "../api/session-check";
import { loadMarkets, type LoadMarketsResult, type MarketRow } from "./markets";

const TOKEN = "test-access-token-value";
const HTTPS_BASE = "https://api.example.com";

function fakeMarket(overrides: Partial<MarketRow> = {}): MarketRow {
  return {
    exchange_code: "hyperliquid",
    environment: "TESTNET",
    symbol: "BTC",
    size_decimals: 5,
    max_leverage: 40,
    mid: "46027.5",
    oracle: "45186.6",
    tradable: true,
    ...overrides,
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
): Promise<{ result: LoadMarketsResult; fetch: ReturnType<typeof recordingFetch> }> {
  const fetchFn =
    (overrides.fetch as ReturnType<typeof recordingFetch> | undefined) ??
    recordingFetch(
      jsonResponse(200, { fetched_at_ms: 1, markets: [fakeMarket()] }),
    );
  const result = await loadMarkets({
    apiBaseUrl: overrides.apiBaseUrl ?? HTTPS_BASE,
    accessToken:
      overrides.accessToken === undefined ? TOKEN : overrides.accessToken,
    fetch: fetchFn,
  });
  assertSafe(result);
  return { result, fetch: fetchFn };
}

function assertSafe(result: LoadMarketsResult) {
  const text = JSON.stringify(result);
  expect(text).not.toContain(TOKEN);
  expect(text).not.toContain(HTTPS_BASE);
}

describe("loadMarkets", () => {
  it("returns markets on the happy path and keeps decimals as strings", async () => {
    const market = fakeMarket({ mid: null, oracle: null, tradable: false });
    const { result, fetch } = await run({
      fetch: recordingFetch(
        jsonResponse(200, { fetched_at_ms: 42, markets: [market] }),
      ),
    });
    expect(result).toEqual({
      kind: "OK",
      fetched_at_ms: 42,
      markets: [market],
    });
    expect(fetch.calls[0]?.url).toBe(`${HTTPS_BASE}/v1/markets`);
    expect(fetch.calls[0]?.init?.method).toBe("GET");
  });

  it("returns NEEDS_RELOGIN for a missing token or 401", async () => {
    const missing = await run({ accessToken: null });
    expect(missing.result).toEqual({ kind: "NEEDS_RELOGIN" });
    const unauthorized = await run({
      fetch: recordingFetch(jsonResponse(401, { error: "unauthorized" })),
    });
    expect(unauthorized.result).toEqual({ kind: "NEEDS_RELOGIN" });
  });

  it("returns MISCONFIGURED for a bad base URL", async () => {
    const { result, fetch } = await run({ apiBaseUrl: "http://api.example.com" });
    expect(result).toEqual({ kind: "MISCONFIGURED" });
    expect(fetch.calls).toHaveLength(0);
  });

  it("returns TEMPORARY for 429 or 503", async () => {
    const limited = await run({
      fetch: recordingFetch(jsonResponse(429, { error: "rate_limited" })),
    });
    expect(limited.result).toEqual({ kind: "TEMPORARY" });
    const unavailable = await run({
      fetch: recordingFetch(jsonResponse(503, { error: "temporarily_unavailable" })),
    });
    expect(unavailable.result).toEqual({ kind: "TEMPORARY" });
  });

  it("returns FAILED for other errors and malformed JSON", async () => {
    const server = await run({
      fetch: recordingFetch(jsonResponse(500, { error: "internal_error" })),
    });
    expect(server.result).toEqual({ kind: "FAILED" });
    const bad = await run({
      fetch: recordingFetch({
        status: 200,
        json: async () => {
          throw new Error("not json");
        },
      }),
    });
    expect(bad.result).toEqual({ kind: "FAILED" });
    const shape = await run({
      fetch: recordingFetch(jsonResponse(200, { markets: [] })),
    });
    expect(shape.result).toEqual({ kind: "FAILED" });
  });

  it("returns TEMPORARY when fetch throws or times out", async () => {
    const thrown = await run({
      fetch: recordingFetch(new Error("network down")),
    });
    expect(thrown.result).toEqual({ kind: "TEMPORARY" });

    const hanging: SessionCheckFetch = (_url, init) =>
      new Promise((_resolve, reject) => {
        init?.signal?.addEventListener("abort", () => {
          reject(new DOMException("aborted", "AbortError"));
        });
      });
    const timed = loadMarkets({
      apiBaseUrl: HTTPS_BASE,
      accessToken: TOKEN,
      fetch: hanging,
    });
    await new Promise((resolve) => {
      setTimeout(resolve, 15_100);
    });
    const result = await timed;
    assertSafe(result);
    expect(result).toEqual({ kind: "TEMPORARY" });
  }, 20_000);

  it("calls fetch with no object as this", async () => {
    async function strictFetch(this: unknown) {
      if (this !== undefined) {
        throw new TypeError("Illegal invocation");
      }
      return jsonResponse(200, { fetched_at_ms: 1, markets: [fakeMarket()] });
    }
    const { result } = await run({
      fetch: strictFetch as unknown as SessionCheckFetch,
    });
    expect(result.kind).toBe("OK");
  });
});
