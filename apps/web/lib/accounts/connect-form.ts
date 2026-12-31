const MASTER_ADDRESS = /^0x[0-9a-fA-F]{40}$/;
const AGENT_KEY = /^(?:0x)?[0-9a-fA-F]{64}$/;
const LABEL_MAX = 40;

export type ConnectFormInput = {
  masterAddress: string;
  agentKey: string;
  label: string;
};

export type ConnectFormValue = {
  masterAddress: string;
  agentKey: string;
  label: string;
};

export type ConnectErrorCode =
  | "MASTER_ADDRESS_INVALID"
  | "AGENT_KEY_INVALID"
  | "LABEL_TOO_LONG";

export type ConnectFormResult =
  | { ok: true; value: ConnectFormValue }
  | { ok: false; errors: ConnectErrorCode[] };

export function emptyConnectForm(): ConnectFormInput {
  return { masterAddress: "", agentKey: "", label: "" };
}

/** Clear the form after submit. The key field is emptied. */
export function scrubSecrets(): ConnectFormInput {
  return emptyConnectForm();
}

export function validateConnectInput(input: ConnectFormInput): ConnectFormResult {
  const masterAddress = input.masterAddress.trim();
  const label = input.label.trim();
  const agentKey = input.agentKey;
  const errors: ConnectErrorCode[] = [];

  if (!MASTER_ADDRESS.test(masterAddress)) {
    errors.push("MASTER_ADDRESS_INVALID");
  }
  if (hasWhitespace(agentKey) || !AGENT_KEY.test(agentKey)) {
    errors.push("AGENT_KEY_INVALID");
  }
  if (label.length > LABEL_MAX) {
    errors.push("LABEL_TOO_LONG");
  }
  if (errors.length > 0) {
    return { ok: false, errors };
  }
  return {
    ok: true,
    value: { masterAddress, agentKey, label },
  };
}

export function buildConnectRequest(value: ConnectFormValue): {
  url: "/v1/accounts/connect";
  method: "POST";
  headers: { "content-type": "application/json" };
  body: string;
} {
  const payload: {
    exchange_code: "hyperliquid";
    environment: "testnet";
    master_address: string;
    agent_private_key: string;
    label?: string;
  } = {
    exchange_code: "hyperliquid",
    environment: "testnet",
    master_address: value.masterAddress,
    agent_private_key: value.agentKey,
  };
  if (value.label !== "") {
    payload.label = value.label;
  }
  return {
    url: "/v1/accounts/connect",
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
  };
}

function hasWhitespace(value: string): boolean {
  for (const char of value) {
    if (char.trim() === "") {
      return true;
    }
  }
  return false;
}
