import { allowedApiBaseUrl, type SessionCheckFetch } from "../api/session-check";

const TIMEOUT_MS = 15_000;
const REQUEST_ID =
  /^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$/;

// Real names from apps/api/src/pluri_api/engine/enums.py LegStatus.
const LEG_STATUSES = [
  "PENDING",
  "SKIPPED_INVALID",
  "SENDING",
  "OPEN",
  "PARTIALLY_FILLED",
  "FILLED",
  "REJECTED",
  "UNCLEAR",
  "NOT_PLACED",
  "CANCELLED",
  "FAILED_NOT_SENT",
  "NEEDS_REVIEW",
  "DONE",
] as const;

// Terminal names from apps/api/src/pluri_api/engine/machine.py TERMINAL_STATUSES.
const FINAL_STATUSES = new Set<string>([
  "SKIPPED_INVALID",
  "FILLED",
  "REJECTED",
  "NOT_PLACED",
  "CANCELLED",
  "FAILED_NOT_SENT",
  "DONE",
]);

export type LegStatusName = (typeof LEG_STATUSES)[number];
export type LegTone = "neutral" | "good" | "warn" | "bad";

export type OrderStatusLeg = {
  account_id: string;
  label: string | null;
  quantity: string;
  filled_quantity: string;
  status: string;
};

export type LoadOrderStatusDeps = {
  apiBaseUrl: string;
  accessToken: string | null;
  fetch: SessionCheckFetch;
};

export type LoadOrderStatusResult =
  | {
      kind: "OK";
      request_id: string;
      status: string;
      legs: OrderStatusLeg[];
    }
  | { kind: "NOT_FOUND" }
  | { kind: "NEEDS_RELOGIN" }
  | { kind: "RATE_LIMITED" }
  | { kind: "TEMPORARY" }
  | { kind: "MISCONFIGURED" }
  | { kind: "FAILED" };

const STATUS_VIEW: Record<LegStatusName, { label: string; tone: LegTone }> = {
  PENDING: { label: "Waiting to send", tone: "neutral" },
  SKIPPED_INVALID: { label: "Not sent", tone: "bad" },
  SENDING: { label: "Sending", tone: "neutral" },
  OPEN: { label: "Open", tone: "neutral" },
  PARTIALLY_FILLED: { label: "Partly filled", tone: "warn" },
  FILLED: { label: "Filled", tone: "good" },
  REJECTED: { label: "Rejected", tone: "bad" },
  UNCLEAR: { label: "Unclear", tone: "warn" },
  NOT_PLACED: { label: "Not placed", tone: "bad" },
  CANCELLED: { label: "Cancelled", tone: "bad" },
  FAILED_NOT_SENT: { label: "Not sent", tone: "bad" },
  NEEDS_REVIEW: { label: "Needs review", tone: "warn" },
  DONE: { label: "Done", tone: "good" },
};

/**
 * Read one stored order for the signed-in user.
 * Never throws. Never returns the token, URL, or any response text.
 */
export async function loadOrderStatus(
  requestId: string,
  deps: LoadOrderStatusDeps,
): Promise<LoadOrderStatusResult> {
  try {
    if (!REQUEST_ID.test(requestId)) {
      return { kind: "NOT_FOUND" };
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
      const response = await send(`${baseUrl}/v1/orders/${requestId}`, {
        method: "GET",
        headers: { Authorization: `Bearer ${token}` },
        cache: "no-store",
        signal: controller.signal,
      });

      if (response.status === 401 || response.status === 403) {
        return { kind: "NEEDS_RELOGIN" };
      }
      if (response.status === 404) {
        return { kind: "NOT_FOUND" };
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
      const parsed = parseStatusBody(payload);
      if (parsed === null) {
        return { kind: "FAILED" };
      }
      return { kind: "OK", ...parsed };
    } catch {
      return { kind: "TEMPORARY" };
    } finally {
      clearTimeout(timer);
    }
  } catch {
    return { kind: "FAILED" };
  }
}

export function describeLegStatus(status: string): {
  label: string;
  tone: LegTone;
} {
  if (isKnownStatus(status)) {
    return STATUS_VIEW[status];
  }
  return { label: "Unknown", tone: "neutral" };
}

export function isFinalStatus(legs: Array<{ status: string }>): boolean {
  if (legs.length === 0) {
    return false;
  }
  return legs.every((leg) => FINAL_STATUSES.has(leg.status));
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

function parseStatusBody(
  body: unknown,
): { request_id: string; status: string; legs: OrderStatusLeg[] } | null {
  if (typeof body !== "object" || body === null || Array.isArray(body)) {
    return null;
  }
  const row = body as Record<string, unknown>;
  if (typeof row.request_id !== "string" || typeof row.status !== "string") {
    return null;
  }
  if (!Array.isArray(row.legs)) {
    return null;
  }
  const legs: OrderStatusLeg[] = [];
  for (const item of row.legs) {
    const leg = parseLeg(item);
    if (leg === null) {
      return null;
    }
    legs.push(leg);
  }
  return { request_id: row.request_id, status: row.status, legs };
}

function parseLeg(value: unknown): OrderStatusLeg | null {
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

function isKnownStatus(value: string): value is LegStatusName {
  return (LEG_STATUSES as readonly string[]).includes(value);
}
