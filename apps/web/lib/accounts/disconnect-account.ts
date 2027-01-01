import { allowedApiBaseUrl, type SessionCheckFetch } from "../api/session-check";

const TIMEOUT_MS = 15_000;
const ACCOUNT_ID =
  /^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$/;
const RATE_LIMIT_GENERIC = "Please wait and try again.";

export type DisconnectAccountDeps = {
  apiBaseUrl: string;
  accessToken: string | null;
  fetch: SessionCheckFetch;
};

export type DisconnectAccountResult =
  | { kind: "DISCONNECTED" }
  | { kind: "NOT_FOUND" }
  | { kind: "NEEDS_RELOGIN" }
  | { kind: "RATE_LIMITED"; retryAfter?: number }
  | { kind: "TEMPORARY" }
  | { kind: "FAILED" }
  | { kind: "MISCONFIGURED" };

type DisconnectHttpResponse = Pick<Response, "status" | "json"> & {
  headers?: { get(name: string): string | null };
};

/**
 * Ask the API to disconnect one owned account.
 * Never throws. Never returns the token, URL, or any response text.
 */
export async function disconnectAccount(
  deps: DisconnectAccountDeps,
  accountId: string,
): Promise<DisconnectAccountResult> {
  try {
    const token = deps.accessToken;
    if (token === null || token.length === 0) {
      return { kind: "NEEDS_RELOGIN" };
    }

    const baseUrl = allowedApiBaseUrl(deps.apiBaseUrl);
    if (baseUrl === null) {
      return { kind: "MISCONFIGURED" };
    }

    if (!ACCOUNT_ID.test(accountId)) {
      return { kind: "NOT_FOUND" };
    }

    const send = deps.fetch;
    const controller = new AbortController();
    const timer = setTimeout(() => {
      controller.abort();
    }, TIMEOUT_MS);

    try {
      const response = (await send(
        `${baseUrl}/v1/accounts/${accountId}/disconnect`,
        {
          method: "POST",
          headers: { Authorization: `Bearer ${token}` },
          cache: "no-store",
          signal: controller.signal,
        },
      )) as DisconnectHttpResponse;

      if (response.status === 200) {
        return { kind: "DISCONNECTED" };
      }
      if (response.status === 404) {
        return { kind: "NOT_FOUND" };
      }
      if (response.status === 401 || response.status === 403) {
        return { kind: "NEEDS_RELOGIN" };
      }
      if (response.status === 429) {
        const retryAfter = parseRetryAfter(response.headers);
        return retryAfter === undefined
          ? { kind: "RATE_LIMITED" }
          : { kind: "RATE_LIMITED", retryAfter };
      }
      if (response.status === 503) {
        return { kind: "TEMPORARY" };
      }
      return { kind: "FAILED" };
    } catch {
      return { kind: "FAILED" };
    } finally {
      clearTimeout(timer);
    }
  } catch {
    return { kind: "FAILED" };
  }
}

export function disconnectMessage(result: DisconnectAccountResult): string {
  if (result.kind === "DISCONNECTED") {
    return "The account was disconnected. Pluri no longer holds its key.";
  }
  if (result.kind === "NOT_FOUND") {
    return "This account was not found.";
  }
  if (result.kind === "NEEDS_RELOGIN") {
    return "A fresh login with the second authenticator is needed.";
  }
  if (result.kind === "RATE_LIMITED") {
    return rateLimitMessage(result.retryAfter);
  }
  if (result.kind === "TEMPORARY") {
    return "The request could not be completed. Please try again.";
  }
  if (result.kind === "MISCONFIGURED") {
    return "The API address is not set up.";
  }
  return "The request could not be completed.";
}

function parseRetryAfter(
  headers: { get(name: string): string | null } | undefined,
): number | undefined {
  if (headers === undefined) {
    return undefined;
  }
  const raw = headers.get("Retry-After") ?? headers.get("retry-after");
  if (raw === null || !/^[0-9]+$/.test(raw)) {
    return undefined;
  }
  return Number(raw);
}

function rateLimitMessage(retryAfter: unknown): string {
  if (
    typeof retryAfter !== "number" ||
    !Number.isInteger(retryAfter) ||
    retryAfter < 0
  ) {
    return RATE_LIMIT_GENERIC;
  }
  return `Please wait ${retryAfter} seconds and try again.`;
}
