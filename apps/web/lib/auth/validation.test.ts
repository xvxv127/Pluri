import { describe, expect, it } from "vitest";
import {
  validateEmail,
  validatePassword,
  validatePasswordMatch,
} from "./validation";

describe("validateEmail", () => {
  it("accepts a normal address", () => {
    expect(validateEmail("trader@example.com")).toBeNull();
  });

  it("rejects empty, incomplete, and spaced addresses", () => {
    expect(validateEmail("")).toBe("Enter an email address.");
    expect(validateEmail("   ")).toBe("Enter an email address.");
    expect(validateEmail("not-an-email")).toBe("Enter a valid email address.");
    expect(validateEmail("a@b")).toBe("Enter a valid email address.");
    expect(validateEmail("a @b.com")).toBe("Enter a valid email address.");
  });
});

describe("validatePassword", () => {
  it("requires at least 10 characters", () => {
    expect(validatePassword("short")).toBe(
      "Password must be at least 10 characters.",
    );
    expect(validatePassword("123456789")).toBe(
      "Password must be at least 10 characters.",
    );
    expect(validatePassword("1234567890")).toBeNull();
  });
});

describe("validatePasswordMatch", () => {
  it("requires both entries to be the same", () => {
    expect(validatePasswordMatch("1234567890", "1234567890")).toBeNull();
    expect(validatePasswordMatch("1234567890", "1234567891")).toBe(
      "Passwords do not match.",
    );
  });
});
