import { describe, expect, it } from "vitest";
import type { SessionCheckFetch } from "../api/session-check";
import {
  describeLegStatus,
  isFinalStatus,
  loadOrderStatus,
  type LoadOrderStatusResult,
} from "./order-status";

const TOKEN = "test-access-token-value";
const HTTPS_BASE = "https://api.example.com";
const ACCOUNT = "11111111-1111-4111-8111-111111111111";
const REQUEST_ID = "22222222-2222-4222-8222-222222222222";

const BODY = {
  request_id: REQUEST_ID,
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
  result: LoadOrderStatusResult;
  fetch: ReturnType<typeof recordingFetch>;
}> {
  const fetchFn =
    (overrides.fetch as ReturnType<typeof recordingFetch> | undefined) ??
    recordingFetch(jsonResponse(200, BODY));
  const result = await loadOrderStatus(overrides.requestId ?? REQUEST_ID, {
    apiBaseUrl: overrides.apiBaseUrl ?? HTTPS_BASE,
    accessToken:
      overrides.accessToken === undefined ? TOKEN : overrides.accessToken,
    fetch: fetchFn,
  });
  assertSafe(result);
  return { result, fetch: fetchFn };
}

function assertSafe(result: LoadOrderStatusResult) {
  const text = JSON.stringify(result);
  expect(text).not.toContain(TOKEN);
  expect(text).not.toContain(HTTPS_BASE);
}

describe("loadOrderStatus", () => {
  it("returns OK with the API legs", async () => {
    const { result, fetch } = await run();
    expect(result).toEqual({ kind: "OK", ...BODY });
    expect(fetch.calls[0]?.url).toBe(`${HTTPS_BASE}/v1/orders/${REQUEST_ID}`);
    expect(fetch.calls[0]?.init?.method).toBe("GET");
  });

  it("maps not found, login, rate limit, temporary, and misconfigured", async () => {
    expect((await run({ requestId: "bad" })).result).toEqual({
      kind: "NOT_FOUND",
    });
    expect(
      (
        await run({
          fetch: recordingFetch(jsonResponse(404, { error: "not_found" })),
        })
      ).result,
    ).toEqual({ kind: "NOT_FOUND" });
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

  it("returns FAILED for other status and malformed JSON", async () => {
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
    const pending = loadOrderStatus(REQUEST_ID, {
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
      return jsonResponse(200, BODY);
    }
    const { result } = await run({
      fetch: strictFetch as unknown as SessionCheckFetch,
    });
    expect(result.kind).toBe("OK");
  });
});

describe("describeLegStatus and isFinalStatus", () => {
  it("maps every real leg status and unknown to Unknown", () => {
    const expected = {
      PENDING: "Waiting to send",
      SKIPPED_INVALID: "Not sent",
      SENDING: "Sending",
      OPEN: "Open",
      PARTIALLY_FILLED: "Partly filled",
      FILLED: "Filled",
      REJECTED: "Rejected",
      UNCLEAR: "Unclear",
      NOT_PLACED: "Not placed",
      CANCELLED: "Cancelled",
      FAILED_NOT_SENT: "Not sent",
      NEEDS_REVIEW: "Needs review",
      DONE: "Done",
    } as const;
    for (const [status, label] of Object.entries(expected)) {
      expect(describeLegStatus(status).label).toBe(label);
    }
    expect(describeLegStatus("SOMETHING_ELSE")).toEqual({
      label: "Unknown",
      tone: "neutral",
    });
  });

  it("is final only when every leg is terminal", () => {
    expect(isFinalStatus([{ status: "FILLED" }, { status: "DONE" }])).toBe(true);
    expect(isFinalStatus([{ status: "FILLED" }, { status: "OPEN" }])).toBe(
      false,
    );
    expect(isFinalStatus([{ status: "NEEDS_REVIEW" }])).toBe(false);
    expect(isFinalStatus([])).toBe(false);
    expect(isFinalStatus([{ status: "UNKNOWN" }])).toBe(false);
  });
});
