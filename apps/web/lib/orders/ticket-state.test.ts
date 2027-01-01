import { describe, expect, it } from "vitest";
import {
  confirmDialogLines,
  formSignature,
  nextRequestId,
  placeOrderEnabled,
  pollIntervalMs,
  previewMatchesForm,
  pollStopMessage,
  shouldStopPolling,
  type TicketForm,
} from "./ticket-state";

const ACCOUNT = "11111111-1111-4111-8111-111111111111";

function form(overrides: Partial<TicketForm> = {}): TicketForm {
  return {
    symbol: "BTC",
    side: "BUY",
    orderType: "MARKET",
    notional: "20",
    limitPrice: "",
    accountIds: [ACCOUNT],
    ...overrides,
  };
}

describe("ticket-state", () => {
  it("treats a form change as a different preview signature", () => {
    const original = formSignature(form());
    expect(previewMatchesForm(original, form())).toBe(true);
    expect(previewMatchesForm(original, form({ notional: "21" }))).toBe(false);
    expect(previewMatchesForm(null, form())).toBe(false);
  });

  it("keeps the same request id for the same form and after TEMPORARY", () => {
    const signature = formSignature(form());
    const kept = nextRequestId({
      previousId: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
      previousSignature: signature,
      form: form(),
      lastSubmitKind: "TEMPORARY",
      generate: () => "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
    });
    expect(kept).toBe("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa");
    const failed = nextRequestId({
      previousId: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
      previousSignature: signature,
      form: form(),
      lastSubmitKind: "FAILED",
      generate: () => "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
    });
    expect(failed).toBe("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa");
  });

  it("makes a new request id when the form changes", () => {
    const next = nextRequestId({
      previousId: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
      previousSignature: formSignature(form()),
      form: form({ side: "SELL" }),
      lastSubmitKind: "TEMPORARY",
      generate: () => "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
    });
    expect(next).toBe("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb");
  });

  it("disables place when there is no OK preview or a submit is running", () => {
    const signature = formSignature(form());
    expect(
      placeOrderEnabled({
        previewKind: null,
        previewSignature: null,
        form: form(),
        submitting: false,
      }),
    ).toBe(false);
    expect(
      placeOrderEnabled({
        previewKind: "NOT_ALLOWED",
        previewSignature: signature,
        form: form(),
        submitting: false,
      }),
    ).toBe(false);
    expect(
      placeOrderEnabled({
        previewKind: "OK",
        previewSignature: signature,
        form: form(),
        submitting: true,
      }),
    ).toBe(false);
    expect(
      placeOrderEnabled({
        previewKind: "OK",
        previewSignature: signature,
        form: form(),
        submitting: false,
      }),
    ).toBe(true);
  });

  it("stops polling when final, at 120 seconds, or on NEEDS_RELOGIN", () => {
    expect(
      shouldStopPolling({
        elapsedMs: 4000,
        resultKind: "OK",
        legs: [{ status: "FILLED" }],
      }),
    ).toBe(true);
    expect(
      shouldStopPolling({
        elapsedMs: 120_000,
        resultKind: "OK",
        legs: [{ status: "OPEN" }],
      }),
    ).toBe(true);
    expect(
      shouldStopPolling({
        elapsedMs: 2000,
        resultKind: "NEEDS_RELOGIN",
        legs: [],
      }),
    ).toBe(true);
    expect(
      shouldStopPolling({
        elapsedMs: 2000,
        resultKind: "TEMPORARY",
        legs: [{ status: "PENDING" }],
      }),
    ).toBe(false);
  });

  it("returns a poll-stop sentence for every result kind", () => {
    expect(pollStopMessage("OK", false, false)).toBe(null);
    expect(pollStopMessage("OK", false, true)).toBe(null);
    expect(pollStopMessage("NEEDS_RELOGIN", false)).toBe(
      "A fresh login with the second authenticator is needed.",
    );
    expect(pollStopMessage("NOT_FOUND", false)).toBe(
      "The order could not be found. Reload to check again.",
    );
    expect(pollStopMessage("MISCONFIGURED", false)).toBe(
      "The API address is not set up.",
    );
    expect(pollStopMessage("RATE_LIMITED", false)).toBe(null);
    expect(pollStopMessage("TEMPORARY", false)).toBe(null);
    expect(pollStopMessage("FAILED", false)).toBe(null);
    expect(pollStopMessage("OK", true, false)).toBe(
      "Stopped watching. Reload to check again.",
    );
  });

  it("never polls faster than 2000 ms", () => {
    expect(pollIntervalMs(500)).toBe(2000);
    expect(pollIntervalMs(2000)).toBe(2000);
    expect(pollIntervalMs(3000)).toBe(3000);
  });

  it("builds confirm dialog lines including TESTNET", () => {
    expect(
      confirmDialogLines({
        side: "BUY",
        symbol: "BTC",
        orderType: "MARKET",
        notional: "20",
        accountCount: 2,
      }),
    ).toEqual([
      "BUY BTC MARKET",
      "USD per account: 20",
      "Accounts: 2",
      "TESTNET",
    ]);
  });
});
