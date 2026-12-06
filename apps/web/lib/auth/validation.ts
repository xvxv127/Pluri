const EMAIL_PATTERN = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

export function validateEmail(value: string): string | null {
  const email = value.trim();
  if (email.length === 0) {
    return "Enter an email address.";
  }
  if (email.length > 254 || !EMAIL_PATTERN.test(email)) {
    return "Enter a valid email address.";
  }
  return null;
}

export function validatePassword(value: string): string | null {
  if (value.length < 10) {
    return "Password must be at least 10 characters.";
  }
  return null;
}

export function validatePasswordMatch(
  password: string,
  confirmation: string,
): string | null {
  if (password !== confirmation) {
    return "Passwords do not match.";
  }
  return null;
}
