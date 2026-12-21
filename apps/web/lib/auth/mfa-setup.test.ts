import { describe, expect, it } from "vitest";
import { verifiedTotpChoices } from "./mfa-setup";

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
