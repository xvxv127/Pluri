"use client";

import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  scrubSecrets,
  type ConnectErrorCode,
  type ConnectFormInput,
} from "@/lib/accounts/connect-form";
import { submitConnect } from "@/lib/accounts/connect-submit";
import { createClient } from "@/lib/supabase/client";

const ERROR_SENTENCES: Record<ConnectErrorCode, string> = {
  MASTER_ADDRESS_INVALID: "The master wallet address is not valid.",
  AGENT_KEY_INVALID: "The agent key is not valid.",
  LABEL_TOO_LONG: "The label is too long.",
};

const LISTING_LINE =
  "The account status will appear here once account listing exists.";

export function ConnectAccountForm() {
  const [form, setForm] = useState<ConnectFormInput>(scrubSecrets());
  const [errors, setErrors] = useState<ConnectErrorCode[]>([]);
  const [message, setMessage] = useState<string | null>(null);
  const [connected, setConnected] = useState(false);
  const [pending, setPending] = useState(false);

  async function onSubmit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setPending(true);
    setErrors([]);
    setMessage(null);

    const input = form;
    setForm(scrubSecrets());

    const supabase = createClient();
    const { data } = await supabase.auth.getSession();
    const accessToken =
      typeof data.session?.access_token === "string"
        ? data.session.access_token
        : null;

    const result = await submitConnect(
      {
        apiBaseUrl: process.env.NEXT_PUBLIC_PLURI_API_URL ?? "",
        accessToken,
        fetch,
      },
      input,
    );

    setPending(false);

    if (result.kind === "INVALID") {
      setForm({
        masterAddress: input.masterAddress,
        label: input.label,
        agentKey: "",
      });
      setErrors(result.errors);
      return;
    }
    setMessage(result.message);
    if (result.kind === "CONNECTED") {
      setConnected(true);
    }
  }

  if (connected && message) {
    return (
      <div className="flex flex-col gap-2">
        <p role="status" className="text-[13px] text-foreground">
          {message}
        </p>
        <p className="text-[13px] text-muted-foreground">{LISTING_LINE}</p>
      </div>
    );
  }

  return (
    <form className="flex w-full max-w-md flex-col gap-3" onSubmit={onSubmit} noValidate>
      <div className="flex flex-col gap-1.5">
        <Label htmlFor="connect-exchange">Exchange</Label>
        <p id="connect-exchange" className="text-[13px] text-foreground">
          Hyperliquid
        </p>
      </div>
      <div className="flex flex-col gap-1.5">
        <Label htmlFor="connect-network">Network</Label>
        <p id="connect-network" className="text-[13px] text-foreground">
          Testnet only
        </p>
      </div>
      <div className="flex flex-col gap-1.5">
        <Label htmlFor="connect-master-address">Master wallet address</Label>
        <Input
          id="connect-master-address"
          type="text"
          autoComplete="off"
          spellCheck={false}
          autoCapitalize="off"
          value={form.masterAddress}
          onChange={(event) =>
            setForm((current) => ({
              ...current,
              masterAddress: event.target.value,
            }))
          }
        />
      </div>
      <div className="flex flex-col gap-1.5">
        <Label htmlFor="connect-agent-key">Agent key</Label>
        <Input
          id="connect-agent-key"
          type="password"
          autoComplete="off"
          spellCheck={false}
          autoCapitalize="off"
          inputMode="none"
          value={form.agentKey}
          onChange={(event) =>
            setForm((current) => ({ ...current, agentKey: event.target.value }))
          }
        />
        <p className="text-[12px] text-muted-foreground">
          Use a trade-only API wallet key. Never enter your main wallet key or
          your recovery phrase.
        </p>
      </div>
      <div className="flex flex-col gap-1.5">
        <Label htmlFor="connect-label">Label (optional)</Label>
        <Input
          id="connect-label"
          type="text"
          autoComplete="off"
          value={form.label}
          onChange={(event) =>
            setForm((current) => ({ ...current, label: event.target.value }))
          }
        />
      </div>
      {errors.length > 0 ? (
        <ul className="flex flex-col gap-1 text-[12px] text-short">
          {errors.map((code) => (
            <li key={code}>{ERROR_SENTENCES[code]}</li>
          ))}
        </ul>
      ) : null}
      {message ? (
        <p role="status" className="text-[13px] text-foreground">
          {message}
        </p>
      ) : null}
      <Button type="submit" disabled={pending}>
        {pending ? "Connecting..." : "Connect account"}
      </Button>
    </form>
  );
}
