import { describe, expect, it } from "vitest";
import {
  ORDER_FORM_MESSAGES,
  validateOrderForm,
  type OrderFormInput,
} from "./order-form";

const ACCOUNT = "11111111-1111-4111-8111-111111111111";

function form(overrides: Partial<OrderFormInput> = {}): OrderFormInput {
  return {
    symbol: "BTC",
    side: "BUY",
    orderType: "MARKET",
    notional: "20",
    limitPrice: "",
    accountIds: [ACCOUNT],
    ...overrides,
  };
}

describe("validateOrderForm", () => {
  it("builds a market body without a limit price", () => {
    const result = validateOrderForm(
      form({ symbol: " BTC ", notional: " 20.50 ", limitPrice: "  " }),
    );
    expect(result).toEqual({
      ok: true,
      body: {
        exchange_code: "hyperliquid",
        environment: "testnet",
        symbol: "BTC",
        side: "BUY",
        order_type: "MARKET",
        notional_usd: "20.50",
        account_ids: [ACCOUNT],
      },
    });
  });

  it("builds a limit body with the typed limit price", () => {
    const result = validateOrderForm(
      form({
        orderType: "LIMIT",
        side: "SELL",
        notional: "1000000",
        limitPrice: "46027.1234567890",
      }),
    );
    expect(result.ok).toBe(true);
    if (result.ok) {
      expect(result.body.limit_price).toBe("46027.1234567890");
      expect(result.body.order_type).toBe("LIMIT");
    }
  });

  it("rejects exponent, signs, commas, empty, and too many decimals", () => {
    for (const notional of ["", "1e2", "+20", "-20", "1,000", "20.123", "0"]) {
      const result = validateOrderForm(form({ notional }));
      expect(result.ok).toBe(false);
      if (!result.ok) {
        expect(result.errors.some((item) => item.field === "notional")).toBe(
          true,
        );
      }
    }
    const over = validateOrderForm(form({ notional: "1000000.01" }));
    expect(over.ok).toBe(false);
  });

  it("requires a limit price for LIMIT and forbids one for MARKET", () => {
    const missing = validateOrderForm(form({ orderType: "LIMIT", limitPrice: "" }));
    expect(missing.ok).toBe(false);
    if (!missing.ok) {
      expect(missing.errors).toContainEqual({
        field: "limitPrice",
        message: ORDER_FORM_MESSAGES.limitRequired,
      });
    }
    const market = validateOrderForm(form({ limitPrice: "100" }));
    expect(market.ok).toBe(false);
    if (!market.ok) {
      expect(market.errors).toContainEqual({
        field: "limitPrice",
        message: ORDER_FORM_MESSAGES.marketLimit,
      });
    }
  });

  it("requires 1 to 20 valid account ids", () => {
    expect(validateOrderForm(form({ accountIds: [] })).ok).toBe(false);
    const many = Array.from({ length: 21 }, (_item, index) => {
      const suffix = String(index).padStart(12, "0");
      return `11111111-1111-4111-8111-${suffix}`;
    });
    expect(validateOrderForm(form({ accountIds: many })).ok).toBe(false);
    expect(validateOrderForm(form({ accountIds: ["not-a-uuid"] })).ok).toBe(false);
  });
});
