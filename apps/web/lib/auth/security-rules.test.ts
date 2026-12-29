import { describe, expect, it } from "vitest";
import {
  canRemoveFactor,
  isStepUpFresh,
  latestTotpTimestamp,
  nextFriendlyName,
} from "./security-rules";

describe("latestTotpTimestamp", () => {
  it("returns null for password-only amr", () => {
    expect(
      latestTotpTimestamp([{ method: "password", timestamp: 1_700_000_000 }]),
    ).toBeNull();
  });

  it("picks the largest totp timestamp in a mixed amr", () => {
    expect(
      latestTotpTimestamp([
        { method: "password", timestamp: 1_700_000_100 },
        { method: "totp", timestamp: 1_700_000_010 },
        { method: "otp", timestamp: 1_700_000_200 },
        { method: "totp", timestamp: 1_700_000_050 },
      ]),
    ).toBe(1_700_000_050);
  });

  it("ignores boolean timestamps and malformed items", () => {
    expect(
      latestTotpTimestamp([
        { method: "totp", timestamp: true },
        { method: "totp", timestamp: 1_700_000_000.5 },
        "totp",
        null,
        { method: "TOTP", timestamp: 1_700_000_099 },
        { method: "totp", timestamp: 1_700_000_020 },
      ]),
    ).toBe(1_700_000_020);
  });
});

describe("isStepUpFresh", () => {
  const nowS = 1_700_000_300;

  it("allows a code that is exactly 300 seconds old", () => {
    expect(
      isStepUpFresh({ lastTotpS: nowS - 300, nowS }),
    ).toBe(true);
  });

  it("refuses a code that is 301 seconds old", () => {
    expect(
      isStepUpFresh({ lastTotpS: nowS - 301, nowS }),
    ).toBe(false);
  });

  it("refuses a timestamp more than 30 seconds in the future", () => {
    expect(
      isStepUpFresh({ lastTotpS: nowS + 31, nowS }),
    ).toBe(false);
  });

  it("allows a timestamp up to 30 seconds in the future", () => {
    expect(
      isStepUpFresh({ lastTotpS: nowS + 30, nowS }),
    ).toBe(true);
  });

  it("refuses a missing totp timestamp", () => {
    expect(isStepUpFresh({ lastTotpS: null, nowS })).toBe(false);
  });
});

describe("canRemoveFactor", () => {
  it("refuses when only one verified factor exists", () => {
    expect(canRemoveFactor({ verifiedCount: 1 })).toBe(false);
  });

  it("allows when two verified factors exist", () => {
    expect(canRemoveFactor({ verifiedCount: 2 })).toBe(true);
  });
});

describe("nextFriendlyName", () => {
  it("returns authenticator when none are taken", () => {
    expect(nextFriendlyName([])).toBe("authenticator");
  });

  it("returns backup when authenticator is taken", () => {
    expect(nextFriendlyName(["authenticator"])).toBe("backup");
  });

  it("returns extra-2 when authenticator and backup are taken", () => {
    expect(nextFriendlyName(["authenticator", "backup"])).toBe("extra-2");
  });

  it("returns extra-3 when extra-2 is also taken", () => {
    expect(
      nextFriendlyName(["authenticator", "backup", "extra-2"]),
    ).toBe("extra-3");
  });

  it("matches names exactly and ignores non-string entries", () => {
    expect(
      nextFriendlyName(["Authenticator", "BACKUP"] as string[]),
    ).toBe("authenticator");
    expect(
      nextFriendlyName([
        "authenticator",
        1 as unknown as string,
        null as unknown as string,
      ]),
    ).toBe("backup");
  });
});
