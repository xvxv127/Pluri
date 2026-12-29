import { describe, expect, it } from "vitest";
import {
  CHECK_EMAIL,
  CONNECTION,
  MFA_GENERIC,
  MFA_INVALID_CODE,
  RESET_SENT,
  isConnectionFailure,
  loginErrorMessage,
  mfaConnectionAwareMessage,
  mfaGenericErrorMessage,
  mfaVerifyErrorMessage,
  resetErrorMessage,
  signupErrorMessage,
} from "./messages";

const CONNECTION_MESSAGE =
  "We could not reach the sign-in service. Check your connection and try again.";

function assertSafeMessage(message: string) {
  const lower = message.toLowerCase();
  expect(lower).not.toContain("http");
  expect(lower).not.toContain("supabase");
  expect(message).not.toMatch(/\b[a-z0-9-]+(?:\.[a-z0-9-]+)+\b/i);
}

describe("isConnectionFailure", () => {
  it("is true for status 0", () => {
    expect(isConnectionFailure({ status: 0 })).toBe(true);
  });

  it("is true for name AuthRetryableFetchError", () => {
    expect(
      isConnectionFailure({ name: "AuthRetryableFetchError", status: 503 }),
    ).toBe(true);
  });

  it("is false for rate limit, credentials, unconfirmed email, and missing status", () => {
    expect(isConnectionFailure({ status: 429 })).toBe(false);
    expect(
      isConnectionFailure({ status: 400, code: "invalid_credentials" }),
    ).toBe(false);
    expect(isConnectionFailure({ code: "email_not_confirmed" })).toBe(false);
    expect(isConnectionFailure({})).toBe(false);
    expect(isConnectionFailure({ status: undefined })).toBe(false);
  });
});

describe("loginErrorMessage", () => {
  it("returns the connection message for a connection failure", () => {
    expect(loginErrorMessage({ status: 0 })).toBe(CONNECTION_MESSAGE);
    expect(
      loginErrorMessage({ name: "AuthRetryableFetchError" }),
    ).toBe(CONNECTION_MESSAGE);
  });

  it("keeps existing mappings", () => {
    expect(
      loginErrorMessage({ status: 400, code: "invalid_credentials" }),
    ).toBe("Email or password is incorrect.");
    expect(loginErrorMessage({ code: "email_not_confirmed" })).toBe(
      "Confirm your email before signing in. Check your inbox.",
    );
    expect(loginErrorMessage({ status: 429 })).toBe(
      "Too many attempts. Wait a moment and try again.",
    );
  });
});

describe("signupErrorMessage", () => {
  it("returns the connection message and never check-email", () => {
    expect(signupErrorMessage({ status: 0 })).toBe(CONNECTION_MESSAGE);
    expect(signupErrorMessage({ status: 0 })).not.toBe("check-email");
    expect(
      signupErrorMessage({
        status: 0,
        code: "email_exists",
      }),
    ).toBe(CONNECTION_MESSAGE);
  });

  it("keeps existing mappings", () => {
    expect(signupErrorMessage({ code: "email_exists" })).toBe("check-email");
    expect(signupErrorMessage({ code: "user_already_exists" })).toBe(
      "check-email",
    );
    expect(signupErrorMessage({ status: 429 })).toBe(
      "Too many attempts. Wait a moment and try again.",
    );
  });
});

describe("resetErrorMessage", () => {
  it("returns the connection message and never sent", () => {
    expect(resetErrorMessage({ status: 0 })).toBe(CONNECTION_MESSAGE);
    expect(resetErrorMessage({ status: 0 })).not.toBe("sent");
    expect(
      resetErrorMessage({
        status: 0,
        code: "user_not_found",
      }),
    ).toBe(CONNECTION_MESSAGE);
  });

  it("keeps existing mappings", () => {
    expect(resetErrorMessage({ code: "user_not_found" })).toBe("sent");
    expect(resetErrorMessage({ status: 429 })).toBe(
      "Too many attempts. Wait a moment and try again.",
    );
  });
});

describe("mfaConnectionAwareMessage", () => {
  it("uses the connection message for a connection failure", () => {
    expect(
      mfaConnectionAwareMessage({ status: 0 }, mfaGenericErrorMessage()),
    ).toBe(CONNECTION_MESSAGE);
    expect(
      mfaConnectionAwareMessage(
        { name: "AuthRetryableFetchError" },
        mfaVerifyErrorMessage(),
      ),
    ).toBe(CONNECTION_MESSAGE);
  });

  it("keeps the fallback for a wrong code or generic failure", () => {
    expect(
      mfaConnectionAwareMessage(
        { status: 400, code: "mfa_verification_failed" },
        mfaVerifyErrorMessage(),
      ),
    ).toBe("That code did not work. Check the code and try again.");
    expect(
      mfaConnectionAwareMessage({ status: 500 }, mfaGenericErrorMessage()),
    ).toBe("Something went wrong. Try again.");
  });
});

describe("user-facing auth messages", () => {
  it("never include http, supabase, or a hostname", () => {
    const messages = [
      CHECK_EMAIL,
      RESET_SENT,
      CONNECTION,
      MFA_INVALID_CODE,
      MFA_GENERIC,
      loginErrorMessage({ status: 0 }),
      loginErrorMessage({ status: 400, code: "invalid_credentials" }),
      loginErrorMessage({ code: "email_not_confirmed" }),
      loginErrorMessage({ status: 429 }),
      signupErrorMessage({ status: 0 }) as string,
      signupErrorMessage({ status: 429 }) as string,
      signupErrorMessage({}) as string,
      resetErrorMessage({ status: 0 }) as string,
      resetErrorMessage({ status: 429 }) as string,
      resetErrorMessage({}) as string,
      mfaVerifyErrorMessage(),
      mfaGenericErrorMessage(),
      mfaConnectionAwareMessage({ status: 0 }, "ignored"),
    ];
    for (const message of messages) {
      assertSafeMessage(message);
    }
  });
});
