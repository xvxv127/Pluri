/** Strip spaces so "123 456" becomes "123456". */
export function normalizeTotpCode(input: string): string {
  return input.replace(/\s+/g, "");
}

/** Returns an error string, or null when the code is exactly 6 digits. */
export function validateTotpCode(input: string): string | null {
  const code = normalizeTotpCode(input);
  if (code.length === 0) {
    return "Enter the 6-digit code.";
  }
  if (!/^\d{6}$/.test(code)) {
    return "Enter the 6-digit code.";
  }
  return null;
}
