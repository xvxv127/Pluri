import { describe, expect, it } from "vitest";
import { unverifiedTotpFactorIds, verifiedTotpChoices } from "./mfa-setup";

describe("verifiedTotpChoices", () => {
  it("returns an empty list when there are no factors", () => {
    expect(verifiedTotpChoices({ totp: [] })).toEqual([]);
  });

  it("labels a single authenticator factor", () => {
    expect(
      verifiedTotpChoices({
        totp: [{ id: "factor-a", friendly_name: "authenticator" }],
      }),
    ).toEqual([{ id: "factor-a", label: "Authenticator app" }]);
  });

  it("labels authenticator and backup in reply order", () => {
    expect(
      verifiedTotpChoices({
        totp: [
          { id: "factor-a", friendly_name: "authenticator" },
          { id: "factor-b", friendly_name: "backup" },
        ],
      }),
    ).toEqual([
      { id: "factor-a", label: "Authenticator app" },
      { id: "factor-b", label: "Backup authenticator" },
    ]);
  });

  it("numbers unnamed and unknown-named factors by position", () => {
    expect(
      verifiedTotpChoices({
        totp: [
          { id: "id-one" },
          { id: "id-two", friendly_name: "phone-spare" },
          { id: "id-three", friendly_name: "backup" },
        ],
      }),
    ).toEqual([
      { id: "id-one", label: "Authenticator 1" },
      { id: "id-two", label: "Authenticator 2" },
      { id: "id-three", label: "Backup authenticator" },
    ]);
  });

  it("labels extra-N and other names by position", () => {
    expect(
      verifiedTotpChoices({
        totp: [
          { id: "factor-a", friendly_name: "backup" },
          { id: "factor-b", friendly_name: "extra-2" },
          { id: "factor-c", friendly_name: "authenticator" },
        ],
      }),
    ).toEqual([
      { id: "factor-a", label: "Backup authenticator" },
      { id: "factor-b", label: "Authenticator 1" },
      { id: "factor-c", label: "Authenticator app" },
    ]);
  });

  it("never puts a factor id in a label", () => {
    const factors = [
      { id: "secret-factor-uuid-1", friendly_name: "authenticator" },
      { id: "secret-factor-uuid-2", friendly_name: "backup" },
      { id: "secret-factor-uuid-3" },
    ];
    for (const choice of verifiedTotpChoices({ totp: factors })) {
      expect(choice.label.includes(choice.id)).toBe(false);
      for (const factor of factors) {
        expect(choice.label.includes(factor.id)).toBe(false);
      }
    }
  });
});

describe("unverifiedTotpFactorIds", () => {
  it("returns none when the list is empty", () => {
    expect(unverifiedTotpFactorIds({ all: [] })).toEqual([]);
  });

  it("returns one unverified TOTP id", () => {
    expect(
      unverifiedTotpFactorIds({
        all: [
          {
            id: "u1",
            factor_type: "totp",
            status: "unverified",
          },
        ],
      }),
    ).toEqual(["u1"]);
  });

  it("keeps only unverified TOTP when mixed with verified", () => {
    expect(
      unverifiedTotpFactorIds({
        all: [
          {
            id: "verified-1",
            factor_type: "totp",
            status: "verified",
            friendly_name: "authenticator",
          },
          {
            id: "unverified-1",
            factor_type: "totp",
            status: "unverified",
            friendly_name: "backup",
          },
          {
            id: "verified-2",
            factor_type: "totp",
            status: "verified",
            friendly_name: "backup",
          },
        ],
      }),
    ).toEqual(["unverified-1"]);
  });

  it("ignores non-totp factors and never includes verified totp", () => {
    const ids = unverifiedTotpFactorIds({
      all: [
        {
          id: "phone-unverified",
          factor_type: "phone",
          status: "unverified",
        },
        {
          id: "totp-verified",
          factor_type: "totp",
          status: "verified",
        },
        {
          id: "totp-unverified",
          factor_type: "totp",
          status: "unverified",
        },
        {
          id: "webauthn-unverified",
          factor_type: "webauthn",
          status: "unverified",
        },
      ],
    });
    expect(ids).toEqual(["totp-unverified"]);
    expect(ids.includes("totp-verified")).toBe(false);
  });
});
