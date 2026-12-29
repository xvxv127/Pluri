type AuthFailure = {
  code?: string;
  status?: number;
  name?: string;
};

const CHECK_EMAIL = "Check your email to confirm your account.";
const RESET_SENT =
  "If an account exists for that email, we sent a link to reset the password.";
const RATE_LIMIT = "Too many attempts. Wait a moment and try again.";
const WRONG_CREDENTIALS = "Email or password is incorrect.";
const EMAIL_NOT_CONFIRMED =
  "Confirm your email before signing in. Check your inbox.";
const GENERIC = "Something went wrong. Try again.";
const MFA_INVALID_CODE =
  "That code did not work. Check the code and try again.";
const MFA_GENERIC = "Something went wrong. Try again.";
const CONNECTION =
  "We could not reach the sign-in service. Check your connection and try again.";

export function isRateLimited(error: AuthFailure): boolean {
  return error.status === 429 || (error.code ?? "").includes("rate_limit");
}

/** True only for a missing reply (status 0) or AuthRetryableFetchError. */
export function isConnectionFailure(error: AuthFailure): boolean {
  return error.status === 0 || error.name === "AuthRetryableFetchError";
}

export function loginErrorMessage(error: AuthFailure): string {
  if (isConnectionFailure(error)) {
    return CONNECTION;
  }
  if (isRateLimited(error)) {
    return RATE_LIMIT;
  }
  if (error.code === "email_not_confirmed") {
    return EMAIL_NOT_CONFIRMED;
  }
  return WRONG_CREDENTIALS;
}

export function signupErrorMessage(error: AuthFailure): string | "check-email" {
  if (isConnectionFailure(error)) {
    return CONNECTION;
  }
  if (
    error.code === "email_exists" ||
    error.code === "user_already_exists"
  ) {
    return "check-email";
  }
  if (isRateLimited(error)) {
    return RATE_LIMIT;
  }
  return GENERIC;
}

export function resetErrorMessage(error: AuthFailure): string | "sent" {
  if (isConnectionFailure(error)) {
    return CONNECTION;
  }
  if (isRateLimited(error)) {
    return RATE_LIMIT;
  }
  if (error.code === "user_not_found") {
    return "sent";
  }
  return GENERIC;
}

/** Never echo server error text for MFA failures. */
export function mfaVerifyErrorMessage(): string {
  return MFA_INVALID_CODE;
}

/** Never echo server error text for MFA failures. */
export function mfaGenericErrorMessage(): string {
  return MFA_GENERIC;
}

/** Connection failures use the shared message; otherwise keep the fallback. */
export function mfaConnectionAwareMessage(
  error: AuthFailure | null | undefined,
  fallback: string,
): string {
  if (error && isConnectionFailure(error)) {
    return CONNECTION;
  }
  return fallback;
}

export {
  CHECK_EMAIL,
  RESET_SENT,
  MFA_INVALID_CODE,
  MFA_GENERIC,
  CONNECTION,
};
