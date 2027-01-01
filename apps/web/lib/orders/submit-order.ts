import { allowedApiBaseUrl, type SessionCheckFetch } from "../api/session-check";
import type { OrderRequestBody } from "./order-form";

const TIMEOUT_MS = 15_000;
const REQUEST_ID =
  /^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$/;

export type SubmitLeg = {
  account_id: string;
  label: string | null;
  quantity: string;
  filled_quantity: string;
  status: string;
};

export type NotAllowedAccount = {
  account_id: string;
  checks: string[];
};

export type SubmitOrderDeps = {
  apiBaseUrl: string;
  accessToken: string | null;
  fetch: SessionCheckFetch;
};

export type SubmitOrderResult =
  | {
      kind: "ACCEPTED";
      request_id: string;
      created: boolean;
      status: string;
      legs: SubmitLeg[];
    }
  | { kind: "NOT_ALLOWED"; accounts: NotAllowedAccount[] }
  | { kind: "CONFLICT" }
  | { kind: "NEEDS_RELOGIN" }
  | { kind: "RATE_LIMITED" }
  | { kind: "TEMPORARY" }
  | { kind: "MISCONFIGURED" }
  | { kind: "FAILED" };

/**
 * Make one request id. The caller keeps this id when retrying the same form
 * so a retry cannot place a second order.
 */
export function newRequestId(randomUuid: () => string): string {
  return randomUuid();
}

/**
 * Store one OPEN request. Retry the same unchanged form with the same id.
 * Never throws. Never returns the token, URL, or any response text.
 */
export async function submitOrder(
  body: OrderRequestBody,
  requestId: string,
  deps: SubmitOrderDeps,
): Promise<SubmitOrderResult> {
  try {
    if (!REQUEST_ID.test(requestId)) {
      return { kind: "FAILED" };
    }

    const token = deps.accessToken;
    if (token === null || token.length === 0) {
      return { kind: "NEEDS_RELOGIN" };
    }

    const baseUrl = allowedApiBaseUrl(deps.apiBaseUrl);
    if (baseUrl === null) {
      return { kind: "MISCONFIGURED" };
    }

    const send = deps.fetch;
    const controller = new AbortController();
    const timer = setTimeout(() => {
      controller.abort();
    }, TIMEOUT_MS);

    try {
      const response = await send(`${baseUrl}/v1/orders`, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${token}`,
          "content-type": "application/json",
        },
        body: JSON.stringify({ ...body, request_id: requestId }),
        cache: "no-store",
        signal: controller.signal,
      });

      if (response.status === 401 || response.status === 403) {
        return { kind: "NEEDS_RELOGIN" };
      }
      if (response.status === 429) {
        return { kind: "RATE_LIMITED" };
      }
      if (response.status === 503) {
        return { kind: "TEMPORARY" };
      }
      if (response.status === 409) {
        const payload = await readJson(response);
        if (payload === UNREADABLE) {
          return { kind: "FAILED" };
        }
        return parseConflict(payload);
      }
      if (response.status !== 202) {
        return { kind: "FAILED" };
      }

      const payload = await readJson(response);
      if (payload === UNREADABLE) {
        return { kind: "FAILED" };
      }
      const accepted = parseAccepted(payload);
      if (accepted === null) {
        return { kind: "FAILED" };
      }
      return accepted;
    } catch {
      return { kind: "TEMPORARY" };
    } finally {
      clearTimeout(timer);
    }
  } catch {
    return { kind: "FAILED" };
  }
}

const UNREADABLE = Symbol("unreadable");

async function readJson(
  response: Pick<Response, "json">,
): Promise<unknown> {
  try {
    return await response.json();
  } catch {
    return UNREADABLE;
  }
}

function parseConflict(body: unknown): SubmitOrderResult {
  if (typeof body !== "object" || body === null || Array.isArray(body)) {
    return { kind: "FAILED" };
  }
  const row = body as Record<string, unknown>;
  if (row.error === "request_id_conflict") {
    return { kind: "CONFLICT" };
  }
  if (row.error !== "order_not_allowed" || !Array.isArray(row.accounts)) {
    return { kind: "FAILED" };
  }
  const accounts: NotAllowedAccount[] = [];
  for (const item of row.accounts) {
    const parsed = parseNotAllowedAccount(item);
    if (parsed === null) {
      return { kind: "FAILED" };
    }
    accounts.push(parsed);
  }
  return { kind: "NOT_ALLOWED", accounts };
}

function parseNotAllowedAccount(value: unknown): NotAllowedAccount | null {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    return null;
  }
  const row = value as Record<string, unknown>;
  if (typeof row.account_id !== "string") {
    return null;
  }
  if (!Array.isArray(row.checks) || !row.checks.every(isString)) {
    return null;
  }
  return { account_id: row.account_id, checks: row.checks };
}

function parseAccepted(body: unknown): SubmitOrderResult | null {
  if (typeof body !== "object" || body === null || Array.isArray(body)) {
    return null;
  }
  const row = body as Record<string, unknown>;
  if (typeof row.request_id !== "string" || typeof row.created !== "boolean") {
    return null;
  }
  if (typeof row.status !== "string" || !Array.isArray(row.legs)) {
    return null;
  }
  const legs: SubmitLeg[] = [];
  for (const item of row.legs) {
    const leg = parseLeg(item);
    if (leg === null) {
      return null;
    }
    legs.push(leg);
  }
  return {
    kind: "ACCEPTED",
    request_id: row.request_id,
    created: row.created,
    status: row.status,
    legs,
  };
}

function parseLeg(value: unknown): SubmitLeg | null {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    return null;
  }
  const row = value as Record<string, unknown>;
  if (typeof row.account_id !== "string") {
    return null;
  }
  if (row.label !== null && typeof row.label !== "string") {
    return null;
  }
  if (typeof row.quantity !== "string" || typeof row.filled_quantity !== "string") {
    return null;
  }
  if (typeof row.status !== "string") {
    return null;
  }
  return {
    account_id: row.account_id,
    label: row.label,
    quantity: row.quantity,
    filled_quantity: row.filled_quantity,
    status: row.status,
  };
}

function isString(value: unknown): value is string {
  return typeof value === "string";
}
