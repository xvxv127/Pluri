import { describe, expect, it } from "vitest";
import { describeConnectResponse } from "./connect-result";

function fakeKey(): string {
  return `0x${"c".repeat(64)}`;
}

function fakeAddress(): string {
  return `0x${"d".repeat(40)}`;
}

function leakyBody() {
  return {
    error: "key_not_accepted",
    agent_private_key: fakeKey(),
    master_address: fakeAddress(),
    message: fakeKey(),
  };
}

function assertSafe(message: string) {
  expect(message).not.toMatch(/[0-9a-fA-F]{64}/);
  expect(message).not.toMatch(/0x[0-9a-fA-F]{40}/);
  expect(message).not.toContain(fakeKey());
  expect(message).not.toContain(fakeAddress());
}

describe("describeConnectResponse", () => {
  it("maps 201 to CONNECTED", () => {
    const view = describeConnectResponse(201, {
      account_id: fakeAddress(),
      fingerprint: fakeKey(),
    });
    expect(view.kind).toBe("CONNECTED");
    expect(view.message).toBe(
      "The key was saved and is being checked. The status will become active shortly.",
    );
    assertSafe(view.message);
  });

  it("maps 400 key_not_accepted to the exact rejection sentence", () => {
    const view = describeConnectResponse(400, leakyBody());
    expect(view.kind).toBe("REJECTED");
    expect(view.message).toBe("This key could not be accepted.");
    assertSafe(view.message);
  });

  it("maps 413, 415, and 422 to BAD_REQUEST", () => {
    for (const status of [413, 415, 422]) {
      const view = describeConnectResponse(status, leakyBody());
      expect(view.kind).toBe("BAD_REQUEST");
      expect(view.message).toBe("The request could not be sent.");
      assertSafe(view.message);
    }
  });

  it("maps 429 and Retry-After seconds", () => {
    const waited = describeConnectResponse(429, leakyBody(), 12);
    expect(waited.kind).toBe("RATE_LIMITED");
    expect(waited.message).toBe("Please wait 12 seconds and try again.");
    assertSafe(waited.message);

    const zero = describeConnectResponse(429, leakyBody(), 0);
    expect(zero.message).toBe("Please wait 0 seconds and try again.");

    const missing = describeConnectResponse(429, leakyBody());
    expect(missing.message).toBe("Please wait and try again.");

    const text = describeConnectResponse(429, leakyBody(), "12");
    expect(text.message).toBe("Please wait and try again.");
    assertSafe(text.message);
  });

  it("maps 401 and 403 to NEEDS_RELOGIN", () => {
    for (const status of [401, 403]) {
      const view = describeConnectResponse(status, leakyBody());
      expect(view.kind).toBe("NEEDS_RELOGIN");
      expect(view.message).toBe(
        "A fresh login with the second authenticator is needed.",
      );
      assertSafe(view.message);
    }
  });

  it("maps 503 to TEMPORARY and other statuses to FAILED", () => {
    const temporary = describeConnectResponse(503, leakyBody());
    expect(temporary.kind).toBe("TEMPORARY");
    expect(temporary.message).toBe(
      "The connection could not be completed. Please try again.",
    );
    assertSafe(temporary.message);

    for (const status of [400, 404, 500, 502]) {
      const body = status === 400 ? { error: "other" } : leakyBody();
      const view = describeConnectResponse(status, body);
      expect(view.kind).toBe("FAILED");
      expect(view.message).toBe("The connection could not be completed.");
      assertSafe(view.message);
    }
  });
});
