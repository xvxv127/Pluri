// Codes come from apps/api/src/pluri_api/orders/plan.py.
const CHECK_MESSAGES: Record<string, string> = {
  INSTRUMENT_NOT_TRADABLE: "This market cannot be traded right now.",
  PRICE_UNAVAILABLE: "A usable price is not available for this market.",
  ACCOUNT_NOT_FOUND: "This account was not found.",
  ACCOUNT_NOT_ACTIVE: "This account is not active.",
  AGENT_EXPIRED: "The agent key for this account has expired.",
  ENVIRONMENT_NOT_ALLOWED: "This account is not on testnet.",
  BELOW_MIN_SIZE: "The sized quantity is too small.",
  ABOVE_MAX_ORDER_NOTIONAL: "The USD amount is above the order cap.",
  BELOW_MIN_NOTIONAL: "The estimated order value is below the minimum.",
  LIMIT_TOO_FAR: "The limit price is too far from the current mid.",
};

const UNKNOWN_CHECK = "This account cannot take the order.";

export function describeCheck(code: string): string {
  return CHECK_MESSAGES[code] ?? UNKNOWN_CHECK;
}
