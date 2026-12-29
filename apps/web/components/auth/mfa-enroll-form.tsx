"use client";

import { useState } from "react";
import { AuthShell } from "@/components/auth/auth-shell";
import { LogoutButton } from "@/components/auth/logout-button";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  mfaConnectionAwareMessage,
  mfaGenericErrorMessage,
  mfaVerifyErrorMessage,
} from "@/lib/auth/messages";
import { normalizeTotpCode, validateTotpCode } from "@/lib/auth/mfa-code";
import { safeRedirectPath } from "@/lib/auth/safe-redirect";
import { createClient } from "@/lib/supabase/client";

export function MfaEnrollForm({
  title,
  factorId,
  qrCode,
  secret,
  note,
}: {
  title: string;
  factorId: string;
  qrCode: string;
  secret: string;
  note?: string;
}) {
  const [code, setCode] = useState("");
  const [codeError, setCodeError] = useState<string | null>(null);
  const [formError, setFormError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);

  async function onSubmit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const nextCodeError = validateTotpCode(code);
    setCodeError(nextCodeError);
    setFormError(null);
    if (nextCodeError) {
      return;
    }

    setPending(true);
    const supabase = createClient();
    const normalized = normalizeTotpCode(code);

    const { data: challenge, error: challengeError } =
      await supabase.auth.mfa.challenge({ factorId });
    if (challengeError || !challenge) {
      setFormError(
        mfaConnectionAwareMessage(challengeError, mfaGenericErrorMessage()),
      );
      setPending(false);
      return;
    }

    const { error: verifyError } = await supabase.auth.mfa.verify({
      factorId,
      challengeId: challenge.id,
      code: normalized,
    });
    if (verifyError) {
      setFormError(
        mfaConnectionAwareMessage(verifyError, mfaVerifyErrorMessage()),
      );
      setCode("");
      setPending(false);
      return;
    }

    const next = safeRedirectPath(
      new URLSearchParams(window.location.search).get("next"),
    );
    // Full navigation so the proxy and server layouts see the new aal2
    // session cookies; client router.refresh/push can leave this page hung.
    // Keep pending true while navigating.
    window.location.assign(next);
  }

  return (
    <AuthShell title={title}>
      <form className="flex flex-col gap-3" onSubmit={onSubmit} noValidate>
        {note ? (
          <p className="text-[13px] text-muted-foreground">{note}</p>
        ) : null}
        <p className="text-[13px] text-muted-foreground">
          Scan this code with your authenticator app, then type the 6-digit
          code below. Do not reload or leave this page: reloading creates a
          new code and the one you scanned stops working.
        </p>
        <p className="text-[12px] text-muted-foreground">
          Name the entry so you can tell the two apart (for example Pluri
          main and Pluri backup).
        </p>
        {/* eslint-disable-next-line @next/next/no-img-element */}
        <img
          src={qrCode}
          alt="Authenticator QR code"
          className="mx-auto h-40 w-40 bg-panel"
        />
        <p className="text-[13px] text-muted-foreground">
          Type this key if you cannot scan:
        </p>
        <p className="break-all font-mono text-[12px] text-foreground">
          {secret}
        </p>
        <div className="flex flex-col gap-1.5">
          <Label htmlFor="totp-code">Authenticator code</Label>
          <Input
            id="totp-code"
            type="text"
            inputMode="numeric"
            autoComplete="one-time-code"
            value={code}
            aria-invalid={codeError ? true : undefined}
            onChange={(event) => setCode(event.target.value)}
          />
          {codeError ? (
            <p className="text-[12px] text-short">{codeError}</p>
          ) : null}
        </div>
        {formError ? (
          <p className="text-[13px] text-short">{formError}</p>
        ) : null}
        <Button type="submit" className="w-full" disabled={pending}>
          {pending ? "Checking..." : "Confirm code"}
        </Button>
      </form>
      <div className="mt-3">
        <LogoutButton />
      </div>
    </AuthShell>
  );
}

export function MfaSetupError({ title }: { title: string }) {
  return (
    <AuthShell title={title}>
      <div className="flex flex-col gap-3">
        <p className="text-[13px] text-short">{mfaGenericErrorMessage()}</p>
        <LogoutButton />
      </div>
    </AuthShell>
  );
}
