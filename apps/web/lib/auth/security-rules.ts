const STEP_UP_MAX_AGE_S = 300;
const STEP_UP_FUTURE_SKEW_S = 30;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

function isIntegerTimestamp(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value);
}

/** Largest TOTP amr timestamp. Password and other methods never count. */
export function latestTotpTimestamp(amr: unknown): number | null {
  if (!Array.isArray(amr)) {
    return null;
  }

  let latest: number | null = null;
  for (const item of amr) {
    if (!isRecord(item)) {
      continue;
    }
    if (item.method !== "totp") {
      continue;
    }
    if (!isIntegerTimestamp(item.timestamp)) {
      continue;
    }
    if (latest === null || item.timestamp > latest) {
      latest = item.timestamp;
    }
  }
  return latest;
}

/** True when the last TOTP step-up is recent enough and not too far in the future. */
export function isStepUpFresh(input: {
  lastTotpS: number | null;
  nowS: number;
  maxAgeS?: number;
}): boolean {
  const { lastTotpS, nowS } = input;
  const maxAgeS = input.maxAgeS ?? STEP_UP_MAX_AGE_S;
  if (lastTotpS === null) {
    return false;
  }
  if (lastTotpS > nowS + STEP_UP_FUTURE_SKEW_S) {
    return false;
  }
  return nowS - lastTotpS <= maxAgeS;
}

/** The last verified authenticator can never be removed. */
export function canRemoveFactor(input: { verifiedCount: number }): boolean {
  return input.verifiedCount >= 2;
}

/** Friendly name for a new factor that does not collide with existing names. */
export function nextFriendlyName(
  existingNames: ReadonlyArray<unknown>,
): string {
  const taken = new Set<string>();
  for (const name of existingNames) {
    if (typeof name === "string") {
      taken.add(name);
    }
  }

  if (!taken.has("authenticator")) {
    return "authenticator";
  }
  if (!taken.has("backup")) {
    return "backup";
  }

  let index = 2;
  while (taken.has(`extra-${index}`)) {
    index += 1;
  }
  return `extra-${index}`;
}
