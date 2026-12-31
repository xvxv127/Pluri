export type ConnectResultKind =
  | "CONNECTED"
  | "REJECTED"
  | "BAD_REQUEST"
  | "RATE_LIMITED"
  | "NEEDS_RELOGIN"
  | "TEMPORARY"
  | "FAILED";

export type ConnectResultView = {
  kind: ConnectResultKind;
  message: string;
};

const CONNECTED =
  "The key was saved and is being checked. The status will become active shortly.";
const REJECTED = "This key could not be accepted.";
const BAD_REQUEST = "The request could not be sent.";
const NEEDS_RELOGIN =
  "A fresh login with the second authenticator is needed.";
const TEMPORARY = "The connection could not be completed. Please try again.";
const FAILED = "The connection could not be completed.";
const RATE_LIMIT_GENERIC = "Please wait and try again.";

export function describeConnectResponse(
  status: number,
  bodyJson: unknown,
  retryAfter?: unknown,
): ConnectResultView {
  void bodyJson;
  if (status === 201) {
    return { kind: "CONNECTED", message: CONNECTED };
  }
  if (status === 400 && isKeyNotAccepted(bodyJson)) {
    return { kind: "REJECTED", message: REJECTED };
  }
  if (status === 413 || status === 415 || status === 422) {
    return { kind: "BAD_REQUEST", message: BAD_REQUEST };
  }
  if (status === 429) {
    return { kind: "RATE_LIMITED", message: rateLimitMessage(retryAfter) };
  }
  if (status === 401 || status === 403) {
    return { kind: "NEEDS_RELOGIN", message: NEEDS_RELOGIN };
  }
  if (status === 503) {
    return { kind: "TEMPORARY", message: TEMPORARY };
  }
  return { kind: "FAILED", message: FAILED };
}

function isKeyNotAccepted(bodyJson: unknown): boolean {
  if (bodyJson === null || typeof bodyJson !== "object") {
    return false;
  }
  return (bodyJson as { error?: unknown }).error === "key_not_accepted";
}

function rateLimitMessage(retryAfter: unknown): string {
  if (typeof retryAfter !== "number" || !Number.isInteger(retryAfter) || retryAfter < 0) {
    return RATE_LIMIT_GENERIC;
  }
  return `Please wait ${retryAfter} seconds and try again.`;
}
