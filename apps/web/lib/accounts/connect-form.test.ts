import { describe, expect, it } from "vitest";
import {
  buildConnectRequest,
  scrubSecrets,
  validateConnectInput,
} from "./connect-form";

function fakeKey(prefix = false): string {
  const hex = "a".repeat(64);
  return prefix ? `0x${hex}` : hex;
}

function fakeAddress(): string {
  return `0x${"b".repeat(40)}`;
}

function validInput(overrides: Partial<{
  masterAddress: string;
  agentKey: string;
  label: string;
}> = {}) {
  return {
    masterAddress: fakeAddress(),
    agentKey: fakeKey(),
    label: "desk",
    ...overrides,
  };
}

describe("validateConnectInput", () => {
  it("accepts a valid address, key, and label", () => {
    const result = validateConnectInput(validInput());
    expect(result.ok).toBe(true);
    if (result.ok) {
      expect(result.value.masterAddress).toBe(fakeAddress());
      expect(result.value.agentKey).toBe(fakeKey());
      expect(result.value.label).toBe("desk");
    }
  });

  it("trims master address and label and accepts a 0x key", () => {
    const result = validateConnectInput(
      validInput({
        masterAddress: `  ${fakeAddress()}  `,
        agentKey: fakeKey(true),
        label: "  desk  ",
      }),
    );
    expect(result.ok).toBe(true);
    if (result.ok) {
      expect(result.value.masterAddress).toBe(fakeAddress());
      expect(result.value.agentKey).toBe(fakeKey(true));
      expect(result.value.label).toBe("desk");
    }
  });

  it("accepts uppercase hex", () => {
    const result = validateConnectInput(
      validInput({
        masterAddress: `0x${"B".repeat(40)}`,
        agentKey: "A".repeat(64),
      }),
    );
    expect(result.ok).toBe(true);
  });

  it("rejects a wrong-length or non-hex address", () => {
    expect(
      validateConnectInput(validInput({ masterAddress: `0x${"b".repeat(39)}` })),
    ).toEqual({ ok: false, errors: ["MASTER_ADDRESS_INVALID"] });
    expect(
      validateConnectInput(validInput({ masterAddress: `0x${"b".repeat(41)}` })),
    ).toEqual({ ok: false, errors: ["MASTER_ADDRESS_INVALID"] });
    expect(
      validateConnectInput(validInput({ masterAddress: `0x${"g".repeat(40)}` })),
    ).toEqual({ ok: false, errors: ["MASTER_ADDRESS_INVALID"] });
    expect(
      validateConnectInput(validInput({ masterAddress: "b".repeat(40) })),
    ).toEqual({ ok: false, errors: ["MASTER_ADDRESS_INVALID"] });
  });

  it("rejects keys that are the wrong length, non-hex, or spaced", () => {
    expect(
      validateConnectInput(validInput({ agentKey: "a".repeat(63) })),
    ).toEqual({ ok: false, errors: ["AGENT_KEY_INVALID"] });
    expect(
      validateConnectInput(validInput({ agentKey: "a".repeat(65) })),
    ).toEqual({ ok: false, errors: ["AGENT_KEY_INVALID"] });
    expect(
      validateConnectInput(validInput({ agentKey: `${"a".repeat(63)}g` })),
    ).toEqual({ ok: false, errors: ["AGENT_KEY_INVALID"] });
    expect(
      validateConnectInput(validInput({ agentKey: `0x${"a".repeat(63)}` })),
    ).toEqual({ ok: false, errors: ["AGENT_KEY_INVALID"] });
    expect(
      validateConnectInput(
        validInput({ agentKey: `${"a".repeat(32)} ${"a".repeat(31)}` }),
      ),
    ).toEqual({ ok: false, errors: ["AGENT_KEY_INVALID"] });
    expect(
      validateConnectInput(validInput({ agentKey: ` ${fakeKey()}` })),
    ).toEqual({ ok: false, errors: ["AGENT_KEY_INVALID"] });
    expect(
      validateConnectInput(validInput({ agentKey: `${fakeKey()} ` })),
    ).toEqual({ ok: false, errors: ["AGENT_KEY_INVALID"] });
  });

  it("checks label limits 0, 40, and 41", () => {
    expect(validateConnectInput(validInput({ label: "" })).ok).toBe(true);
    expect(validateConnectInput(validInput({ label: "x".repeat(40) })).ok).toBe(
      true,
    );
    expect(validateConnectInput(validInput({ label: "x".repeat(41) }))).toEqual({
      ok: false,
      errors: ["LABEL_TOO_LONG"],
    });
  });

  it("never puts the input value in an error code", () => {
    const address = fakeAddress();
    const key = fakeKey(true);
    const result = validateConnectInput({
      masterAddress: "not-an-address",
      agentKey: key,
      label: "x".repeat(41),
    });
    expect(result.ok).toBe(false);
    if (!result.ok) {
      const joined = result.errors.join(" ");
      expect(joined).not.toContain("not-an-address");
      expect(joined).not.toContain(key);
      expect(joined).not.toContain(address);
      expect(joined).not.toContain("x".repeat(41));
    }
  });
});

describe("buildConnectRequest", () => {
  it("puts exactly the API fields in the body and the key nowhere else", () => {
    const validated = validateConnectInput(validInput({ agentKey: fakeKey(true) }));
    expect(validated.ok).toBe(true);
    if (!validated.ok) {
      return;
    }
    const request = buildConnectRequest(validated.value);
    expect(request.url).toBe("/v1/accounts/connect");
    expect(request.method).toBe("POST");
    expect(request.headers).toEqual({ "content-type": "application/json" });
    const body = JSON.parse(request.body) as Record<string, unknown>;
    expect(Object.keys(body).sort()).toEqual([
      "agent_private_key",
      "environment",
      "exchange_code",
      "label",
      "master_address",
    ]);
    expect(body.exchange_code).toBe("hyperliquid");
    expect(body.environment).toBe("testnet");
    expect(body.master_address).toBe(fakeAddress());
    expect(body.agent_private_key).toBe(fakeKey(true));
    expect(body.label).toBe("desk");
    expect(request.url).not.toContain(fakeKey(true));
    expect(JSON.stringify(request.headers)).not.toContain(fakeKey(true));
  });

  it("omits an empty label", () => {
    const validated = validateConnectInput(validInput({ label: "   " }));
    expect(validated.ok).toBe(true);
    if (!validated.ok) {
      return;
    }
    const body = JSON.parse(buildConnectRequest(validated.value).body) as Record<
      string,
      unknown
    >;
    expect(Object.keys(body).sort()).toEqual([
      "agent_private_key",
      "environment",
      "exchange_code",
      "master_address",
    ]);
    expect("label" in body).toBe(false);
  });
});

describe("scrubSecrets", () => {
  it("returns an empty form with a blank agent key", () => {
    expect(scrubSecrets()).toEqual({
      masterAddress: "",
      agentKey: "",
      label: "",
    });
    expect(scrubSecrets().agentKey).toBe("");
  });
});
