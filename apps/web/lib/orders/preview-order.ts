import { allowedApiBaseUrl, type SessionCheckFetch } from "../api/session-check";
import type { OrderRequestBody } from "./order-form";

const TIMEOUT_MS = 15_000;

export type PreviewAccountRow = {
  account_id: string;
  label: string | null;
  quantity: string;
  estimated_notional: string;
  checks: string[];
};

export type PreviewPlan = {
  ok: boolean;
  symbol: string;
  side: string;
  order_type: string;
  reference_price: string | null;
  fetched_at_ms: number;
  accounts: PreviewAccountRow[];
};

export type PreviewOrderDeps = {
  apiBaseUrl: string;
  accessToken: string | null;
  fetch: SessionCheckFetch;
};

export type PreviewOrderResult =
  | { kind: "OK"; plan: PreviewPlan }
  | { kind: "NOT_ALLOWED"; plan: PreviewPlan }
  | { kind: "NEEDS_RELOGIN" }
  | { kind: "RATE_LIMITED" }
  | { kind: "TEMPORARY" }
  | { kind: "MISCONFIGURED" }
  | { kind: "FAILED" };

/**
 * Ask the API to size one order. Stores nothing and sends nothing.
 * Never throws. Never returns the token, URL, or any response text.
 */
export async function previewOrder(
  body: OrderRequestBody,
  deps: PreviewOrderDeps,
): Promise<PreviewOrderResult> {
  try {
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
      const response = await send(`${baseUrl}/v1/orders/preview`, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${token}`,
          "content-type": "application/json",
        },
        body: JSON.stringify(body),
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
      if (response.status !== 200) {
        return { kind: "FAILED" };
      }

      const payload = await readJson(response);
      if (payload === UNREADABLE) {
        return { kind: "FAILED" };
      }
      const plan = parsePreviewBody(payload);
      if (plan === null) {
        return { kind: "FAILED" };
      }
      if (!plan.ok) {
        return { kind: "NOT_ALLOWED", plan };
      }
      return { kind: "OK", plan };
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

function parsePreviewBody(body: unknown): PreviewPlan | null {
  if (typeof body !== "object" || body === null || Array.isArray(body)) {
    return null;
  }
  const row = body as Record<string, unknown>;
  if (typeof row.ok !== "boolean") {
    return null;
  }
  if (typeof row.symbol !== "string") {
    return null;
  }
  if (typeof row.side !== "string" || typeof row.order_type !== "string") {
    return null;
  }
  if (row.reference_price !== null && typeof row.reference_price !== "string") {
    return null;
  }
  if (!isInteger(row.fetched_at_ms) || !Array.isArray(row.accounts)) {
    return null;
  }
  const accounts: PreviewAccountRow[] = [];
  for (const item of row.accounts) {
    const account = parsePreviewAccount(item);
    if (account === null) {
      return null;
    }
    accounts.push(account);
  }
  return {
    ok: row.ok,
    symbol: row.symbol,
    side: row.side,
    order_type: row.order_type,
    reference_price: row.reference_price,
    fetched_at_ms: row.fetched_at_ms,
    accounts,
  };
}

function parsePreviewAccount(value: unknown): PreviewAccountRow | null {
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
  if (typeof row.quantity !== "string") {
    return null;
  }
  if (typeof row.estimated_notional !== "string") {
    return null;
  }
  if (!Array.isArray(row.checks) || !row.checks.every(isString)) {
    return null;
  }
  return {
    account_id: row.account_id,
    label: row.label,
    quantity: row.quantity,
    estimated_notional: row.estimated_notional,
    checks: row.checks,
  };
}

function isString(value: unknown): value is string {
  return typeof value === "string";
}

function isInteger(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value);
}
