import { allowedApiBaseUrl, type SessionCheckFetch } from "../api/session-check";

const TIMEOUT_MS = 15_000;
const DAY_MS = 86_400_000;
const ACCOUNT_STATUSES = [
  "CONNECTING",
  "ACTIVE",
  "DEGRADED",
  "AUTH_FAILED",
  "AGENT_EXPIRED",
  "DISCONNECTED",
] as const;
export type AccountEnvironment = "TESTNET" | "LIVE";
export type ListedAccountStatus = (typeof ACCOUNT_STATUSES)[number];

export type ListedAccount = {
  account_id: string;
  label: string | null;
  exchange_code: string;
  environment: AccountEnvironment;
  account_status: ListedAccountStatus;
  credential_status: string | null;
  fingerprint: string | null;
  agent_valid_until_ms: number | null;
};

export type ListAccountsDeps = {
  apiBaseUrl: string;
  accessToken: string | null;
  fetch: SessionCheckFetch;
};

export type ListAccountsResult =
  | { kind: "OK"; accounts: ListedAccount[] }
  | { kind: "NEEDS_RELOGIN" }
  | { kind: "MISCONFIGURED" }
  | { kind: "TEMPORARY" }
  | { kind: "FAILED" };

export type AccountDescription = {
  title: string;
  exchangeLabel: string;
  networkLabel: string;
  statusLabel: string;
  expiryLabel: string | null;
};

const STATUS_LABELS: Record<ListedAccountStatus, string> = {
  CONNECTING: "Connecting",
  ACTIVE: "Active",
  DEGRADED: "Degraded",
  AUTH_FAILED: "Login failed",
  AGENT_EXPIRED: "Agent key expired",
  DISCONNECTED: "Disconnected",
};

/**
 * Load the signed-in user's connected accounts.
 * Never throws. Never returns the token, URL, or any response text.
 */
export async function loadAccounts(
  deps: ListAccountsDeps,
): Promise<ListAccountsResult> {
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
      const response = await send(`${baseUrl}/v1/accounts`, {
        method: "GET",
        headers: { Authorization: `Bearer ${token}` },
        cache: "no-store",
        signal: controller.signal,
      });

      if (response.status === 401 || response.status === 403) {
        return { kind: "NEEDS_RELOGIN" };
      }
      if (response.status !== 200) {
        return { kind: "TEMPORARY" };
      }

      const body = await readJson(response);
      if (body === UNREADABLE) {
        return { kind: "TEMPORARY" };
      }
      const accounts = parseAccountsBody(body);
      if (accounts === null) {
        return { kind: "FAILED" };
      }
      return { kind: "OK", accounts };
    } catch {
      return { kind: "TEMPORARY" };
    } finally {
      clearTimeout(timer);
    }
  } catch {
    return { kind: "TEMPORARY" };
  }
}

export function describeAccount(
  account: ListedAccount,
  nowMs: number,
): AccountDescription {
  return {
    title: account.label === null ? "Unnamed account" : account.label,
    exchangeLabel:
      account.exchange_code === "hyperliquid"
        ? "Hyperliquid"
        : account.exchange_code,
    networkLabel: account.environment === "LIVE" ? "Live" : "Testnet",
    statusLabel: STATUS_LABELS[account.account_status],
    expiryLabel: expiryLabel(account.agent_valid_until_ms, nowMs),
  };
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

function parseAccountsBody(body: unknown): ListedAccount[] | null {
  if (typeof body !== "object" || body === null || Array.isArray(body)) {
    return null;
  }
  const accounts = (body as { accounts?: unknown }).accounts;
  if (!Array.isArray(accounts)) {
    return null;
  }
  const parsed: ListedAccount[] = [];
  for (const item of accounts) {
    const account = parseAccount(item);
    if (account !== null) {
      parsed.push(account);
    }
  }
  return parsed;
}

function parseAccount(value: unknown): ListedAccount | null {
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
  if (typeof row.exchange_code !== "string") {
    return null;
  }
  if (!isEnvironment(row.environment)) {
    return null;
  }
  if (!isAccountStatus(row.account_status)) {
    return null;
  }
  if (row.credential_status !== null && typeof row.credential_status !== "string") {
    return null;
  }
  if (row.fingerprint !== null && typeof row.fingerprint !== "string") {
    return null;
  }
  if (
    row.agent_valid_until_ms !== null &&
    !isInteger(row.agent_valid_until_ms)
  ) {
    return null;
  }

  return {
    account_id: row.account_id,
    label: row.label,
    exchange_code: row.exchange_code,
    environment: row.environment,
    account_status: row.account_status,
    credential_status: row.credential_status,
    fingerprint: row.fingerprint,
    agent_valid_until_ms: row.agent_valid_until_ms,
  };
}

function isEnvironment(value: unknown): value is AccountEnvironment {
  return value === "TESTNET" || value === "LIVE";
}

function isAccountStatus(value: unknown): value is ListedAccountStatus {
  return (
    typeof value === "string" &&
    (ACCOUNT_STATUSES as readonly string[]).includes(value)
  );
}

function isInteger(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value);
}

function expiryLabel(untilMs: number | null, nowMs: number): string | null {
  if (untilMs === null) {
    return null;
  }
  if (untilMs < nowMs) {
    return "Agent key expired";
  }
  const remainingMs = untilMs - nowMs;
  if (remainingMs < DAY_MS) {
    return "Agent key valid for less than a day";
  }
  const days = Math.floor(remainingMs / DAY_MS);
  const unit = days === 1 ? "day" : "days";
  return `Agent key valid for ${days} more ${unit}`;
}
