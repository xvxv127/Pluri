import { afterEach, describe, expect, it, vi } from "vitest";
import {
  checkApiSession,
  type SessionCheckFetch,
  type SessionCheckStatus,
} from "./session-check";

const TOKEN = "test-access-token-value";
const HTTPS_BASE = "https://api.example.com";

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
  }) as SessionCheckFetch & { calls: typeof calls };
  fetchFn.calls = calls;
  return fetchFn;
}

async function run(
  overrides: {
    apiBaseUrl?: string;
    accessToken?: string | null;
    fetch?: SessionCheckFetch;
  } = {},
): Promise<{ status: SessionCheckStatus; fetch: ReturnType<typeof recordingFetch> }> {
  const fetchFn =
    (overrides.fetch as ReturnType<typeof recordingFetch> | undefined) ??
    recordingFetch(jsonResponse(200, { aal: "aal2" }));
  const status = await checkApiSession({
    apiBaseUrl: overrides.apiBaseUrl ?? HTTPS_BASE,
    accessToken:
      overrides.accessToken === undefined ? TOKEN : overrides.accessToken,
    fetch: fetchFn,
  });
  expect(status.includes(TOKEN)).toBe(false);
  return { status, fetch: fetchFn };
}

afterEach(() => {
  vi.useRealTimers();
});

describe("checkApiSession", () => {
  it("returns ok for 200 with exactly aal2", async () => {
    const { status, fetch } = await run();
    expect(status).toBe("ok");
    expect(fetch.calls).toHaveLength(1);
  });

  it("returns not_signed_in and makes no request when the token is missing", async () => {
    const { status, fetch } = await run({ accessToken: null });
    expect(status).toBe("not_signed_in");
    expect(fetch.calls).toHaveLength(0);
  });

  it("returns misconfigured and makes no request when the base URL is empty", async () => {
    const { status, fetch } = await run({ apiBaseUrl: "" });
    expect(status).toBe("misconfigured");
    expect(fetch.calls).toHaveLength(0);
  });

  it("returns misconfigured and makes no request when the base URL is not a URL", async () => {
    const { status, fetch } = await run({ apiBaseUrl: "not a url" });
    expect(status).toBe("misconfigured");
    expect(fetch.calls).toHaveLength(0);
  });

  it("allows http only for localhost and 127.0.0.1", async () => {
    const localhost = await run({ apiBaseUrl: "http://localhost:8000" });
    expect(localhost.status).toBe("ok");
    expect(localhost.fetch.calls).toHaveLength(1);

    const loopback = await run({ apiBaseUrl: "http://127.0.0.1:8000" });
    expect(loopback.status).toBe("ok");
    expect(loopback.fetch.calls).toHaveLength(1);

    const remoteHttp = await run({ apiBaseUrl: "http://api.example.com" });
    expect(remoteHttp.status).toBe("misconfigured");
    expect(remoteHttp.fetch.calls).toHaveLength(0);

    const lookalike = await run({ apiBaseUrl: "http://localhost.example.com" });
    expect(lookalike.status).toBe("misconfigured");
    expect(lookalike.fetch.calls).toHaveLength(0);
  });

  it("sends Authorization once with the token and does not cache", async () => {
    const { fetch } = await run();
    expect(fetch.calls).toHaveLength(1);
    expect(fetch.calls[0]?.url).toBe(`${HTTPS_BASE}/v1/session`);
    expect(fetch.calls[0]?.init?.method).toBe("GET");
    expect(fetch.calls[0]?.init?.cache).toBe("no-store");
    expect(fetch.calls[0]?.init?.headers).toEqual({
      Authorization: `Bearer ${TOKEN}`,
    });
  });

  it("returns unauthorized for 401", async () => {
    const { status } = await run({
      fetch: recordingFetch(jsonResponse(401, { error: "unauthorized" })),
    });
    expect(status).toBe("unauthorized");
  });

  it("returns mfa_required for 403 with that error body", async () => {
    const { status } = await run({
      fetch: recordingFetch(jsonResponse(403, { error: "mfa_required" })),
    });
    expect(status).toBe("mfa_required");
  });

  it("returns unexpected for any other 403 or status", async () => {
    const other403 = await run({
      fetch: recordingFetch(jsonResponse(403, { error: "forbidden" })),
    });
    expect(other403.status).toBe("unexpected");

    const serverError = await run({
      fetch: recordingFetch(jsonResponse(500, { error: "no" })),
    });
    expect(serverError.status).toBe("unexpected");
  });

  it("returns unexpected for a 200 body that is not exactly aal2", async () => {
    const extra = await run({
      fetch: recordingFetch(jsonResponse(200, { aal: "aal2", extra: true })),
    });
    expect(extra.status).toBe("unexpected");

    const wrong = await run({
      fetch: recordingFetch(jsonResponse(200, { aal: "aal1" })),
    });
    expect(wrong.status).toBe("unexpected");
  });

  it("returns unreachable on a network error", async () => {
    const { status } = await run({
      fetch: recordingFetch(new Error("network down")),
    });
    expect(status).toBe("unreachable");
  });

  it("returns unreachable on timeout", async () => {
    vi.useFakeTimers();
    const fetchFn: SessionCheckFetch = (_url, init) =>
      new Promise((_resolve, reject) => {
        init?.signal?.addEventListener("abort", () => {
          reject(new DOMException("Aborted", "AbortError"));
        });
      });

    const pending = checkApiSession({
      apiBaseUrl: HTTPS_BASE,
      accessToken: TOKEN,
      fetch: fetchFn,
    });
    await vi.advanceTimersByTimeAsync(5000);
    const status = await pending;
    expect(status).toBe("unreachable");
    expect(status.includes(TOKEN)).toBe(false);
  });
});
