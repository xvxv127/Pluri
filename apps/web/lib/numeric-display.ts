/**
 * Display-only string formatting. These helpers never parse a number and
 * never perform arithmetic. Truncation is character slicing, not rounding.
 */

export function formatDisplayNumber(value: string, decimals?: number): string {
  const trimmed = value.trim();
  if (decimals === undefined) {
    return trimmed;
  }

  const sign =
    trimmed.startsWith("+") || trimmed.startsWith("-") ? trimmed[0] : "";
  const unsigned = (sign ? trimmed.slice(1) : trimmed).trim();
  const dotIndex = unsigned.indexOf(".");
  const whole = dotIndex === -1 ? unsigned : unsigned.slice(0, dotIndex);
  const fraction = dotIndex === -1 ? "" : unsigned.slice(dotIndex + 1);
  const safeWhole = whole.length === 0 ? "0" : whole;

  if (decimals <= 0) {
    return `${sign}${safeWhole}`;
  }

  let fractionDigits = "";
  for (const character of fraction) {
    if (character < "0" || character > "9") {
      break;
    }
    fractionDigits += character;
    if (fractionDigits.length === decimals) {
      break;
    }
  }

  return `${sign}${safeWhole}.${fractionDigits.padEnd(decimals, "0")}`;
}

export type NumericSign = "positive" | "negative" | "zero";

/** Sign comes from the leading character, or from whether any digit is non-zero. */
export function signFromNumericString(value: string): NumericSign {
  const trimmed = value.trim();
  const unsigned = (
    trimmed.startsWith("+") || trimmed.startsWith("-") ? trimmed.slice(1) : trimmed
  ).trim();

  let sawDigit = false;
  for (const character of unsigned) {
    if (character >= "1" && character <= "9") {
      sawDigit = true;
      break;
    }
    if (character >= "0" && character <= "9") {
      sawDigit = true;
    }
  }

  if (!sawDigit) {
    return "zero";
  }

  let nonZero = false;
  for (const character of unsigned) {
    if (character >= "1" && character <= "9") {
      nonZero = true;
      break;
    }
  }

  if (!nonZero) {
    return "zero";
  }

  if (trimmed.startsWith("-")) {
    return "negative";
  }

  return "positive";
}
