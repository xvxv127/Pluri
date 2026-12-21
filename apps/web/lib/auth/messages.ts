type AuthFailure = {
  code?: string;
  status?: number;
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

export function isRateLimited(error: AuthFailure): boolean {
  return error.status === 429 || (error.code ?? "").includes("rate_limit");
}

export function loginErrorMessage(error: AuthFailure): string {
  if (isRateLimited(error)) {
    return RATE_LIMIT;
  }
  if (error.code === "email_not_confirmed") {
    return EMAIL_NOT_CONFIRMED;
  }
  return WRONG_CREDENTIALS;
}

export function signupErrorMessage(error: AuthFailure): string | "check-email" {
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

export { CHECK_EMAIL, RESET_SENT, MFA_INVALID_CODE, MFA_GENERIC };
