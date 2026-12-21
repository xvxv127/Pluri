import { describe, expect, it } from "vitest";
import { normalizeTotpCode, validateTotpCode } from "./mfa-code";

describe("normalizeTotpCode", () => {
  it("removes spaces", () => {
    expect(normalizeTotpCode("123456")).toBe("123456");
    expect(normalizeTotpCode("123 456")).toBe("123456");
    expect(normalizeTotpCode(" 12 34 56 ")).toBe("123456");
  });
});

describe("validateTotpCode", () => {
  it("accepts exactly six digits", () => {
    expect(validateTotpCode("123456")).toBeNull();
    expect(validateTotpCode("123 456")).toBeNull();
  });

  it("rejects empty, letters, and other lengths", () => {
    expect(validateTotpCode("")).toBe("Enter the 6-digit code.");
    expect(validateTotpCode("   ")).toBe("Enter the 6-digit code.");
    expect(validateTotpCode("12345")).toBe("Enter the 6-digit code.");
    expect(validateTotpCode("1234567")).toBe("Enter the 6-digit code.");
    expect(validateTotpCode("abcdef")).toBe("Enter the 6-digit code.");
    expect(validateTotpCode("12ab56")).toBe("Enter the 6-digit code.");
  });
});
