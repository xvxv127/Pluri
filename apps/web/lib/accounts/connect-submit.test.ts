import { describe, expect, it } from "vitest";
import type { SessionCheckFetch } from "../api/session-check";
import type { ConnectFormInput } from "./connect-form";
import { submitConnect, type ConnectSubmitResult } from "./connect-submit";

const TOKEN = "test-access-token-value";
const HTTPS_BASE = "https://api.example.com";

function fakeKey(): string {
  return "a".repeat(64);
}

function fakeAddress(): string {
  return `0x${"b".repeat(40)}`;
}

function validInput(): ConnectFormInput {
  return {
    masterAddress: fakeAddress(),
    agentKey: fakeKey(),
    label: "desk",
  };
}

function jsonResponse(
  status: number,
  body: unknown,
  retryAfter?: string,
): ConnectHttpResponse {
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

type ConnectHttpResponse = Pick<Response, "status" | "json"> & {
  headers: { get(name: string): string | null };
};

function recordingFetch(
  response: ConnectHttpResponse | Error,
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
    input?: ConnectFormInput;
  } = {},
): Promise<{
  result: ConnectSubmitResult;
  fetch: ReturnType<typeof recordingFetch>;
}> {
  const fetchFn =
    (overrides.fetch as ReturnType<typeof recordingFetch> | undefined) ??
    recordingFetch(jsonResponse(201, { status: "PENDING" }));
  const result = await submitConnect(
    {
      apiBaseUrl: overrides.apiBaseUrl ?? HTTPS_BASE,
      accessToken:
        overrides.accessToken === undefined ? TOKEN : overrides.accessToken,
      fetch: fetchFn,
    },
    overrides.input ?? validInput(),
  );
  assertSafe(result);
  return { result, fetch: fetchFn };
}

function assertSafe(result: ConnectSubmitResult) {
  const text = JSON.stringify(result);
  expect(text).not.toContain(fakeKey());
  expect(text).not.toContain(fakeAddress());
  expect(text).not.toContain(TOKEN);
  expect(text).not.toContain(HTTPS_BASE);
  if ("message" in result) {
    expect(result.message).not.toMatch(/[0-9a-fA-F]{64}/);
    expect(result.message).not.toMatch(/0x[0-9a-fA-F]{40}/);
  }
}

describe("submitConnect", () => {
  it("returns INVALID and never calls fetch for bad input", async () => {
    const { result, fetch } = await run({
      input: { masterAddress: "nope", agentKey: "short", label: "" },
    });
    expect(result.kind).toBe("INVALID");
    expect(fetch.calls).toHaveLength(0);
  });

  it("returns NEEDS_RELOGIN and never calls fetch when the token is missing", async () => {
    const missing = await run({ accessToken: null });
    expect(missing.result.kind).toBe("NEEDS_RELOGIN");
    expect(missing.fetch.calls).toHaveLength(0);

    const empty = await run({ accessToken: "" });
    expect(empty.result.kind).toBe("NEEDS_RELOGIN");
    expect(empty.fetch.calls).toHaveLength(0);
  });

  it("returns MISCONFIGURED and never calls fetch for http on a non-local host", async () => {
    const { result, fetch } = await run({
      apiBaseUrl: "http://api.example.com",
    });
    expect(result.kind).toBe("MISCONFIGURED");
    expect(fetch.calls).toHaveLength(0);
  });

  it("sends Bearer auth, the connect URL, and the key only in the body", async () => {
    const { result, fetch } = await run();
    expect(result.kind).toBe("CONNECTED");
    expect(fetch.calls).toHaveLength(1);
    const call = fetch.calls[0];
    expect(call?.url).toBe(`${HTTPS_BASE}/v1/accounts/connect`);
    expect(call?.init?.method).toBe("POST");
    expect(call?.init?.headers).toEqual({
      "content-type": "application/json",
      Authorization: `Bearer ${TOKEN}`,
    });
    expect(String(call?.url)).not.toContain(fakeKey());
    expect(JSON.stringify(call?.init?.headers)).not.toContain(fakeKey());
    expect(String(call?.init?.body)).toContain(fakeKey());
  });

  it("maps API statuses through describeConnectResponse", async () => {
    const created = await run({
      fetch: recordingFetch(jsonResponse(201, { status: "PENDING" })),
    });
    expect(created.result.kind).toBe("CONNECTED");

    const rejected = await run({
      fetch: recordingFetch(jsonResponse(400, { error: "key_not_accepted" })),
    });
    expect(rejected.result).toEqual({
      kind: "REJECTED",
      message: "This key could not be accepted.",
    });

    const limited = await run({
      fetch: recordingFetch(jsonResponse(429, { error: "rate_limited" }, "12")),
    });
    expect(limited.result.kind).toBe("RATE_LIMITED");
    if (limited.result.kind === "RATE_LIMITED") {
      expect(limited.result.message).toBe("Please wait 12 seconds and try again.");
    }

    const relogin = await run({
      fetch: recordingFetch(jsonResponse(401, { error: "unauthorized" })),
    });
    expect(relogin.result.kind).toBe("NEEDS_RELOGIN");

    const temporary = await run({
      fetch: recordingFetch(jsonResponse(503, { error: "temporarily_unavailable" })),
    });
    expect(temporary.result.kind).toBe("TEMPORARY");

    const failed = await run({
      fetch: recordingFetch(jsonResponse(500, { error: "internal_error" })),
    });
    expect(failed.result.kind).toBe("FAILED");
  });

  it("returns FAILED when the body is not JSON", async () => {
    const fetchFn = recordingFetch({
      status: 400,
      json: async () => {
        throw new Error("not json");
      },
      headers: { get: () => null },
    });
    const { result } = await run({ fetch: fetchFn });
    expect(result.kind).toBe("FAILED");
  });

  it("returns TEMPORARY when fetch throws", async () => {
    const { result, fetch } = await run({
      fetch: recordingFetch(new Error("network down")),
    });
    expect(result.kind).toBe("TEMPORARY");
    expect(fetch.calls).toHaveLength(1);
  });

  it("calls fetch with no object as this", async () => {
    async function strictFetch(this: unknown) {
      if (this !== undefined) {
        throw new TypeError("Illegal invocation");
      }
      return jsonResponse(201, { status: "PENDING" });
    }

    const { result } = await run({
      fetch: strictFetch as unknown as SessionCheckFetch,
    });
    expect(result.kind).toBe("CONNECTED");
  });
});
