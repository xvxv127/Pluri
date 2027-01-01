import { allowedApiBaseUrl, type SessionCheckFetch } from "../api/session-check";

const TIMEOUT_MS = 15_000;

export type MarketRow = {
  exchange_code: string;
  environment: string;
  symbol: string;
  size_decimals: number;
  max_leverage: number;
  mid: string | null;
  oracle: string | null;
  tradable: boolean;
};

export type LoadMarketsDeps = {
  apiBaseUrl: string;
  accessToken: string | null;
  fetch: SessionCheckFetch;
};

export type LoadMarketsResult =
  | { kind: "OK"; fetched_at_ms: number; markets: MarketRow[] }
  | { kind: "NEEDS_RELOGIN" }
  | { kind: "MISCONFIGURED" }
  | { kind: "TEMPORARY" }
  | { kind: "FAILED" };

/**
 * Load the public testnet market list.
 * Never throws. Never returns the token, URL, or any response text.
 */
export async function loadMarkets(
  deps: LoadMarketsDeps,
): Promise<LoadMarketsResult> {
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
      const response = await send(`${baseUrl}/v1/markets`, {
        method: "GET",
        headers: { Authorization: `Bearer ${token}` },
        cache: "no-store",
        signal: controller.signal,
      });

      if (response.status === 401) {
        return { kind: "NEEDS_RELOGIN" };
      }
      if (response.status === 429 || response.status === 503) {
        return { kind: "TEMPORARY" };
      }
      if (response.status !== 200) {
        return { kind: "FAILED" };
      }

      const body = await readJson(response);
      if (body === UNREADABLE) {
        return { kind: "FAILED" };
      }
      const parsed = parseMarketsBody(body);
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

function parseMarketsBody(
  body: unknown,
): { fetched_at_ms: number; markets: MarketRow[] } | null {
  if (typeof body !== "object" || body === null || Array.isArray(body)) {
    return null;
  }
  const row = body as Record<string, unknown>;
  if (!isInteger(row.fetched_at_ms) || !Array.isArray(row.markets)) {
    return null;
  }
  const markets: MarketRow[] = [];
  for (const item of row.markets) {
    const market = parseMarket(item);
    if (market === null) {
      return null;
    }
    markets.push(market);
  }
  return { fetched_at_ms: row.fetched_at_ms, markets };
}

function parseMarket(value: unknown): MarketRow | null {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    return null;
  }
  const row = value as Record<string, unknown>;
  if (typeof row.exchange_code !== "string") {
    return null;
  }
  if (typeof row.environment !== "string") {
    return null;
  }
  if (typeof row.symbol !== "string") {
    return null;
  }
  if (!isInteger(row.size_decimals) || !isInteger(row.max_leverage)) {
    return null;
  }
  if (!isDecimalOrNull(row.mid) || !isDecimalOrNull(row.oracle)) {
    return null;
  }
  if (typeof row.tradable !== "boolean") {
    return null;
  }
  return {
    exchange_code: row.exchange_code,
    environment: row.environment,
    symbol: row.symbol,
    size_decimals: row.size_decimals,
    max_leverage: row.max_leverage,
    mid: row.mid,
    oracle: row.oracle,
    tradable: row.tradable,
  };
}

function isDecimalOrNull(value: unknown): value is string | null {
  return value === null || typeof value === "string";
}

function isInteger(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value);
}
