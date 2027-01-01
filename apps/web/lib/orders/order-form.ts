const SYMBOL = /^[A-Za-z0-9-]{1,32}$/;
const PLAIN_DECIMAL = /^[0-9]+(\.[0-9]+)?$/;
const ACCOUNT_ID =
  /^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$/;
const MAX_NOTIONAL = "1000000";
const MAX_LIMIT_PRICE = "1000000000";
const MAX_ACCOUNTS = 20;

export type OrderFormInput = {
  symbol: string;
  side: string;
  orderType: string;
  notional: string;
  limitPrice: string;
  accountIds: string[];
};

export type OrderRequestBody = {
  exchange_code: "hyperliquid";
  environment: "testnet";
  symbol: string;
  side: "BUY" | "SELL";
  order_type: "MARKET" | "LIMIT";
  notional_usd: string;
  limit_price?: string;
  account_ids: string[];
};

export type OrderFormError = {
  field: "symbol" | "side" | "orderType" | "notional" | "limitPrice" | "accounts";
  message: string;
};

export type OrderFormResult =
  | { ok: true; body: OrderRequestBody }
  | { ok: false; errors: OrderFormError[] };

export const ORDER_FORM_MESSAGES = {
  symbol: "Enter a market symbol.",
  side: "Choose buy or sell.",
  orderType: "Choose a market or limit order.",
  notional: "Enter a USD amount with at most 2 decimals, up to 1000000.",
  limitPrice: "Enter a limit price with at most 10 decimals.",
  limitRequired: "A limit order needs a limit price.",
  marketLimit: "A market order must not include a limit price.",
  accounts: "Select between 1 and 20 accounts.",
} as const;

/**
 * Turn form strings into the exact API body. Never uses floating point.
 */
export function validateOrderForm(input: OrderFormInput): OrderFormResult {
  const errors: OrderFormError[] = [];
  const symbol = input.symbol.trim();
  const side = input.side.trim();
  const orderType = input.orderType.trim();
  const notional = input.notional.trim();
  const limitPrice = input.limitPrice.trim();
  const accountIds = uniqueAccountIds(input.accountIds);

  if (!SYMBOL.test(symbol)) {
    errors.push({ field: "symbol", message: ORDER_FORM_MESSAGES.symbol });
  }
  if (side !== "BUY" && side !== "SELL") {
    errors.push({ field: "side", message: ORDER_FORM_MESSAGES.side });
  }
  if (orderType !== "MARKET" && orderType !== "LIMIT") {
    errors.push({ field: "orderType", message: ORDER_FORM_MESSAGES.orderType });
  }
  if (!isAllowedNotional(notional)) {
    errors.push({ field: "notional", message: ORDER_FORM_MESSAGES.notional });
  }
  if (orderType === "LIMIT") {
    if (limitPrice === "") {
      errors.push({
        field: "limitPrice",
        message: ORDER_FORM_MESSAGES.limitRequired,
      });
    } else if (!isAllowedLimitPrice(limitPrice)) {
      errors.push({
        field: "limitPrice",
        message: ORDER_FORM_MESSAGES.limitPrice,
      });
    }
  } else if (orderType === "MARKET" && limitPrice !== "") {
    errors.push({
      field: "limitPrice",
      message: ORDER_FORM_MESSAGES.marketLimit,
    });
  }
  if (accountIds === null) {
    errors.push({ field: "accounts", message: ORDER_FORM_MESSAGES.accounts });
  }

  if (errors.length > 0 || accountIds === null) {
    return { ok: false, errors };
  }
  if (side !== "BUY" && side !== "SELL") {
    return { ok: false, errors };
  }
  if (orderType !== "MARKET" && orderType !== "LIMIT") {
    return { ok: false, errors };
  }

  const body: OrderRequestBody = {
    exchange_code: "hyperliquid",
    environment: "testnet",
    symbol,
    side,
    order_type: orderType,
    notional_usd: notional,
    account_ids: accountIds,
  };
  if (orderType === "LIMIT") {
    body.limit_price = limitPrice;
  }
  return { ok: true, body };
}

function uniqueAccountIds(raw: string[]): string[] | null {
  const seen: string[] = [];
  for (const item of raw) {
    const id = item.trim();
    if (!ACCOUNT_ID.test(id)) {
      return null;
    }
    if (!seen.includes(id)) {
      seen.push(id);
    }
  }
  if (seen.length < 1 || seen.length > MAX_ACCOUNTS) {
    return null;
  }
  return seen;
}

function isAllowedNotional(value: string): boolean {
  return (
    isPositivePlain(value) &&
    decimalPlaces(value) <= 2 &&
    !exceedsMax(value, MAX_NOTIONAL)
  );
}

function isAllowedLimitPrice(value: string): boolean {
  return (
    isPositivePlain(value) &&
    decimalPlaces(value) <= 10 &&
    !exceedsMax(value, MAX_LIMIT_PRICE)
  );
}

function isPositivePlain(value: string): boolean {
  return PLAIN_DECIMAL.test(value) && !isZeroDecimal(value);
}

function isZeroDecimal(value: string): boolean {
  return /^0+(\.0+)?$/.test(value);
}

function decimalPlaces(value: string): number {
  const dot = value.indexOf(".");
  return dot === -1 ? 0 : value.length - dot - 1;
}

function exceedsMax(value: string, max: string): boolean {
  return comparePlain(value, max) > 0;
}

function comparePlain(left: string, right: string): number {
  const [leftIntRaw, leftFrac = ""] = left.split(".");
  const [rightIntRaw, rightFrac = ""] = right.split(".");
  const leftInt = stripLeadingZeros(leftIntRaw ?? "0");
  const rightInt = stripLeadingZeros(rightIntRaw ?? "0");
  if (leftInt.length !== rightInt.length) {
    return leftInt.length > rightInt.length ? 1 : -1;
  }
  if (leftInt !== rightInt) {
    return leftInt > rightInt ? 1 : -1;
  }
  const width = Math.max(leftFrac.length, rightFrac.length);
  const leftPad = leftFrac.padEnd(width, "0");
  const rightPad = rightFrac.padEnd(width, "0");
  if (leftPad === rightPad) {
    return 0;
  }
  return leftPad > rightPad ? 1 : -1;
}

function stripLeadingZeros(value: string): string {
  const stripped = value.replace(/^0+/, "");
  return stripped === "" ? "0" : stripped;
}
