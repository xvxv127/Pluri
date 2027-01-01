import type { OrderFormInput } from "./order-form";
import { isFinalStatus } from "./order-status";

export const POLL_INTERVAL_MS = 2000;
export const POLL_LIMIT_MS = 120_000;

export const TICKET_ERRORS = {
  NEEDS_RELOGIN: "A fresh login with the second authenticator is needed.",
  RATE_LIMITED: "Too many requests. Wait a moment.",
  TEMPORARY: "Temporary problem. You can try again.",
  MISCONFIGURED: "The API address is not set up.",
  FAILED: "Something went wrong.",
  CONFLICT:
    "This request id was already used for a different order. Change the form and try again.",
} as const;

export type TicketForm = OrderFormInput;

export function formSignature(form: TicketForm): string {
  const accountIds = [...form.accountIds].map((id) => id.trim()).sort();
  return JSON.stringify({
    symbol: form.symbol,
    side: form.side,
    orderType: form.orderType,
    notional: form.notional,
    limitPrice: form.limitPrice,
    accountIds,
  });
}

export function previewMatchesForm(
  previewSignature: string | null,
  form: TicketForm,
): boolean {
  return previewSignature !== null && previewSignature === formSignature(form);
}

export function placeOrderEnabled(input: {
  previewKind: "OK" | "NOT_ALLOWED" | null;
  previewSignature: string | null;
  form: TicketForm;
  submitting: boolean;
}): boolean {
  if (input.submitting) {
    return false;
  }
  if (input.previewKind !== "OK") {
    return false;
  }
  return previewMatchesForm(input.previewSignature, input.form);
}

export function nextRequestId(input: {
  previousId: string | null;
  previousSignature: string | null;
  form: TicketForm;
  lastSubmitKind: "TEMPORARY" | "FAILED" | "ACCEPTED" | null;
  generate: () => string;
}): string {
  void input.lastSubmitKind;
  const signature = formSignature(input.form);
  if (input.previousId !== null && input.previousSignature === signature) {
    return input.previousId;
  }
  return input.generate();
}

export function confirmDialogLines(input: {
  side: string;
  symbol: string;
  orderType: string;
  notional: string;
  accountCount: number;
}): string[] {
  return [
    `${input.side} ${input.symbol} ${input.orderType}`,
    `USD per account: ${input.notional}`,
    `Accounts: ${input.accountCount}`,
    "TESTNET",
  ];
}

export function pollIntervalMs(requestedMs: number = POLL_INTERVAL_MS): number {
  if (!Number.isFinite(requestedMs) || requestedMs < POLL_INTERVAL_MS) {
    return POLL_INTERVAL_MS;
  }
  return requestedMs;
}

export const STOPPED_WATCHING = "Stopped watching. Reload to check again.";
export const ORDER_NOT_FOUND =
  "The order could not be found. Reload to check again.";

export function shouldStopPolling(input: {
  elapsedMs: number;
  resultKind: string;
  legs: Array<{ status: string }>;
}): boolean {
  if (
    input.resultKind === "NEEDS_RELOGIN" ||
    input.resultKind === "NOT_FOUND" ||
    input.resultKind === "MISCONFIGURED"
  ) {
    return true;
  }
  if (input.elapsedMs >= POLL_LIMIT_MS) {
    return true;
  }
  if (input.resultKind === "OK" && isFinalStatus(input.legs)) {
    return true;
  }
  return false;
}

export function pollStopMessage(
  resultKind: string,
  timedOut: boolean,
  okFinal = false,
): string | null {
  if (resultKind === "NEEDS_RELOGIN") {
    return TICKET_ERRORS.NEEDS_RELOGIN;
  }
  if (resultKind === "NOT_FOUND") {
    return ORDER_NOT_FOUND;
  }
  if (resultKind === "MISCONFIGURED") {
    return TICKET_ERRORS.MISCONFIGURED;
  }
  if (okFinal) {
    return null;
  }
  if (timedOut) {
    return STOPPED_WATCHING;
  }
  return null;
}

export function shouldKeepPolling(resultKind: string): boolean {
  return (
    resultKind === "OK" ||
    resultKind === "RATE_LIMITED" ||
    resultKind === "TEMPORARY"
  );
}

export function orderReference(requestId: string): string {
  return `Order reference: ${requestId.slice(0, 8)}`;
}
